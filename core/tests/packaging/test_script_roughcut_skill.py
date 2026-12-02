from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import http.cookiejar
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from roughcut.adapters.artifact_store import write_new_json
from roughcut.adapters.project_store import ProjectStore
from roughcut.adapters.workflow_store import WorkflowStore
from roughcut.application.agent_context import calculate_agent_context_hash
from roughcut.application.projects import create_project
from roughcut.application.workflows import (
    workflow_action,
    workflow_start,
    workflow_status,
)
from roughcut.domain.bindings import SourceTranscriptBinding
from roughcut.domain.brief import EditBrief
from roughcut.domain.project import ImportMode, MediaProbe, SourceAsset, SourceFingerprint
from roughcut.domain.transcript import (
    TimedTranscript,
    TranscriptProvenance,
    TranscriptSegment,
)

ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = ROOT / "agent-skill" / "skills" / "script-roughcut"
PREP_SCRIPT = SKILL_DIR / "scripts" / "prep_scene_media.py"
RENDER_SCRIPT = SKILL_DIR / "scripts" / "render_review_page.py"
SERVE_SCRIPT = SKILL_DIR / "scripts" / "serve_review.py"
APP_JS = SKILL_DIR / "assets" / "review_app.js"
CANONICAL_CONTRACT = ROOT / "docs" / "agent-tool-contract.md"

PRIVATE_OR_MODEL_RE = re.compile(
    r"/Users/|/Volumes/|C:\\Users\\|@gmail\.com|Google Drive|"
    r"\b(?:Gemini|Claude|GPT-[0-9]|OpenAI|Anthropic)\b",
    re.IGNORECASE,
)
HOST_SPECIFIC_RE = re.compile(
    r"T3 Code|delegate_task|\bCodex\b|Claude Code|WorkBuddy|\.codex-plugin|\$\{claude_",
    re.IGNORECASE,
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_py(
    script: Path,
    *args: str,
    env_override: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _sample_review_data(
    *,
    package_id: str = "demo-v1",
    draft_id: str = "draft_v1_abcdef1234",
    draft_schema_version: int = 2,
    draft_content_hash: str | None = None,
    run_id: str = "wfr_demo_01",
    version_label: str = "V1",
    draft_anchor_id: str = "draft_v1_abcdef1234",
) -> dict[str, Any]:
    return {
        "package_id": package_id,
        "draft_id": draft_id,
        "draft_schema_version": draft_schema_version,
        "draft_content_hash": draft_content_hash or ("a" * 64),
        "run_id": run_id,
        "version_label": version_label,
        "draft_anchor_id": draft_anchor_id,
        "title": "《测试短片》",
        "version": f"{version_label}｜初稿审阅版",
        "mode": "review",
        "target_range_seconds": [10, 20],
        "duration_status": "within_target",
        "sections": [{"id": "01", "title": "第一章｜开场", "desc": "建立人物"}],
        "entries": [
            {
                "id": "S01-001",
                "chapter": "01",
                "subId": "1.1",
                "subTitle": "1.1 开篇",
                "type": "同期声",
                "draftBlockId": "blk_1",
                "turns": [{"speaker": "主人公", "text": "大家好，</script>这是第一段测试。"}],
                "person": "主人公",
                "source": "CamA",
                "stamp": "00:00.00–00:05.00",
                "paragraph": "seg_1",
                "exactSeconds": 5.0,
            }
        ],
    }


def test_script_roughcut_open_source_sanitization_and_contracts() -> None:
    contract_rel = Path("references") / "tool-contract.md"
    assert (SKILL_DIR / contract_rel).read_bytes() == CANONICAL_CONTRACT.read_bytes()

    for path in sorted(SKILL_DIR.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        text = path.read_text(encoding="utf-8")
        assert not PRIVATE_OR_MODEL_RE.search(text), f"Sensitive or model term leaked in {path}"
        if path.relative_to(SKILL_DIR) != contract_rel:
            assert not HOST_SPECIFIC_RE.search(text), f"Host-specific term leaked in {path}"

    checklist = (SKILL_DIR / "references" / "review-checklist.md").read_text(encoding="utf-8")
    assert "review_package.md" in checklist
    assert "最多 2 轮" in checklist
    assert "不支持独立子代理" in checklist

    skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    for state_phrase in ("独立评审：已通过", "独立评审：已执行·待导演拍板", "独立评审：已跳过"):
        assert state_phrase in skill_md


def test_render_review_page_binding_validation_and_escaping(tmp_path: Path) -> None:
    data = _sample_review_data()
    in_path = tmp_path / "review_data.json"
    out_path = tmp_path / "review.html"
    in_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    res = _run_py(RENDER_SCRIPT, "--input", str(in_path), "--output", str(out_path), "--require-roughcut-binding")
    assert res.returncode == 0, res.stderr
    summary = json.loads(res.stdout)
    assert summary["ok"] is True
    assert summary["content_draft_ref"] == {
        "artifact_id": data["draft_id"],
        "schema_version": 2,
        "content_hash": "a" * 64,
    }
    assert summary["version_badge"] == "V1 · draft_v1_abc"
    assert summary["exact_total_seconds"] == 5.0

    html_text = out_path.read_text(encoding="utf-8")
    assert "</script>这是第一段测试" not in html_text
    assert "<\\/script>这是第一段测试" in html_text

    # Missing required binding fields fail closed
    for broken_key in ("draft_id", "draft_schema_version", "draft_content_hash", "run_id", "version_label"):
        bad = copy.deepcopy(data)
        bad.pop(broken_key)
        bad_in = tmp_path / f"bad_{broken_key}.json"
        bad_in.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        bad_res = _run_py(RENDER_SCRIPT, "--input", str(bad_in), "--output", str(tmp_path / f"out_{broken_key}.html"), "--require-roughcut-binding")
        assert bad_res.returncode == 1

    # Missing draftBlockId on voice entry fails closed
    bad_blk = copy.deepcopy(data)
    bad_blk["entries"][0].pop("draftBlockId")
    bad_blk_in = tmp_path / "bad_blk.json"
    bad_blk_in.write_text(json.dumps(bad_blk, ensure_ascii=False), encoding="utf-8")
    bad_blk_res = _run_py(RENDER_SCRIPT, "--input", str(bad_blk_in), "--output", str(tmp_path / "out_blk.html"), "--require-roughcut-binding")
    assert bad_blk_res.returncode == 1


def test_v2_revised_draft_binding_and_real_core_approve_draft_e2e(tmp_path: Path) -> None:
    """Prove V1 anchor -> V2 child submit_draft -> 3-tuple render binding -> real Core approve_draft."""
    proj_root = tmp_path / "core_v2_proj"
    project = create_project(proj_root, "V2绑定批准验证")

    source = SourceAsset(
        source_id="src_a",
        kind="audio",
        display_name="A.wav",
        import_mode=ImportMode.LINKED,
        locator={"absolute_path": "/fixture/A.wav"},
        fingerprint=SourceFingerprint(100, 1, "fixture"),
        probe=MediaProbe(
            duration_ticks=600_000,
            container_start_ticks=0,
            first_content_ticks=0,
            video_codec=None,
            width=None,
            height=None,
            nominal_frame_rate=None,
            is_vfr=False,
            audio_codec="pcm_s16le",
            audio_sample_rate=16_000,
            rotation_degrees=0,
        ),
    )
    transcript = TimedTranscript(
        schema_version=1,
        transcript_version_id="tr_a",
        source_id="src_a",
        parent_version_id=None,
        provenance=TranscriptProvenance(
            backend="fixture",
            package_version="fixture",
            models={},
            parameters={},
            raw_result_path="raw-asr/src_a/fixture.json",
            started_at="fixture",
            completed_at="fixture",
            exit_status=0,
        ),
        language="zh-CN",
        segments=tuple(
            TranscriptSegment(
                segment_id=f"seg_{idx}",
                start_ticks=(idx - 1) * 120_000,
                end_ticks=idx * 120_000,
                original_text=txt,
                corrected_text=None,
                local_speaker_id=None,
                person_id=None,
                confidence=None,
                fine_units=(),
                editorial_mark="unmarked",
            )
            for idx, txt in enumerate(("开场。", "图书馆。", "实验室。", "操场。"), start=1)
        ),
    )
    write_new_json(proj_root / "transcripts" / "src_a" / "tr_a.json", transcript.to_dict())
    ProjectStore(proj_root).save(
        replace(
            project,
            revision=1,
            sources=(source,),
            active_transcript_versions={"src_a": "tr_a"},
        ),
        expected_revision=0,
    )

    run_id = "wfr_v2_binding"
    started = workflow_start(proj_root, run_id, ["src_a"])
    scope_basis = started.status["confirmation_bases"]["scope"]["basis"]
    scoped = workflow_action(
        proj_root,
        run_id,
        "act_scope",
        "approve_scope",
        {
            "schema_version": 1,
            "confirmation_basis": scope_basis,
            "source_authorizations": [
                {"source_id": "src_a", "transcribe": False, "speaker_diarization": False}
            ],
        },
    )
    brief_basis = scoped.status["confirmation_bases"]["brief"]["basis"]
    workflow_action(
        proj_root,
        run_id,
        "act_brief",
        "confirm_brief",
        {
            "schema_version": 1,
            "confirmation_basis": brief_basis,
            "theme": "校园探访",
            "target_duration_ticks": 240_000,
            "focus": ["空间"],
            "allow_reorder": True,
            "speaker_resolution_waivers": [],
        },
    )

    sub_out = workflow_action(
        proj_root,
        run_id,
        "act_sub_outline",
        "submit_outline",
        {
            "schema_version": 1,
            "title": "校园探访",
            "opening": "开场",
            "sections": [
                {
                    "section_id": "sec_1",
                    "title": "第一章",
                    "summary": "开场与探索",
                    "target_duration_ticks": 240_000,
                }
            ],
            "ending": "结尾",
            "required_content_coverage": [],
            "narration_status": "none",
        },
    )
    outline_ref = sub_out.status["presented_subjects"]["outline_ref"]
    approved_outline = workflow_action(
        proj_root,
        run_id,
        "act_app_outline",
        "approve_outline",
        {
            "schema_version": 1,
            "outline_ref": {
                k: outline_ref[k] for k in ("artifact_id", "schema_version", "content_hash")
            },
        },
    )

    brief_ref = approved_outline.workflow_run.artifact_refs["brief"]
    assert brief_ref is not None
    brief_obj = EditBrief.from_dict(
        json.loads((proj_root / "briefs" / f"{brief_ref.artifact_id}.json").read_text(encoding="utf-8"))
    )
    ctx_hash = calculate_agent_context_hash(
        proj_root,
        project=ProjectStore(proj_root).load(),
        bindings=(SourceTranscriptBinding("src_a", "tr_a"),),
        brief=brief_obj,
    )

    # Submit V1 (anchor) omitting canonical_text (schema 2 derived by Core)
    v1_blocks = [
        {"block_id": "h1", "kind": "section_title", "title": "第一章"},
        {
            "block_id": "b1",
            "kind": "source_excerpt",
            "refs": [
                {"source_id": "src_a", "transcript_version_id": "tr_a", "segment_id": "seg_1", "start_ticks": 0, "end_ticks": 120_000},
                {"source_id": "src_a", "transcript_version_id": "tr_a", "segment_id": "seg_2", "start_ticks": 120_000, "end_ticks": 240_000},
            ],
        },
    ]
    v1_res = workflow_action(
        proj_root,
        run_id,
        "act_v1",
        "submit_draft",
        {
            "schema_version": 1,
            "parent_draft_ref": None,
            "display_title": "校园探访",
            "source_bindings": [{"source_id": "src_a", "transcript_version_id": "tr_a"}],
            "brief_ref": brief_ref.to_dict(),
            "context_hash": ctx_hash,
            "blocks": v1_blocks,
            "scoped_mutable_block_ids": [],
        },
    )
    v1_ref = {
        "artifact_id": v1_res.receipt.mutation.artifact_id,
        "schema_version": v1_res.receipt.mutation.schema_version,
        "content_hash": v1_res.receipt.mutation.content_hash,
    }

    # Submit V2 child (replacing b1 with seg_1 + seg_3 split across two continuous blocks)
    v2_blocks = [
        {"block_id": "h1", "kind": "section_title", "title": "第一章"},
        {
            "block_id": "b1_a",
            "kind": "source_excerpt",
            "refs": [
                {"source_id": "src_a", "transcript_version_id": "tr_a", "segment_id": "seg_1", "start_ticks": 0, "end_ticks": 120_000},
            ],
        },
        {
            "block_id": "b1_b",
            "kind": "source_excerpt",
            "refs": [
                {"source_id": "src_a", "transcript_version_id": "tr_a", "segment_id": "seg_3", "start_ticks": 240_000, "end_ticks": 360_000},
            ],
        },
    ]
    v2_res = workflow_action(
        proj_root,
        run_id,
        "act_v2",
        "submit_draft",
        {
            "schema_version": 1,
            "parent_draft_ref": v1_ref,
            "display_title": "校园探访",
            "source_bindings": [{"source_id": "src_a", "transcript_version_id": "tr_a"}],
            "brief_ref": brief_ref.to_dict(),
            "context_hash": ctx_hash,
            "blocks": v2_blocks,
            "scoped_mutable_block_ids": ["b1"],
        },
    )
    v2_mut = v2_res.receipt.mutation
    assert v2_mut is not None

    # Anchor in workflow_status remains V1, NOT V2!
    st_draft = workflow_status(proj_root, run_id)
    assert st_draft["presented_subjects"]["draft_anchor_ref"]["artifact_id"] == v1_ref["artifact_id"]
    assert v2_mut.artifact_id != v1_ref["artifact_id"]

    # Bind V2's exact 3-tuple into render_review_page.py --require-roughcut-binding
    review_in = tmp_path / "v2_review.json"
    review_html = tmp_path / "v2_review.html"
    review_in.write_text(
        json.dumps(
            _sample_review_data(
                package_id=f"core-{v2_mut.artifact_id}",
                draft_id=v2_mut.artifact_id,
                draft_schema_version=v2_mut.schema_version,
                draft_content_hash=v2_mut.content_hash,
                run_id=run_id,
                version_label="V2",
                draft_anchor_id=v1_ref["artifact_id"],
            ),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rend = _run_py(RENDER_SCRIPT, "--input", str(review_in), "--output", str(review_html), "--require-roughcut-binding")
    assert rend.returncode == 0, rend.stderr
    rendered_summary = json.loads(rend.stdout)
    exact_ref = rendered_summary["content_draft_ref"]
    assert set(exact_ref) == {"artifact_id", "schema_version", "content_hash"}

    # Approve V2 directly via Core workflow_action(approve_draft) using rendered exact 3-tuple!
    approved = workflow_action(
        proj_root,
        run_id,
        "act_approve_v2",
        "approve_draft",
        {
            "schema_version": 1,
            "content_draft_ref": exact_ref,
        },
    )
    assert approved.workflow_run.stage == "roughcut_review"


def _render_test_html(tmp_path: Path, name: str, **kwargs: Any) -> Path:
    in_path = tmp_path / f"{name}.json"
    out_path = tmp_path / f"{name}.html"
    in_path.write_text(json.dumps(_sample_review_data(**kwargs), ensure_ascii=False), encoding="utf-8")
    res = _run_py(RENDER_SCRIPT, "--input", str(in_path), "--output", str(out_path), "--require-roughcut-binding")
    assert res.returncode == 0, res.stderr
    return out_path


def _http_post_json(
    opener: urllib.request.OpenerDirector,
    url: str,
    payload: dict[str, Any],
    *,
    origin: str,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Origin": origin,
        **(extra_headers or {}),
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_serve_review_lifecycle_same_path_overwrite_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = tmp_path / "registry"
    shared_html_path = tmp_path / "review.html"
    v1_src = _render_test_html(tmp_path, "v1_src", package_id="pkg-v1", draft_id="draft_v1", version_label="V1")
    v1_bytes = v1_src.read_bytes()
    shared_html_path.write_bytes(v1_bytes)

    try:
        # 1. Start V1 on ephemeral port 0
        st_res = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_rb",
            "--html",
            str(shared_html_path),
            "--port",
            "0",
            "--registry-dir",
            str(registry),
        )
        assert st_res.returncode == 0, st_res.stderr
        v1_info = json.loads(st_res.stdout)
        port = v1_info["port"]
        origin = f"http://127.0.0.1:{port}"
        opener = urllib.request.build_opener()

        # Save a live comment in V1
        code, post_body = _http_post_json(
            opener,
            f"{origin}/api/state",
            {
                "package_id": "pkg-v1",
                "base_revision": 0,
                "client_ops": {
                    "upsertComments": [{"id": "c1", "entryId": "S01-001", "status": "修改", "text": "V1批注", "baseRev": 0}]
                },
            },
            origin=origin,
        )
        assert code == 200
        assert post_body["state_revision"] == 1

        # 2. Overwrite SAME path with corrupt HTML -> start fails cleanly, V1 untouched!
        shared_html_path.write_text("<html>corrupt no DATA</html>", encoding="utf-8")
        bad_start = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_rb",
            "--html",
            str(shared_html_path),
            "--registry-dir",
            str(registry),
        )
        assert bad_start.returncode == 1
        assert json.loads(bad_start.stderr)["previous_session_untouched"] is True
        with opener.open(f"{origin}/", timeout=5) as resp:
            assert resp.read() == v1_bytes
        with opener.open(f"{origin}/api/state", timeout=5) as resp:
            st_data = json.loads(resp.read().decode("utf-8"))
            assert len(st_data["comments"]) == 1 and st_data["comments"][0]["text"] == "V1批注"

        # 3. Overwrite SAME path with valid V2 HTML, simulate daemon failure after stopping V1 -> rollback restores V1!
        v2_src = _render_test_html(tmp_path, "v2_src", package_id="pkg-v2", draft_id="draft_v2", version_label="V2")
        shared_html_path.write_bytes(v2_src.read_bytes())

        srv_mod = _load_module("serve_review_rb", SERVE_SCRIPT)
        real_spawn = srv_mod._spawn_detached_daemon

        def _fail_v2_only(reg_dir: Path, sess: str, spec: dict[str, Any]):
            if spec["meta"]["package_id"] == "pkg-v2":
                return None, "simulated V2 daemon startup crash"
            return real_spawn(reg_dir, sess, spec)

        monkeypatch.setattr(srv_mod, "_spawn_detached_daemon", _fail_v2_only)
        rc = srv_mod.main(
            ["start", "--session", "sess_rb", "--html", str(shared_html_path), "--registry-dir", str(registry)]
        )
        assert rc == 1
        monkeypatch.undo()

        # Verify restored session serves EXACT V1 HTML bytes & EXACT V1 live state
        status_res = _run_py(SERVE_SCRIPT, "status", "--session", "sess_rb", "--registry-dir", str(registry))
        assert status_res.returncode == 0
        status_data = json.loads(status_res.stdout)
        assert status_data["running"] is True
        assert status_data["package_id"] == "pkg-v1"
        restored_origin = f"http://127.0.0.1:{status_data['port']}"
        with opener.open(f"{restored_origin}/", timeout=5) as resp:
            assert resp.read() == v1_bytes
        with opener.open(f"{restored_origin}/api/state", timeout=5) as resp:
            restored_state = json.loads(resp.read().decode("utf-8"))
            assert len(restored_state["comments"]) == 1
            assert restored_state["comments"][0]["text"] == "V1批注"
    finally:
        _run_py(SERVE_SCRIPT, "stop", "--session", "sess_rb", "--registry-dir", str(registry))


def test_serve_review_skewed_clock_merge_and_client_out_of_order_rule(tmp_path: Path) -> None:
    srv_mod = _load_module("serve_review_merge", SERVE_SCRIPT)
    meta = {
        "package_id": "pkg-merge",
        "draft_id": "draft_merge",
        "title": "测试",
        "version": "V1",
        "mode": "review",
    }
    store = srv_mod.ReviewStateStore(tmp_path / "state.json", tmp_path / "backups", meta)

    # Device A creates a draft on S01-001 (server rev 0 -> 1)
    s1, cf1 = store.apply_client_ops(
        {
            "package_id": "pkg-merge",
            "base_revision": 0,
            "client_ops": {
                "upsertDrafts": [
                    {"entryId": "S01-001", "text": "设备A初稿", "status": "修改", "quote": "", "baseRev": 0}
                ]
            },
        }
    )
    assert not cf1 and s1["state_revision"] == 1
    assert s1["drafts"]["S01-001"]["rev"] == 1

    # Device B (even with clock 10 hours behind!) loads rev 1 and clears S01-001 draft (rev 1 -> 2)
    s2, cf2 = store.apply_client_ops(
        {
            "package_id": "pkg-merge",
            "base_revision": 1,
            "client_ops": {"clearDrafts": [{"entryId": "S01-001", "baseRev": 1}]},
        }
    )
    assert not cf2 and s2["state_revision"] == 2
    assert "S01-001" not in s2["drafts"]
    assert s2["draftClearedRev"]["S01-001"] == 2

    # Stale Device A (still holding baseRev=1, even with future client timestamps!) tries to upsert S01-001 -> REJECTED!
    s3, cf3 = store.apply_client_ops(
        {
            "package_id": "pkg-merge",
            "base_revision": 1,
            "client_ops": {
                "upsertDrafts": [
                    {
                        "entryId": "S01-001",
                        "text": "未来时钟陈旧草稿",
                        "status": "修改",
                        "quote": "",
                        "baseRev": 1,
                        "updatedTs": 9_999_999_999_999,
                    }
                ],
                "upsertComments": [
                    {
                        "id": "note-a1",
                        "entryId": "S01-001",
                        "status": "修改",
                        "text": "独立新批注仍保留",
                        "baseRev": 0,
                    }
                ],
            },
        }
    )
    assert "S01-001" not in s3["drafts"], "Stale draft must NEVER resurrect a cleared draft!"
    assert any(c["kind"] == "draft" and c["entryId"] == "S01-001" and c["server_rev"] == 2 for c in cf3)
    assert len(s3["comments"]) == 1 and s3["comments"][0]["id"] == "note-a1"

    # Verify client revision-first out-of-order response rule directly from assets/review_app.js via node if available
    js_text = APP_JS.read_text(encoding="utf-8")
    assert "function createSyncOrderTracker()" in js_text
    node_bin = shutil.which("node")
    if node_bin:
        node_probe = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const match = code.match(/function createSyncOrderTracker\(\)\s*\{[\s\S]*?\n  \}/);
if (!match) { throw new Error('createSyncOrderTracker not found'); }
const fn = vm.runInNewContext('(' + match[0] + ')');

// Case 1: Delayed POST(seq=1, rev=1) arrives AFTER faster GET(seq=2, rev=0) -> MUST adopt rev=1!
const t1 = fn();
if (!t1.shouldApplySnapshot(0, 2)) throw new Error('GET(seq=2,rev=0) should apply initially');
if (!t1.shouldApplySnapshot(1, 1)) throw new Error('Delayed POST(seq=1,rev=1) MUST NOT be dropped!');
if (t1.getState().lastSyncedRevision !== 1) throw new Error('Expected rev=1');

// Case 2: Late GET(seq=1, rev=0) arrives AFTER newer POST(seq=2, rev=1) -> MUST drop rev=0!
const t2 = fn();
if (!t2.shouldApplySnapshot(1, 2)) throw new Error('POST(seq=2,rev=1) should apply');
if (t2.shouldApplySnapshot(0, 1)) throw new Error('Late GET(seq=1,rev=0) MUST be dropped!');

// Case 3: Equal revision tie-break by seq
const t3 = fn();
if (!t3.shouldApplySnapshot(2, 5)) throw new Error('seq=5 rev=2 should apply');
if (t3.shouldApplySnapshot(2, 4)) throw new Error('older seq=4 at same rev=2 should drop');
if (!t3.shouldApplySnapshot(2, 6)) throw new Error('newer seq=6 at same rev=2 should apply');
console.log('OK');
"""
        proc = subprocess.run(
            [node_bin, "-e", node_probe, str(APP_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert proc.stdout.strip() == "OK"


def test_serve_review_lan_auth_delivery_redaction_cookie_isolation_and_hotswap(tmp_path: Path) -> None:
    registry = tmp_path / "lan_registry"
    html_a_v1 = _render_test_html(tmp_path, "a_v1", package_id="pkg-a-v1", draft_id="draft_a1", version_label="V1")
    html_a_v2 = _render_test_html(tmp_path, "a_v2", package_id="pkg-a-v2", draft_id="draft_a2", version_label="V2")
    html_b_v1 = _render_test_html(tmp_path, "b_v1", package_id="pkg-b-v1", draft_id="draft_b1", version_label="V1")

    try:
        # 1. Start two concurrent --lan sessions on same host (ephemeral ports)
        res_a = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_alpha",
            "--html",
            str(html_a_v1),
            "--port",
            "0",
            "--lan",
            "--registry-dir",
            str(registry),
        )
        assert res_a.returncode == 0, res_a.stderr
        info_a = json.loads(res_a.stdout)
        assert info_a["mode"] == "lan"
        assert info_a["opened_browser"] is False
        assert "authorized_local_url" in info_a
        assert "?token=" in info_a["authorized_local_url"]
        token_a = info_a["authorized_local_url"].split("?token=", 1)[1]
        port_a = info_a["port"]
        origin_a = f"http://127.0.0.1:{port_a}"

        res_b = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_beta",
            "--html",
            str(html_b_v1),
            "--port",
            "0",
            "--lan",
            "--registry-dir",
            str(registry),
        )
        assert res_b.returncode == 0, res_b.stderr
        info_b = json.loads(res_b.stdout)
        assert info_a["cookie_name"] != info_b["cookie_name"]
        port_b = info_b["port"]
        origin_b = f"http://127.0.0.1:{port_b}"

        # 2. Default status & /api/health redact plaintext token
        st_default = _run_py(SERVE_SCRIPT, "status", "--session", "sess_alpha", "--registry-dir", str(registry))
        assert st_default.returncode == 0
        assert token_a not in st_default.stdout
        assert json.loads(st_default.stdout)["token_configured"] is True

        st_auth = _run_py(
            SERVE_SCRIPT, "status", "--session", "sess_alpha", "--registry-dir", str(registry), "--show-authorized-urls"
        )
        assert st_auth.returncode == 0
        assert token_a in st_auth.stdout

        # 3. Unauthenticated requests get 403
        raw_opener = urllib.request.build_opener()
        for url in (f"{origin_a}/", f"{origin_a}/api/state", f"{origin_a}/download/html"):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                raw_opener.open(url, timeout=5)
            assert exc_info.value.code == 403

        # 4. Brand-new browser CookieJar opens BOTH sess_alpha and sess_beta on same host -> NO cookie collision!
        jar = http.cookiejar.CookieJar()
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        with browser.open(info_a["authorized_local_url"], timeout=5) as resp:
            assert resp.status == 200
            assert "pkg-a-v1" in resp.read().decode("utf-8")

        with browser.open(info_b["authorized_local_url"], timeout=5) as resp:
            assert resp.status == 200
            assert "pkg-b-v1" in resp.read().decode("utf-8")

        # Save & refresh on sess_alpha WITHOUT ?token= (using only scoped HttpOnly cookie)
        code_a, body_a = _http_post_json(
            browser,
            f"{origin_a}/api/state",
            {
                "package_id": "pkg-a-v1",
                "base_revision": 0,
                "client_ops": {
                    "upsertComments": [{"id": "lan-c1", "entryId": "S01-001", "status": "修改", "text": "跨机批注", "baseRev": 0}]
                },
            },
            origin=origin_a,
        )
        assert code_a == 200 and body_a["state_revision"] == 1

        # Refresh / and /api/state on BOTH sessions without ?token=
        with browser.open(f"{origin_a}/", timeout=5) as resp:
            assert resp.status == 200
        with browser.open(f"{origin_a}/api/state", timeout=5) as resp:
            st_a = json.loads(resp.read().decode("utf-8"))
            assert len(st_a["comments"]) == 1 and st_a["comments"][0]["text"] == "跨机批注"
        with browser.open(f"{origin_b}/api/state", timeout=5) as resp:
            assert resp.status == 200

        # 5. Daemon log redacts ?token= to token=REDACTED and NEVER leaks token_a
        log_text = Path(info_a["log_path"]).read_text(encoding="utf-8")
        assert token_a not in log_text
        assert "token=REDACTED" in log_text

        # 6. Hot-swap sess_alpha V1 -> V2 inherits mode="lan", port, and access_token; old package_id gets 409!
        res_a2 = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_alpha",
            "--html",
            str(html_a_v2),
            "--registry-dir",
            str(registry),
        )
        assert res_a2.returncode == 0, res_a2.stderr
        info_a2 = json.loads(res_a2.stdout)
        assert info_a2["mode"] == "lan"
        assert info_a2["port"] == port_a
        assert info_a2["authorized_local_url"].endswith(f"?token={token_a}")

        # Same browser cookie still works immediately on V2; stale V1 POST returns 409 Conflict!
        with browser.open(f"{origin_a}/", timeout=5) as resp:
            assert resp.status == 200 and "pkg-a-v2" in resp.read().decode("utf-8")
        stale_code, _ = _http_post_json(
            browser,
            f"{origin_a}/api/state",
            {"package_id": "pkg-a-v1", "base_revision": 1, "client_ops": {}},
            origin=origin_a,
        )
        assert stale_code == 409

        # 7. Non-loopback unauthenticated /api/health hides server_id, pid, state_path
        srv_mod = _load_module("serve_review_health_check", SERVE_SCRIPT)
        store = srv_mod.ReviewStateStore(tmp_path / "h_state.json", tmp_path / "h_bak", {"package_id": "pkg-h", "title": "t", "version": "V1", "mode": "review"})
        bind_info = {"bind_address": "::", "dual_stack": True, "warning": None}
        handler_cls = srv_mod.make_handler(
            html_a_v1,
            store,
            "lan",
            bind_info,
            server_id="srv_secret_id",
            cookie_name="roughcut_review_session_h",
            access_token="secret_tok_value",
            download_name="a_v1.html",
        )
        fake_handler = object.__new__(handler_cls)
        fake_handler.client_address = ("192.168.1.88", 55555)
        fake_handler.headers = {}
        fake_handler.path = "/api/health"
        fake_handler.server = type("S", (), {"server_address": ("::", 8765)})()
        captured: dict[str, Any] = {}
        fake_handler._send_json = lambda status, obj, extra_headers=None: captured.update({"status": status, "body": obj})
        fake_handler.do_GET()
        assert captured["status"] == 200
        assert captured["body"] == {"ok": True, "mode": "lan", "package_id": "pkg-h", "port": 8765}
        assert "server_id" not in captured["body"]
        assert "state_path" not in captured["body"]
        assert "pid" not in captured["body"]

        # 8. State/registry inside Roughcut project directory is refused
        fake_rc = tmp_path / "rc_forbidden_proj"
        (fake_rc / "transcripts").mkdir(parents=True)
        (fake_rc / "project.json").write_text("{}", encoding="utf-8")
        bad_reg = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_bad_reg",
            "--html",
            str(html_a_v1),
            "--port",
            "0",
            "--registry-dir",
            str(fake_rc / "reg"),
        )
        assert bad_reg.returncode == 1
        assert "Roughcut project directory" in bad_reg.stderr
    finally:
        _run_py(SERVE_SCRIPT, "stop", "--session", "sess_alpha", "--registry-dir", str(registry))
        _run_py(SERVE_SCRIPT, "stop", "--session", "sess_beta", "--registry-dir", str(registry))


def test_prep_scene_media_exclusive_run_dir_and_isolation_guards(tmp_path: Path) -> None:
    prep = _load_module("prep_scene_media", PREP_SCRIPT)

    # 1. Verify FFmpeg uses -n (no-clobber) and never -y
    src_text = PREP_SCRIPT.read_text(encoding="utf-8")
    assert '"-n"' in src_text
    assert '"-y"' not in src_text
    assert 'open(path, "x"' in src_text

    # 2. Valid external out-dir always creates distinct exclusive run_<ts>_<rand8> subdirs
    src_dir = tmp_path / "media_source"
    src_dir.mkdir()
    fake_video = src_dir / "clip.mp4"
    fake_video.write_bytes(b"fake")
    scratch_root = tmp_path / "scratch_out"

    run1 = prep.validate_and_create_run_dir(scratch_root, [fake_video])
    run2 = prep.validate_and_create_run_dir(scratch_root, [fake_video])
    assert run1 != run2
    assert run1.name.startswith("run_") and run2.name.startswith("run_")
    assert run1.parent == scratch_root.resolve()

    # 3. Refuses Roughcut project directory and subdirectories inside it
    rc_proj = tmp_path / "my_rc_proj"
    (rc_proj / "transcripts").mkdir(parents=True)
    (rc_proj / "project.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Roughcut project directory"):
        prep.validate_and_create_run_dir(rc_proj / "sub", [fake_video])

    # 4. Refuses source media directory and subdirectories inside it
    with pytest.raises(ValueError, match="source media directory"):
        prep.validate_and_create_run_dir(src_dir / "nested", [fake_video])

    # 5. Refuses symlink output dir and symlink ancestor
    real_target = tmp_path / "real_dir"
    real_target.mkdir()
    link_dir = tmp_path / "symlink_out"
    try:
        link_dir.symlink_to(real_target, target_is_directory=True)
    except OSError:
        pytest.skip("OS does not permit unprivileged directory symlinks in this test environment")
    with pytest.raises(ValueError, match="symlink"):
        prep.validate_and_create_run_dir(link_dir, [fake_video])
    with pytest.raises(ValueError, match="symlink"):
        prep.validate_and_create_run_dir(link_dir / "child", [fake_video])

    # 6. P2-2: Refuses symlink input media in both clip and storyboard CLI commands
    link_media = tmp_path / "symlink_clip.mp4"
    try:
        link_media.symlink_to(fake_video)
    except OSError:
        pytest.skip("OS does not permit unprivileged file symlinks in this test environment")

    clip_sym = _run_py(
        PREP_SCRIPT,
        "clip",
        "--main",
        str(link_media),
        "--out-dir",
        str(scratch_root),
    )
    assert clip_sym.returncode == 1
    assert "symlink" in clip_sym.stderr.lower()

    sb_sym = _run_py(
        PREP_SCRIPT,
        "storyboard",
        "--input",
        str(link_media),
        "--out-dir",
        str(scratch_root),
    )
    assert sb_sym.returncode == 1
    assert "symlink" in sb_sym.stderr.lower()


def test_review_hardening_placeholders_collisions_token_query_sync_and_session_lock(tmp_path: Path) -> None:
    srv_mod = _load_module("serve_review_hardening", SERVE_SCRIPT)

    # 1. P2-1: Title containing __DATA_JSON__ / __APP_JS__ must NOT hijack template placeholders
    tricky_data = _sample_review_data(package_id="pkg-placeholder-safe")
    tricky_data["title"] = "《__DATA_JSON__ 与 __APP_JS__ 标题》"
    tricky_in = tmp_path / "tricky.json"
    tricky_out = tmp_path / "tricky.html"
    tricky_in.write_text(json.dumps(tricky_data, ensure_ascii=False), encoding="utf-8")
    tricky_res = _run_py(
        RENDER_SCRIPT, "--input", str(tricky_in), "--output", str(tricky_out), "--require-roughcut-binding"
    )
    assert tricky_res.returncode == 0, tricky_res.stderr
    extracted = srv_mod.extract_metadata_from_html(tricky_out)
    assert extracted["package_id"] == "pkg-placeholder-safe"
    assert "__DATA_JSON__" in extracted["title"]

    # 2. P1-8: Under simulated Windows CP1252 pipe, render_review_page --schema still outputs UTF-8 JSON cleanly
    cp_schema = _run_py(
        RENDER_SCRIPT,
        "--schema",
        env_override={"PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252"},
    )
    assert cp_schema.returncode == 0, cp_schema.stderr
    assert "示例人物专题" in cp_schema.stdout

    # 3. P1-6: Collision-free cookies, session files, and non-ASCII package state paths
    reg = tmp_path / "collision_reg"
    assert srv_mod._safe_cookie_name("review.one", "p") != srv_mod._safe_cookie_name("review_one", "p")
    assert srv_mod._session_file(reg, "review.one") != srv_mod._session_file(reg, "review_one")
    st1, bak1 = srv_mod._default_state_and_backup(tricky_out, "稿件一")
    st2, bak2 = srv_mod._default_state_and_backup(tricky_out, "稿件二")
    assert st1 != st2
    assert bak1 != bak2

    # 4. P1-7: Percent-encoded %74oken query key is rejected by LAN auth AND redacted in daemon logs
    lan_reg = tmp_path / "lan_tok_reg"
    try:
        st_lan = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "review.one",
            "--html",
            str(tricky_out),
            "--port",
            "0",
            "--lan",
            "--registry-dir",
            str(lan_reg),
        )
        assert st_lan.returncode == 0, st_lan.stderr
        lan_info = json.loads(st_lan.stdout)
        tok = lan_info["authorized_local_url"].split("?token=", 1)[1]
        origin = f"http://127.0.0.1:{lan_info['port']}"
        raw_opener = urllib.request.build_opener()
        with pytest.raises(urllib.error.HTTPError) as exc_enc:
            raw_opener.open(f"{origin}/?%74oken={tok}", timeout=5)
        assert exc_enc.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as exc_case:
            raw_opener.open(f"{origin}/?TOKEN={tok}", timeout=5)
        assert exc_case.value.code == 403
        log_text = Path(lan_info["log_path"]).read_text(encoding="utf-8")
        assert tok not in log_text
    finally:
        _run_py(SERVE_SCRIPT, "stop", "--session", "review.one", "--registry-dir", str(lan_reg))

    assert "SECRET123" not in srv_mod.redact_token_text("GET /?%74oken=SECRET123 HTTP/1.1", access_token="SECRET123")
    assert "SECRET123" not in srv_mod.redact_token_text("GET /?other=SECRET123 HTTP/1.1", access_token="SECRET123")

    # 5. P1-5: Concurrent start on the same session serializes cleanly with ZERO orphaned daemon
    conc_reg = tmp_path / "conc_reg"
    h1 = _render_test_html(tmp_path, "conc_1", package_id="pkg-conc-1", draft_id="draft_c1", version_label="V1")
    h2 = _render_test_html(tmp_path, "conc_2", package_id="pkg-conc-2", draft_id="draft_c2", version_label="V2")
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                _run_py,
                SERVE_SCRIPT,
                "start",
                "--session",
                "sess_race",
                "--html",
                str(h1),
                "--port",
                "0",
                "--registry-dir",
                str(conc_reg),
            )
            f2 = pool.submit(
                _run_py,
                SERVE_SCRIPT,
                "start",
                "--session",
                "sess_race",
                "--html",
                str(h2),
                "--port",
                "0",
                "--registry-dir",
                str(conc_reg),
            )
            r1 = f1.result()
            r2 = f2.result()
        assert r1.returncode == 0, r1.stderr
        assert r2.returncode == 0, r2.stderr
        info1 = json.loads(r1.stdout)
        info2 = json.loads(r2.stdout)

        st_final = _run_py(SERVE_SCRIPT, "status", "--session", "sess_race", "--registry-dir", str(conc_reg))
        assert st_final.returncode == 0
        final_info = json.loads(st_final.stdout)
        assert final_info["running"] is True
        winner_pid = int(final_info["pid"])
        loser_pid = int(info1["pid"]) if int(info2["pid"]) == winner_pid else int(info2["pid"])
        assert loser_pid != winner_pid
        assert not srv_mod._is_pid_alive(loser_pid), "Concurrent start must never leave an orphaned daemon!"
    finally:
        _run_py(SERVE_SCRIPT, "stop", "--session", "sess_race", "--registry-dir", str(conc_reg))

    # 6. P1-3, P1-4, R2-P1, R3-P1, R4-P1: Verify reconcileBatchAck, refreshConflictsWithRemote, createTabRecoveryManager & SecurityError safety
    js_text = APP_JS.read_text(encoding="utf-8")
    assert "RECOVERY_BUCKET_PREFIX" in js_text and "TAB_INSTANCE_ID" in js_text
    assert "存在并发冲突待处理" in js_text
    assert "function createTabRecoveryManager()" in js_text
    assert "function getSafeLocalStorage()" in js_text
    assert "deletedIds.includes(cf.commentId)" in js_text
    assert "cf.action === 'clear' ? '' : $('comment').value" not in js_text
    # Zero executable references to sessionStorage (prevents SecurityError & Duplicate Tab ID cloning)
    non_comment_js = "\n".join(line for line in js_text.splitlines() if not line.lstrip().startswith("//"))
    assert "sessionStorage" not in non_comment_js
    node_bin = shutil.which("node")
    if node_bin:
        node_sync_probe = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const matchKey = code.match(/function makeConflictKey\(cf\)\s*\{[\s\S]*?\n  \}/);
const matchAck = code.match(/function reconcileBatchAck\(params\)\s*\{[\s\S]*?\n  \}/);
const matchRefresh = code.match(/function refreshConflictsWithRemote\(unresolvedConflicts,\s*remoteState\)\s*\{[\s\S]*?\n  \}/);
const matchTab = code.match(/function createTabRecoveryManager\(\)\s*\{[\s\S]*?\n  \}/);
if (!matchKey) { throw new Error('makeConflictKey not found'); }
if (!matchAck) { throw new Error('reconcileBatchAck not found'); }
if (!matchRefresh) { throw new Error('refreshConflictsWithRemote not found'); }
if (!matchTab) { throw new Error('createTabRecoveryManager not found'); }
const sandbox = { Map, Set, Array, Object, Number, Math, Date, JSON, String };
vm.runInNewContext(matchKey[0] + '\n' + matchRefresh[0] + '\n' + matchAck[0] + '\n' + matchTab[0], sandbox);
const { makeConflictKey, reconcileBatchAck, refreshConflictsWithRemote, createTabRecoveryManager } = sandbox;

// Case A (P1-3): Comment conflict stops retry loop & preserves localComment in unresolvedConflicts
{
  const dirtyCommentUpserts = new Map([
    ['c1', { op: { id: 'c1', entryId: 'S01-001', text: '本端编辑', status: '修改' }, baseRev: 1, editGen: 5 }],
  ]);
  const dirtyCommentDeletes = new Set();
  const dirtyDraftUpserts = new Map();
  const dirtyDraftClears = new Map();
  const unresolvedConflicts = [];
  const batch = {
    upsertComments: [{ id: 'c1', entryId: 'S01-001', text: '本端编辑', status: '修改', baseRev: 1 }],
    deleteCommentIds: [],
    upsertDrafts: [],
    clearDrafts: [],
    meta: {
      commentUpsertGens: new Map([['c1', 5]]),
      draftUpsertGens: new Map(),
      draftClearGens: new Map(),
      deletedIds: new Set(),
    },
  };
  const hadConflicts = reconcileBatchAck({
    batch,
    conflicts: [{
      kind: 'comment',
      commentId: 'c1',
      baseRev: 1,
      server_rev: 2,
      server_value: { id: 'c1', entryId: 'S01-001', text: '另一端已保存', status: '修改', rev: 2 },
    }],
    remoteState: {
      state_revision: 2,
      comments: [{ id: 'c1', entryId: 'S01-001', text: '另一端已保存', status: '修改', rev: 2 }],
      drafts: {},
      draftClearedRev: {},
    },
    dirtyCommentUpserts,
    dirtyCommentDeletes,
    dirtyDraftUpserts,
    dirtyDraftClears,
    unresolvedConflicts,
  });
  if (!hadConflicts) throw new Error('Expected hadConflicts=true for comment conflict');
  if (dirtyCommentUpserts.size !== 0) throw new Error('Conflicted comment must be removed from dirtyCommentUpserts to stop 50ms retry loop');
  if (unresolvedConflicts.length !== 1) throw new Error('Expected 1 unresolved comment conflict');
  if (unresolvedConflicts[0].kind !== 'comment' || unresolvedConflicts[0].server_rev !== 2 || unresolvedConflicts[0].localComment.text !== '本端编辑') {
    throw new Error('Unexpected unresolved conflict payload: ' + JSON.stringify(unresolvedConflicts[0]));
  }
  // R2-P1: Newer remote snapshot advances recorded conflict's server_rev & server_value so Accept Server never regresses
  refreshConflictsWithRemote(unresolvedConflicts, {
    state_revision: 5,
    comments: [{ id: 'c1', entryId: 'S01-001', text: '最新第5版', status: '核实', rev: 5 }],
    deletedIds: [],
    drafts: {},
    draftClearedRev: {},
  });
  if (unresolvedConflicts[0].server_rev !== 5 || unresolvedConflicts[0].server_value.text !== '最新第5版') {
    throw new Error('refreshConflictsWithRemote failed to update stale conflict to rev 5');
  }
}

// Case B (P1-4): Continuous typing while POST #1 is in flight advances newer op's baseRev so POST #2 never self-conflicts
{
  const dirtyCommentUpserts = new Map();
  const dirtyCommentDeletes = new Set();
  const dirtyDraftUpserts = new Map([
    ['S01-001', { text: 'AB', status: '修改', quote: '', baseRev: 0, editGen: 2 }],
  ]);
  const dirtyDraftClears = new Map();
  const unresolvedConflicts = [];
  const batch1 = {
    upsertComments: [],
    deleteCommentIds: [],
    upsertDrafts: [{ entryId: 'S01-001', text: 'A', status: '修改', quote: '', baseRev: 0 }],
    clearDrafts: [],
    meta: {
      commentUpsertGens: new Map(),
      draftUpsertGens: new Map([['S01-001', 1]]),
      draftClearGens: new Map(),
      deletedIds: new Set(),
    },
  };
  const hadConflicts = reconcileBatchAck({
    batch: batch1,
    conflicts: [],
    remoteState: {
      state_revision: 1,
      comments: [],
      drafts: { 'S01-001': { text: 'A', status: '修改', quote: '', rev: 1 } },
      draftClearedRev: {},
    },
    dirtyCommentUpserts,
    dirtyCommentDeletes,
    dirtyDraftUpserts,
    dirtyDraftClears,
    unresolvedConflicts,
  });
  if (hadConflicts) throw new Error('Batch 1 should not conflict');
  const nextOp = dirtyDraftUpserts.get('S01-001');
  if (!nextOp || nextOp.editGen !== 2 || nextOp.text !== 'AB') throw new Error('Newer draft editGen=2 must remain pending');
  if (nextOp.baseRev !== 1) throw new Error('Expected baseRev to advance from 0 to 1, got ' + nextOp.baseRev);
}

// Case C (P1-4 clear -> re-type while clear POST in flight): advances baseRev to draftClearedRev
{
  const dirtyCommentUpserts = new Map();
  const dirtyCommentDeletes = new Set();
  const dirtyDraftUpserts = new Map([
    ['S01-001', { text: '重输', status: '修改', quote: '', baseRev: 1, editGen: 4 }],
  ]);
  const dirtyDraftClears = new Map();
  const unresolvedConflicts = [];
  const clearBatch = {
    upsertComments: [],
    deleteCommentIds: [],
    upsertDrafts: [],
    clearDrafts: [{ entryId: 'S01-001', baseRev: 1 }],
    meta: {
      commentUpsertGens: new Map(),
      draftUpsertGens: new Map(),
      draftClearGens: new Map([['S01-001', 3]]),
      deletedIds: new Set(),
    },
  };
  reconcileBatchAck({
    batch: clearBatch,
    conflicts: [],
    remoteState: {
      state_revision: 2,
      comments: [],
      drafts: {},
      draftClearedRev: { 'S01-001': 2 },
    },
    dirtyCommentUpserts,
    dirtyCommentDeletes,
    dirtyDraftUpserts,
    dirtyDraftClears,
    unresolvedConflicts,
  });
  if (dirtyDraftUpserts.get('S01-001').baseRev !== 2) {
    throw new Error('Expected baseRev to advance to cleared rev 2');
  }
}

// Case D (R2-P1): Conflicted upsert superseded by newer local clear MUST record action='clear', localDraft=null
{
  const dirtyCommentUpserts = new Map();
  const dirtyCommentDeletes = new Set();
  const dirtyDraftUpserts = new Map();
  const dirtyDraftClears = new Map([['S01-001', { baseRev: 0, editGen: 2 }]]);
  const unresolvedConflicts = [];
  const upsertBatch = {
    upsertComments: [],
    deleteCommentIds: [],
    upsertDrafts: [{ entryId: 'S01-001', text: '旧输入', status: '修改', quote: '', baseRev: 0 }],
    clearDrafts: [],
    meta: {
      commentUpsertGens: new Map(),
      draftUpsertGens: new Map([['S01-001', 1]]),
      draftClearGens: new Map(),
      deletedIds: new Set(),
    },
  };
  const hadConflicts = reconcileBatchAck({
    batch: upsertBatch,
    conflicts: [{
      kind: 'draft',
      action: 'upsert',
      entryId: 'S01-001',
      baseRev: 0,
      server_rev: 2,
      server_value: { text: '另一端新草稿', status: '修改', quote: '', rev: 2 },
    }],
    remoteState: {
      state_revision: 2,
      comments: [],
      drafts: { 'S01-001': { text: '另一端新草稿', status: '修改', quote: '', rev: 2 } },
      draftClearedRev: {},
    },
    dirtyCommentUpserts,
    dirtyCommentDeletes,
    dirtyDraftUpserts,
    dirtyDraftClears,
    unresolvedConflicts,
  });
  if (!hadConflicts || unresolvedConflicts.length !== 1) throw new Error('Expected 1 draft conflict');
  if (unresolvedConflicts[0].action !== 'clear' || unresolvedConflicts[0].localDraft !== null) {
    throw new Error('Expected action=clear & localDraft=null, got ' + JSON.stringify(unresolvedConflicts[0]));
  }
  if (dirtyDraftClears.size !== 0) throw new Error('dirtyDraftClears must be cleared after recording conflict');
}

// Case E (R3-P1): Late rev-2 POST comment conflict arriving AFTER newer rev-3 GET deleted c1 MUST NOT register conflict / resurrect c1
{
  const dirtyCommentUpserts = new Map([
    ['c1', { op: { id: 'c1', entryId: 'S01-001', text: '过期编辑', status: '修改' }, baseRev: 1, editGen: 2 }],
  ]);
  const dirtyCommentDeletes = new Set();
  const dirtyDraftUpserts = new Map();
  const dirtyDraftClears = new Map();
  const unresolvedConflicts = [];
  const lateBatch = {
    upsertComments: [{ id: 'c1', entryId: 'S01-001', text: '过期编辑', status: '修改', baseRev: 1 }],
    deleteCommentIds: [],
    upsertDrafts: [],
    clearDrafts: [],
    meta: {
      commentUpsertGens: new Map([['c1', 2]]),
      draftUpsertGens: new Map(),
      draftClearGens: new Map(),
      deletedIds: new Set(),
    },
  };
  const hadConflicts = reconcileBatchAck({
    batch: lateBatch,
    conflicts: [{
      kind: 'comment',
      commentId: 'c1',
      baseRev: 1,
      server_rev: 2,
      server_value: { id: 'c1', entryId: 'S01-001', text: '已删批注旧值', status: '修改', rev: 2 },
    }],
    remoteState: {
      state_revision: 2,
      comments: [{ id: 'c1', entryId: 'S01-001', text: '已删批注旧值', status: '修改', rev: 2 }],
      deletedIds: [],
      drafts: {},
      draftClearedRev: {},
    },
    currentAuthoritativeState: {
      state_revision: 3,
      comments: [],
      deletedIds: ['c1'],
      drafts: {},
      draftClearedRev: {},
    },
    dirtyCommentUpserts,
    dirtyCommentDeletes,
    dirtyDraftUpserts,
    dirtyDraftClears,
    unresolvedConflicts,
  });
  if (hadConflicts) throw new Error('Deleted comment conflict must not surface after newer tombstone');
  if (dirtyCommentUpserts.size !== 0) throw new Error('Tombstoned comment must leave dirtyCommentUpserts');
  if (unresolvedConflicts.length !== 0) throw new Error('Tombstoned comment must not enqueue stale conflict');
}

// Case F (R4-P1): Per-instance localStorage keys (zero RMW race, zero Duplicate Tab collision) AND multi-closed-tab conflict preservation!
{
  const makeWebStorage = () => {
    const m = new Map();
    return {
      get length() { return m.size; },
      key: i => Array.from(m.keys())[i] ?? null,
      getItem: k => (m.has(k) ? m.get(k) : null),
      setItem: (k, v) => m.set(k, String(v)),
      removeItem: k => m.delete(k),
    };
  };
  const sharedLocal = makeWebStorage();
  const mgr = createTabRecoveryManager();
  const prefix = 'rc_script_review:pkg:tab_bucket:';
  const cfA = { kind: 'comment', commentId: 'c1', entryId: 'S01-001', server_rev: 2, localComment: { id: 'c1', status: '修改', text: 'TabA编辑', quote: '' } };
  const cfB = { kind: 'comment', commentId: 'c1', entryId: 'S01-001', server_rev: 2, localComment: { id: 'c1', status: '修改', text: 'TabB不同编辑', quote: '' } };

  // Two distinct live tabs write to COMPLETELY SEPARATE keys (zero shared-key RMW overwrite!)
  mgr.writeBucket(sharedLocal, prefix, 'inst-A', { conflicts: [cfA], hasPending: false, pending: null }, 1000);
  mgr.writeBucket(sharedLocal, prefix, 'inst-B', { conflicts: [cfB], hasPending: false, pending: null }, 1100);
  if (!sharedLocal.getItem(prefix + 'inst-A') || !sharedLocal.getItem(prefix + 'inst-B')) {
    throw new Error('Separate per-instance keys must both exist concurrently');
  }

  // Simulated Duplicate Tab gets a brand-new instanceId; empty writeBucket touches ONLY its own key!
  const dupId = mgr.createInstanceId();
  if (dupId === 'inst-A' || dupId === 'inst-B') throw new Error('New instanceId collided');
  const dupLoaded = mgr.loadAndAdopt(sharedLocal, prefix, dupId, 2000, 15000);
  if (dupLoaded.conflicts.length !== 0) throw new Error('Live sibling/duplicate tab must not steal live buckets');
  mgr.writeBucket(sharedLocal, prefix, dupId, { conflicts: [], hasPending: false, pending: null }, 2500);
  if (!sharedLocal.getItem(prefix + 'inst-A') || !sharedLocal.getItem(prefix + 'inst-B')) {
    throw new Error('Empty duplicate tab must NEVER erase original live tab buckets');
  }

  // Close BOTH Tab A and Tab B (different edits to the SAME comment c1!), then open new Tab C -> BOTH edits preserved!
  mgr.markClosed(sharedLocal, prefix, 'inst-A', 3000);
  mgr.markClosed(sharedLocal, prefix, 'inst-B', 3100);
  const cOpened = mgr.loadAndAdopt(sharedLocal, prefix, 'inst-C', 3500, 15000);
  if (cOpened.conflicts.length !== 2) {
    throw new Error('Expected BOTH distinct conflicts on c1 to survive adoption, got ' + cOpened.conflicts.length);
  }
  const texts = cOpened.conflicts.map(x => x.localComment.text).sort();
  if (texts[0] !== 'TabA编辑' || texts[1] !== 'TabB不同编辑') {
    throw new Error('Unexpected recovered conflict texts: ' + JSON.stringify(texts));
  }
}

// Case G (R4-P1): Throwing SecurityError on BOTH sessionStorage and localStorage MUST NOT crash review_app.js init!
{
  const makeEl = () => ({
    textContent: '',
    innerHTML: '',
    value: '',
    checked: false,
    className: '',
    style: {},
    href: '',
    download: '',
    classList: { add() {}, remove() {}, toggle() {} },
    addEventListener() {},
    focus() {},
    click() {},
  });
  const elements = new Map();
  const domCtx = {
    DATA: {
      package_id: 'pkg-sec',
      title: '测试',
      version: 'V1',
      mode: 'review',
      exact_total_seconds: 5,
      sections: [{ id: '01', title: '第一章', exactSeconds: 5, excerptCount: 1 }],
      entries: [{ id: 'S01-001', chapter: '01', type: '同期声', text: '内容', exactSeconds: 5 }],
    },
    document: {
      getElementById: id => {
        if (!elements.has(id)) elements.set(id, makeEl());
        return elements.get(id);
      },
      visibilityState: 'visible',
    },
    location: { protocol: 'file:', href: 'file:///review.html', search: '', pathname: '/review.html', hash: '' },
    history: { replaceState() {} },
    navigator: {},
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval() {},
    URL,
    Blob,
    Map,
    Set,
    Array,
    Object,
    Number,
    Math,
    Date,
    JSON,
    String,
    RegExp,
    Error,
  };
  domCtx.window = domCtx;
  domCtx.self = domCtx;
  domCtx.top = domCtx;
  domCtx.addEventListener = () => {};
  Object.defineProperty(domCtx, 'sessionStorage', {
    get() { throw new Error('SecurityError: sessionStorage denied'); },
  });
  Object.defineProperty(domCtx, 'localStorage', {
    get() { throw new Error('SecurityError: localStorage denied'); },
  });
  vm.runInNewContext(code, domCtx);
  if (!domCtx.__ROUGHCUT_REVIEW_SYNC_HELPER__ || !elements.get('headerTitle').textContent) {
    throw new Error('review_app.js failed to complete initialization under SecurityError storage restriction');
  }
}

// Helper to build a minimal interactive DOM harness for review_app.js end-to-end tests
const createAppHarness = (storage, { confirmFn = () => true, entries = null } = {}) => {
  const elements = new Map();
  let lastExportText = null;
  const makeEl = () => {
    const classes = new Set();
    const listeners = new Map();
    return {
      textContent: '',
      innerHTML: '',
      value: '',
      checked: false,
      className: '',
      style: {},
      href: '',
      download: '',
      dataset: {},
      classList: {
        add: c => classes.add(c),
        remove: c => classes.delete(c),
        toggle: c => (classes.has(c) ? classes.delete(c) : classes.add(c)),
        contains: c => classes.has(c),
      },
      addEventListener: (ev, fn) => {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      dispatch: (ev, payload = {}) => {
        for (const fn of (listeners.get(ev) || [])) fn(payload);
      },
      focus() {},
      click() { this.dispatch('click', { target: { closest: () => null } }); },
      remove() {},
    };
  };
  const FakeBlob = class {
    constructor(parts) { this._txt = parts.join(''); }
  };
  const domCtx = {
    DATA: {
      package_id: 'pkg-e2e',
      title: '测试',
      version: 'V1',
      mode: 'review',
      exact_total_seconds: 10,
      sections: [{ id: '01', title: '第一章', exactSeconds: 10, excerptCount: 2 }],
      entries: entries || [
        { id: 'S01-001', chapter: '01', type: '同期声', text: '第一段', exactSeconds: 5 },
        { id: 'S01-002', chapter: '01', type: '同期声', text: '第二段', exactSeconds: 5 },
      ],
    },
    document: {
      getElementById: id => {
        if (!elements.has(id)) elements.set(id, makeEl());
        return elements.get(id);
      },
      createElement: () => makeEl(),
      body: { appendChild() {} },
      visibilityState: 'visible',
    },
    location: { protocol: 'file:', href: 'file:///review.html', search: '', pathname: '/review.html', hash: '' },
    history: { replaceState() {} },
    navigator: {},
    confirm: confirmFn,
    alert: () => {},
    getSelection: () => null,
    localStorage: storage,
    setTimeout: () => 1,
    clearTimeout() {},
    setInterval: () => 1,
    clearInterval() {},
    URL: {
      createObjectURL: b => { lastExportText = b._txt; return 'blob:test'; },
      revokeObjectURL() {},
    },
    Blob: FakeBlob,
    Map, Set, Array, Object, Number, Math, Date, JSON, String, RegExp, Error,
  };
  domCtx.window = domCtx;
  domCtx.self = domCtx;
  domCtx.top = domCtx;
  domCtx.addEventListener = () => {};
  vm.runInNewContext(code, domCtx);
  return { domCtx, elements, getLastExport: () => lastExportText };
};

// Case H (Post-R5 fix #2): Offline multi-tab reopen MUST overlay recovered pending commentUpserts/commentDeletes into comments & JSON export, AND warn if unresolved conflicts exist!
{
  const makeWebStorage = () => {
    const m = new Map();
    return {
      get length() { return m.size; },
      key: i => Array.from(m.keys())[i] ?? null,
      getItem: k => (m.has(k) ? m.get(k) : null),
      setItem: (k, v) => m.set(k, String(v)),
      removeItem: k => m.delete(k),
    };
  };
  const store = makeWebStorage();
  const prefix = 'rc_script_review:pkg-e2e';
  const bucketPrefix = prefix + ':tab_bucket:';
  const noteA = { id: 'note-A', entryId: 'S01-001', status: '修改', quote: '', text: '离线标签A批注', created: 't1', createdTs: 1, updatedTs: 1 };
  const noteB = { id: 'note-B', entryId: 'S01-002', status: '核实', quote: '', text: '离线标签B批注', created: 't2', createdTs: 2, updatedTs: 2 };
  const noteDel = { id: 'note-DEL', entryId: 'S01-002', status: '删减', quote: '', text: '已被标签A删除', created: 't0', createdTs: 0, updatedTs: 0 };

  // Shared KEY only contains Tab B's last write (missing noteA, still containing noteDel).
  store.setItem(prefix + ':comments', JSON.stringify([noteB, noteDel]));
  // Tab A closed with noteA upsert + noteDel delete in its per-instance recovery bucket.
  store.setItem(bucketPrefix + 'inst-A', JSON.stringify({
    updatedAt: 1000,
    closed: true,
    conflicts: [],
    pending: {
      commentUpserts: [{ id: 'note-A', op: noteA, baseRev: 0 }],
      commentDeletes: ['note-DEL'],
      draftUpserts: [],
      draftClears: [],
    },
  }));
  // Tab B closed with noteB upsert in its per-instance recovery bucket.
  store.setItem(bucketPrefix + 'inst-B', JSON.stringify({
    updatedAt: 1100,
    closed: true,
    conflicts: [],
    pending: {
      commentUpserts: [{ id: 'note-B', op: noteB, baseRev: 0 }],
      commentDeletes: [],
      draftUpserts: [],
      draftClears: [],
    },
  }));

  const { elements, getLastExport } = createAppHarness(store);
  elements.get('exportJson').click();
  const exportedRaw = getLastExport();
  if (!exportedRaw) throw new Error('Expected offline exportJson to emit JSON report');
  const exported = JSON.parse(exportedRaw);
  const exportedIds = exported.comments.map(c => c.id).sort();
  if (JSON.stringify(exportedIds) !== JSON.stringify(['note-A', 'note-B'])) {
    throw new Error('Offline reopen export must include BOTH note-A and note-B and exclude note-DEL, got: ' + JSON.stringify(exportedIds));
  }
  const healed = JSON.parse(store.getItem(prefix + ':comments') || '[]').map(c => c.id).sort();
  if (JSON.stringify(healed) !== JSON.stringify(['note-A', 'note-B'])) {
    throw new Error('Shared localStorage comments key must be healed after offline recovery, got: ' + JSON.stringify(healed));
  }

  // Also check export warning when unresolved conflict exists and user cancels export.
  const storeCf = makeWebStorage();
  storeCf.setItem(bucketPrefix + 'inst-cf', JSON.stringify({
    updatedAt: 1000,
    closed: true,
    conflicts: [{ kind: 'comment', commentId: 'c1', entryId: 'S01-001', server_rev: 1, localComment: noteA }],
    pending: null,
  }));
  const confirmMsgs = [];
  const hCf = createAppHarness(storeCf, {
    confirmFn: msg => { confirmMsgs.push(msg); return false; },
  });
  hCf.elements.get('exportJson').click();
  if (!confirmMsgs.some(m => m.includes('未处理的编辑冲突'))) {
    throw new Error('Export must warn when unresolved conflicts exist, got: ' + JSON.stringify(confirmMsgs));
  }
  if (hCf.getLastExport() !== null) {
    throw new Error('Cancelled export under unresolved conflicts must not download file');
  }
}

// Case I (Post-R5 fix #3): Saving the first of TWO distinct recovered draft conflicts on S01-001 MUST preserve the second conflict!
{
  const makeWebStorage = () => {
    const m = new Map();
    return {
      get length() { return m.size; },
      key: i => Array.from(m.keys())[i] ?? null,
      getItem: k => (m.has(k) ? m.get(k) : null),
      setItem: (k, v) => m.set(k, String(v)),
      removeItem: k => m.delete(k),
    };
  };
  const store = makeWebStorage();
  const bucketPrefix = 'rc_script_review:pkg-e2e:tab_bucket:';
  // Two closed tabs left two DIFFERENT conflicting drafts on the EXACT same entry S01-001.
  store.setItem(bucketPrefix + 'inst-1', JSON.stringify({
    updatedAt: 1000,
    closed: true,
    conflicts: [{
      kind: 'draft', action: 'upsert', entryId: 'S01-001', server_rev: 2, server_value: null,
      localDraft: { text: '草稿版本A', status: '修改', quote: '' },
    }],
    pending: null,
  }));
  store.setItem(bucketPrefix + 'inst-2', JSON.stringify({
    updatedAt: 1100,
    closed: true,
    conflicts: [{
      kind: 'draft', action: 'upsert', entryId: 'S01-001', server_rev: 2, server_value: null,
      localDraft: { text: '草稿版本B', status: '核实', quote: '' },
    }],
    pending: null,
  }));

  const { elements, getLastExport } = createAppHarness(store);
  // Select S01-001 via clicking entry in #draft
  elements.get('draft').dispatch('click', {
    target: {
      closest: sel => (sel === '.entry' ? { dataset: { id: 'S01-001' }, contains: () => false } : null),
    },
  });
  if (!elements.get('conflictBanner').classList.contains('show')) {
    throw new Error('Expected conflictBanner to be shown with 2 recovered draft conflicts');
  }
  // Keep local on conflict #1 -> loads 草稿版本A -> click Save!
  elements.get('conflictKeepLocal').click();
  if (elements.get('comment').value !== '草稿版本A') {
    throw new Error('Expected conflict #1 draft text 草稿版本A, got: ' + elements.get('comment').value);
  }
  elements.get('save').click();

  // Conflict #2 (草稿版本B) MUST STILL BE PRESENT in the conflict banner!
  if (!elements.get('conflictBanner').classList.contains('show')) {
    throw new Error('Saving conflict #1 must NOT wipe the remaining distinct draft conflict #2 on S01-001');
  }
  elements.get('conflictKeepLocal').click();
  if (elements.get('comment').value !== '草稿版本B') {
    throw new Error('Expected remaining conflict #2 text 草稿版本B after saving #1, got: ' + elements.get('comment').value);
  }
  elements.get('save').click();
  if (elements.get('conflictBanner').classList.contains('show')) {
    throw new Error('Banner should clear once BOTH conflicts have been resolved');
  }
  elements.get('exportJson').click();
  const savedTexts = JSON.parse(getLastExport()).comments.map(c => c.text).sort();
  if (JSON.stringify(savedTexts) !== JSON.stringify(['草稿版本A', '草稿版本B'])) {
    throw new Error('Both saved conflicting drafts must appear in exported comments, got: ' + JSON.stringify(savedTexts));
  }
}

// Case J (Post-R5 item #1 best-effort guard): If a stale bucket is updated mid-adoption by a waking sibling tab, loadAndAdopt MUST skip removing it!
{
  const m = new Map();
  const prefix = 'rc_script_review:pkg-guard:tab_bucket:';
  const staleKey = prefix + 'inst-sleeping';
  const initialVal = JSON.stringify({
    updatedAt: 1000,
    closed: false,
    conflicts: [{ kind: 'draft', action: 'upsert', entryId: 'S01-001', server_rev: 1, localDraft: { text: '旧字', status: '修改', quote: '' } }],
    pending: null,
  });
  const wokenVal = JSON.stringify({
    updatedAt: 30000,
    closed: false,
    conflicts: [{ kind: 'draft', action: 'upsert', entryId: 'S01-001', server_rev: 1, localDraft: { text: '苏醒后新敲的字', status: '修改', quote: '' } }],
    pending: null,
  });
  m.set(staleKey, initialVal);
  let readsOfStale = 0;
  let removedStale = false;
  const raceStore = {
    get length() { return m.size; },
    key: i => Array.from(m.keys())[i] ?? null,
    getItem: k => {
      if (k === staleKey) {
        readsOfStale += 1;
        // On second read (cleanup check), simulate waking sibling tab having written newer state!
        if (readsOfStale >= 2) {
          m.set(staleKey, wokenVal);
          return wokenVal;
        }
      }
      return m.has(k) ? m.get(k) : null;
    },
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: k => {
      if (k === staleKey) removedStale = true;
      m.delete(k);
    },
  };
  const mgr = createTabRecoveryManager();
  mgr.loadAndAdopt(raceStore, prefix, 'inst-new', 30000, 15000);
  if (removedStale || m.get(staleKey) !== wokenVal) {
    throw new Error('Non-destructive cleanup guard must NOT delete a stale key that changed mid-adoption');
  }
}

console.log('SYNC_OK');
"""
        proc = subprocess.run(
            [node_bin, "-e", node_sync_probe, str(APP_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert proc.stdout.strip() == "SYNC_OK"

    # 7. R2-P1 & R3-P1: Terminate failure OR transient health-probe failure while PID is alive MUST preserve session record
    term_reg = tmp_path / "term_fail_reg"
    try:
        st_t1 = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_term",
            "--html",
            str(h1),
            "--port",
            "0",
            "--registry-dir",
            str(term_reg),
        )
        assert st_t1.returncode == 0, st_t1.stderr
        t1_info = json.loads(st_t1.stdout)

        srv_term = _load_module("serve_review_term_fail", SERVE_SCRIPT)
        orig_term = srv_term._terminate_pid
        orig_probe = srv_term._probe_loopback_health
        srv_term._terminate_pid = lambda pid, timeout=3.0: False
        try:
            rc_start = srv_term.main(
                ["start", "--session", "sess_term", "--html", str(h2), "--registry-dir", str(term_reg)]
            )
            assert rc_start == 1
            rc_stop = srv_term.main(["stop", "--session", "sess_term", "--registry-dir", str(term_reg)])
            assert rc_stop == 1
        finally:
            srv_term._terminate_pid = orig_term

        # R3-P1: Transient health probe failure while daemon PID is alive -> BOTH start and stop fail closed & preserve sess_file!
        srv_term._probe_loopback_health = lambda port, timeout=1.5: None
        try:
            rc_probe_start = srv_term.main(
                ["start", "--session", "sess_term", "--html", str(h2), "--registry-dir", str(term_reg)]
            )
            assert rc_probe_start == 1
            rc_probe_stop = srv_term.main(["stop", "--session", "sess_term", "--registry-dir", str(term_reg)])
            assert rc_probe_stop == 1
        finally:
            srv_term._probe_loopback_health = orig_probe

        # Session record is preserved and still points to the live V1 daemon!
        st_after_fail = _run_py(SERVE_SCRIPT, "status", "--session", "sess_term", "--registry-dir", str(term_reg))
        assert st_after_fail.returncode == 0
        after_info = json.loads(st_after_fail.stdout)
        assert after_info["running"] is True
        assert after_info["pid"] == t1_info["pid"]
        assert after_info["package_id"] == "pkg-conc-1"
    finally:
        _run_py(SERVE_SCRIPT, "stop", "--session", "sess_term", "--registry-dir", str(term_reg))

    # 8. P2-3: validate_agent_skills.py compares tool-contract.md byte-for-byte (detects CRLF vs LF drift)
    val_script = ROOT / "scripts" / "validate_agent_skills.py"
    val_text = val_script.read_text(encoding="utf-8")
    assert "CANONICAL_CONTRACT.read_bytes()" in val_text
    assert "skill_contract.read_bytes() != contract" in val_text
    assert "contract_destination.read_bytes()" in val_text
