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
RENDER_TRANSCRIPTS_SCRIPT = SKILL_DIR / "scripts" / "render_transcripts_page.py"
SERVE_SCRIPT = SKILL_DIR / "scripts" / "serve_review.py"
APP_JS = SKILL_DIR / "assets" / "review_app.js"
TRANSCRIPTS_APP_JS = SKILL_DIR / "assets" / "transcripts_app.js"
CANONICAL_CONTRACT = ROOT / "docs" / "agent-tool-contract.md"

PRIVATE_OR_MODEL_RE = re.compile(
    r"/Users/|/Volumes/|C:\\Users\\|@gmail\.com|Google Drive|"
    r"\b(?:Gemini|Claude|GPT-[0-9]|OpenAI|Anthropic|Google|Carbon|Neon|Sol|Opus)\b",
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
    for phrase in (
        "review_package.md",
        "最多 2 轮",
        "不支持独立子代理",
        "防跑崩硬底线",
        "反代码审计",
        "反过度清洗",
        "三棱镜",
        "建设性张力",
        "PASS WITH POLISH",
        "后期精剪可选配料",
        "已确认大纲必达核心节拍与 Brief 明确「必须保留」内容核验",
        "书摘/信件原文叠压卡",
        "Core `approve_draft` 会直接硬拒绝",
        "markdown_export",
        "transcripts/*.json",
    ):
        assert phrase in checklist

    editorial = (SKILL_DIR / "references" / "editorial-principles.md").read_text(encoding="utf-8")
    for phrase in (
        "采访",
        "现场",
        "五类功能",
        "L3",
        "邻域",
        "跨章",
        "事实分歧",
        "脱纲盲捞",
        "精剪减法建议位",
        "PPT",
        "后期精剪可选配料",
        "书摘/信件原文叠压卡",
        "Brief 明确要求“必须保留”的内容及已确认大纲中的必达核心节拍",
        "Core `approve_draft` 会硬拦截",
    ):
        assert phrase in editorial

    create_skill_md = (ROOT / "agent-skill" / "skills" / "create-roughcut" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for phrase in (
        "预期最终成片时长",
        "粗剪目标时长",
        "精剪减法建议位",
        "脱纲盲捞",
        "Core 初稿确认与粗剪生成仍以当前剪辑要求目标的 `+10%` 为硬上限",
    ):
        assert phrase in create_skill_md

    perception = (SKILL_DIR / "references" / "scene-perception.md").read_text(encoding="utf-8")
    for phrase in (
        "多机位联合可用性",
        "--aux",
        "--aux-start",
        "manifest_path",
        "L1",
        "L2",
        "L3",
        "依赖画面成立的无声反应与关键道具动作核验（不受采访跳过豁免）",
    ):
        assert phrase in perception
    assert "作为同期声成立前提或关键情绪/动作推进节点的无声反应" in checklist
    assert "无声反应与关键动作防脑补红线" in editorial

    bridge = (SKILL_DIR / "references" / "roughcut-bridge.md").read_text(encoding="utf-8")
    for phrase in (
        "duration_acceptance",
        "playback_groups()",
        "review_data.json",
        "[文本配音｜出处]",
        "Core `approve_draft` 硬拒绝",
    ):
        assert phrase in bridge

    skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    for state_phrase in ("独立评审：已通过", "独立评审：已执行·待导演拍板", "独立评审：已跳过"):
        assert state_phrase in skill_md


def test_cross_skill_continuous_over_target_and_overlay_whitelist_consistency() -> None:
    """Verify no skill path allows verbal waiver of Core-rejected continuous over_target drafts or drifts on overlay cards."""
    create_md = (ROOT / "agent-skill" / "skills" / "create-roughcut" / "SKILL.md").read_text(encoding="utf-8")
    revise_md = (ROOT / "agent-skill" / "skills" / "revise-roughcut" / "SKILL.md").read_text(encoding="utf-8")
    script_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    editorial_md = (SKILL_DIR / "references" / "editorial-principles.md").read_text(encoding="utf-8")
    checklist_md = (SKILL_DIR / "references" / "review-checklist.md").read_text(encoding="utf-8")
    bridge_md = (SKILL_DIR / "references" / "roughcut-bridge.md").read_text(encoding="utf-8")

    # Every duration readback & approve_draft gate across create/revise/script/bridge must guard continuous_ranges + over_target
    for label, text in (
        ("create-roughcut", create_md),
        ("revise-roughcut", revise_md),
        ("script-roughcut", script_md),
        ("review-checklist", checklist_md),
        ("roughcut-bridge", bridge_md),
    ):
        assert "continuous_ranges" in text and "over_target" in text, f"{label} missing continuous_ranges over_target guard"
        assert "仅限" in text or "硬拒绝" in text, f"{label} missing explicit non-blocking scope qualification"

    # Both approve_draft entry checks (create-roughcut Step 9, script-roughcut Section 3, and bridge section 3) must verify no continuous over_target block
    assert "未处于含 `continuous_ranges` 的 `over_target` Core 硬拒状态" in create_md
    assert '未处于“含 `continuous_ranges` 且 `duration_acceptance.status == "over_target"`' in script_md
    assert "不可仅凭口头接受进入 `approve_draft`" in bridge_md
    bridge_approve_lines = [line for line in bridge_md.splitlines() if "对话批准直通 `approve_draft`" in line]
    assert len(bridge_approve_lines) == 1
    assert "script-roughcut 主文档第三节" in bridge_approve_lines[0]
    assert "含 `continuous_ranges` 且 `over_target` 的 Core 硬拒状态" in bridge_approve_lines[0]
    assert "不得仅凭口头接受调用 `approve_draft`" in revise_md

    # Overlay subtitle whitelist must stay aligned across bridge, editorial, and chief-editor checklist (both quote & verified fact cards)
    assert "原文卡/事实字卡" in bridge_md
    for label, text in (("editorial-principles", editorial_md), ("review-checklist", checklist_md)):
        assert "书摘/信件原文叠压卡与已核实事实字卡" in text, f"{label} drifted from bridge overlay whitelist"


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
        srv_check = _load_module("serve_review_rb_check", SERVE_SCRIPT)
        v1_sha12 = hashlib.sha256(v1_bytes).hexdigest()[:12]
        expected_served_v1 = srv_check._inject_snapshot_meta(v1_bytes, v1_sha12)
        with opener.open(f"{origin}/", timeout=5) as resp:
            assert resp.headers.get("X-Roughcut-Snapshot-Sha") == v1_sha12
            assert resp.read() == expected_served_v1
        with opener.open(f"{origin}/download/html", timeout=5) as resp:
            assert resp.read() == srv_check._sanitize_html_for_download(v1_bytes)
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

        # Verify restored session serves EXACT V1 snapshot HTML & EXACT V1 live state
        status_res = _run_py(SERVE_SCRIPT, "status", "--session", "sess_rb", "--registry-dir", str(registry))
        assert status_res.returncode == 0
        status_data = json.loads(status_res.stdout)
        assert status_data["running"] is True
        assert status_data["package_id"] == "pkg-v1"
        restored_origin = f"http://127.0.0.1:{status_data['port']}"
        with opener.open(f"{restored_origin}/", timeout=5) as resp:
            assert resp.headers.get("X-Roughcut-Snapshot-Sha") == v1_sha12
            assert resp.read() == expected_served_v1
        with opener.open(f"{restored_origin}/download/html", timeout=5) as resp:
            assert resp.read() == srv_check._sanitize_html_for_download(v1_bytes)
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

// Case I (Zero-draft unified UI): Keeping the first of TWO distinct recovered draft conflicts on S01-001 MUST preserve the second conflict and persist both as formal comments!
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
  // Select S01-001 via clicking entry card in #script
  elements.get('script').dispatch('click', {
    target: {
      closest: sel => (sel === '.entry-card' ? { dataset: { id: 'S01-001' }, contains: () => false } : null),
    },
  });
  if (!elements.get('conflictBanner').classList.contains('show')) {
    throw new Error('Expected conflictBanner to be shown with 2 recovered draft conflicts');
  }
  // Keep local on conflict #1 -> directly converts 草稿版本A into a formal comment!
  elements.get('conflictKeepLocal').click();

  // Conflict #2 (草稿版本B) MUST STILL BE PRESENT in the conflict banner!
  if (!elements.get('conflictBanner').classList.contains('show')) {
    throw new Error('Keeping conflict #1 must NOT wipe the remaining distinct draft conflict #2 on S01-001');
  }
  elements.get('conflictKeepLocal').click();
  if (elements.get('conflictBanner').classList.contains('show')) {
    throw new Error('Banner should clear once BOTH conflicts have been resolved');
  }
  elements.get('exportJson').click();
  const savedTexts = JSON.parse(getLastExport()).comments.map(c => c.text).sort();
  if (JSON.stringify(savedTexts) !== JSON.stringify(['草稿版本A', '草稿版本B'])) {
    throw new Error('Both saved conflicting drafts must appear in exported comments, got: ' + JSON.stringify(savedTexts));
  }

  // Cross-paragraph range fields (endEntryId / entryIds / rangeLabel) preserved in makeConflictKey, tab recovery & JSON export!
  const kSingle = makeConflictKey({
    kind: 'comment', commentId: 'cx', entryId: 'S01-001', server_rev: 1,
    localComment: { id: 'cx', entryId: 'S01-001', endEntryId: 'S01-002', entryIds: ['S01-001', 'S01-002'], rangeLabel: 'S01-001～S01-002', text: '跨段删' },
  });
  const kOtherRange = makeConflictKey({
    kind: 'comment', commentId: 'cx', entryId: 'S01-001', server_rev: 1,
    localComment: { id: 'cx', entryId: 'S01-001', endEntryId: 'S01-003', entryIds: ['S01-001', 'S01-002', 'S01-003'], rangeLabel: 'S01-001～S01-003', text: '跨段删' },
  });
  if (kSingle === kOtherRange) {
    throw new Error('makeConflictKey must differentiate distinct cross-paragraph range fields');
  }
  const storeRange = makeWebStorage();
  const rangeComment = {
    id: 'c-range-1', entryId: 'S01-001', endEntryId: 'S01-002',
    entryIds: ['S01-001', 'S01-002'], rangeLabel: 'S01-001～S01-002',
    status: '', text: '跨段合并压缩', quote: '跨段原文', baseRev: 0,
  };
  storeRange.setItem(bucketPrefix + 'inst-range', JSON.stringify({
    updatedAt: 1200, closed: true, conflicts: [],
    pending: { commentUpserts: [{ id: 'c-range-1', baseRev: 0, op: rangeComment }], commentDeletes: [], draftUpserts: [], draftClears: [] },
  }));
  const hRange = createAppHarness(storeRange);
  hRange.elements.get('exportJson').click();
  const expRange = JSON.parse(hRange.getLastExport()).comments.find(c => c.id === 'c-range-1');
  if (!expRange || expRange.endEntryId !== 'S01-002' || JSON.stringify(expRange.entryIds) !== JSON.stringify(['S01-001', 'S01-002']) || expRange.rangeLabel !== 'S01-001～S01-002') {
    throw new Error('Cross-paragraph range fields must survive tab recovery and JSON export, got: ' + JSON.stringify(expRange));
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


def test_offline_html_zero_token_abs_path_and_legacy_comment_escape_sanitization(tmp_path: Path) -> None:
    srv_mod = _load_module("serve_review_sanitize", SERVE_SCRIPT)

    # 1. render_review_page.py scrubs absolute original_file, token= URLs, authorized_* keys, and escapes <!-- as <\u0021--
    data = _sample_review_data(package_id="pkg-clean-offline")
    data["lan_url"] = "http://192.168.1.50:9900/?token=TOPSECRET_JSON&view=1"
    data["mdns_url"] = "http://myhost.local:9900/?token=MDNS_SECRET"
    data["access_token"] = "RAW_ACCESS_TOKEN"
    data["authorized_lan_url"] = "http://192.168.1.50:9900/?token=AUTH_SECRET"
    data["entries"][0]["original_file"] = "/private/media/root/CamA/C0001.mp4"
    data["entries"][0]["text"] = "正文含 <!-- HTML注释 --> 与 </script> 防注入"
    in_path = tmp_path / "dirty_input.json"
    out_path = tmp_path / "clean_output.html"
    in_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    res = _run_py(
        RENDER_SCRIPT,
        "--input",
        str(in_path),
        "--output",
        str(out_path),
        "--lan-url",
        "http://192.168.1.50:9900/?token=CLI_LAN_SECRET&foo=bar",
        "--require-roughcut-binding",
    )
    assert res.returncode == 0, res.stderr
    rendered = out_path.read_text(encoding="utf-8")
    for secret in ("TOPSECRET_JSON", "MDNS_SECRET", "RAW_ACCESS_TOKEN", "AUTH_SECRET", "CLI_LAN_SECRET", "/private/media/root/"):
        assert secret not in rendered
    assert r"<\u0021--" in rendered
    assert "<!--" not in rendered.split("const DATA = ", 1)[1].split(";\n", 1)[0]
    m_embed = srv_mod.DATA_EMBED_RE.search(rendered)
    assert m_embed is not None
    parsed = json.loads(m_embed.group(1))
    assert parsed["entries"][0]["original_file"] == "CamA/C0001.mp4"
    assert "authorized_lan_url" not in parsed
    assert "access_token" not in parsed
    assert parsed["lan_url"] == "http://192.168.1.50:9900/?foo=bar"

    # 2. /download/html on a legacy HTML containing BOTH legacy <\!-- escape AND trailing token= in DATA + active LAN token
    legacy_html = rendered.replace(r"<\u0021--", r"<\!--").replace(
        '"lan_url": "http://192.168.1.50:9900/?foo=bar"',
        '"lan_url": "http://192.168.1.50:9900/?token=SECRET_LEGACY_TOK&keep=1", "authorized_mdns_url": "http://h.local/?token=DROPME"',
    )
    legacy_path = tmp_path / "legacy.html"
    legacy_path.write_text(legacy_html, encoding="utf-8")

    reg = tmp_path / "dl_reg"
    try:
        st = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_dl_clean",
            "--html",
            str(legacy_path),
            "--port",
            "0",
            "--lan",
            "--registry-dir",
            str(reg),
        )
        assert st.returncode == 0, st.stderr
        info = json.loads(st.stdout)
        active_tok = info["authorized_local_url"].split("?token=", 1)[1]
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with opener.open(info["authorized_local_url"], timeout=5) as r0:
            assert r0.status == 200
        with opener.open(f"http://127.0.0.1:{info['port']}/download/html", timeout=5) as r_dl:
            dl_bytes = r_dl.read()
        dl_text = dl_bytes.decode("utf-8")
        assert "SECRET_LEGACY_TOK" not in dl_text
        assert "DROPME" not in dl_text
        assert active_tok not in dl_text
        assert '<meta name="roughcut-snapshot-sha"' not in dl_text
        m_dl = srv_mod.DATA_EMBED_RE.search(dl_text)
        assert m_dl is not None
        dl_data = json.loads(m_dl.group(1))
        assert dl_data["package_id"] == "pkg-clean-offline"
        assert "authorized_mdns_url" not in dl_data
        assert dl_data["lan_url"] == "http://192.168.1.50:9900/?keep=1"
        meta_dl = srv_mod.extract_metadata_from_bytes(dl_bytes)
        assert meta_dl["package_id"] == "pkg-clean-offline"
    finally:
        _run_py(SERVE_SCRIPT, "stop", "--session", "sess_dl_clean", "--registry-dir", str(reg))


def test_cross_paragraph_comments_undo_fresh_id_and_atomic_convert_drafts(tmp_path: Path) -> None:
    srv_mod = _load_module("serve_review_xpara", SERVE_SCRIPT)
    meta = {"package_id": "pkg-xp", "draft_id": "d_xp", "title": "跨段测试", "version": "V1", "mode": "review"}
    store = srv_mod.ReviewStateStore(tmp_path / "state.json", tmp_path / "bak", meta)

    def _apply(ops: dict[str, Any]):
        return store.apply_client_ops({"package_id": "pkg-xp", "client_ops": ops})

    # 1. Cross-paragraph comment with empty status merges, persists & detects conflict cleanly
    s1, cf1 = _apply(
        {
            "upsertComments": [
                {
                    "id": "c_xp1",
                    "entryId": "S01-001",
                    "endEntryId": "S01-002",
                    "entryIds": ["S01-001", "S01-002"],
                    "rangeLabel": "S01-001～S01-002",
                    "status": "",
                    "text": "跨两段压缩",
                    "quote": "跨段摘录",
                    "baseRev": 0,
                }
            ]
        }
    )
    assert cf1 == []
    assert s1["comments"][0]["status"] == ""
    assert s1["comments"][0]["endEntryId"] == "S01-002"
    assert s1["comments"][0]["entryIds"] == ["S01-001", "S01-002"]
    assert s1["comments"][0]["rangeLabel"] == "S01-001～S01-002"

    # Stale update on c_xp1 produces conflict
    _, cf_stale = _apply(
        {"upsertComments": [{"id": "c_xp1", "entryId": "S01-001", "status": "修改", "text": "旧基线", "baseRev": 0}]}
    )
    assert len(cf_stale) == 1 and cf_stale[0]["commentId"] == "c_xp1"

    # 2. Delete + Undo with fresh ID is NOT swallowed by tombstone
    s_del, cf_del = _apply({"deleteCommentIds": ["c_xp1"]})
    assert cf_del == []
    assert s_del["comments"] == []
    assert "c_xp1" in s_del["deletedIds"]
    # Re-sending deleted id is swallowed by tombstone
    s_tomb, _ = _apply(
        {"upsertComments": [{"id": "c_xp1", "entryId": "S01-001", "status": "", "text": "复活旧ID", "baseRev": 0}]}
    )
    assert s_tomb["comments"] == []
    # Undo using a fresh ID persists cleanly
    s_undo, cf_undo = _apply(
        {
            "upsertComments": [
                {
                    "id": "c_xp1_undo_fresh",
                    "entryId": "S01-001",
                    "endEntryId": "S01-002",
                    "entryIds": ["S01-001", "S01-002"],
                    "rangeLabel": "S01-001～S01-002",
                    "status": "",
                    "text": "跨两段压缩",
                    "baseRev": 0,
                }
            ]
        }
    )
    assert cf_undo == []
    assert len(s_undo["comments"]) == 1 and s_undo["comments"][0]["id"] == "c_xp1_undo_fresh"

    # 3. Atomic client_ops.convertDrafts:
    # Seed a legacy server draft
    s_d, _ = _apply(
        {"upsertDrafts": {"S01-002": {"text": "历史未存草稿", "status": "核实", "quote": "原句", "baseRev": 0}}}
    )
    draft_rev = s_d["drafts"]["S01-002"]["rev"]

    # (a) Conflict (stale baseRev) MUST NOT delete server draft
    s_bad_cv, cf_bad_cv = _apply(
        {
            "convertDrafts": [
                {
                    "entryId": "S01-002",
                    "baseRev": draft_rev - 1,
                    "commentId": "c_cv_bad",
                    "status": "核实",
                    "text": "历史未存草稿",
                    "quote": "原句",
                }
            ]
        }
    )
    assert len(cf_bad_cv) == 1
    assert "S01-002" in s_bad_cv["drafts"]
    assert all(c["id"] != "c_cv_bad" for c in s_bad_cv["comments"])

    # (b) Concurrent double convert from 2 clients -> only ONE succeeds, zero duplicates!
    def _do_convert(cid: str):
        return _apply(
            {
                "convertDrafts": [
                    {
                        "entryId": "S01-002",
                        "baseRev": draft_rev,
                        "commentId": cid,
                        "status": "核实",
                        "text": "历史未存草稿",
                        "quote": "原句",
                    }
                ]
            }
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_do_convert, "c_cv_1")
        f2 = pool.submit(_do_convert, "c_cv_2")
        r1 = f1.result()
        r2 = f2.result()
    final_s = store.read()
    assert "S01-002" not in final_s["drafts"]
    converted = [c for c in final_s["comments"] if c["id"] in ("c_cv_1", "c_cv_2")]
    assert len(converted) == 1

    # (c) Delete converted comment, re-import draft, convert again with fresh ID -> succeeds (not swallowed by tombstone)
    del_id = converted[0]["id"]
    _apply({"deleteCommentIds": [del_id]})
    s_re, _ = _apply(
        {"upsertDrafts": {"S01-002": {"text": "重导草稿", "status": "修改", "quote": "", "baseRev": final_s["state_revision"]}}}
    )
    re_rev = s_re["drafts"]["S01-002"]["rev"]
    s_re_cv, cf_re_cv = _apply(
        {
            "convertDrafts": [
                {
                    "entryId": "S01-002",
                    "baseRev": re_rev,
                    "commentId": "c_cv_fresh_after_del",
                    "status": "修改",
                    "text": "重导草稿",
                }
            ]
        }
    )
    assert cf_re_cv == []
    assert "S01-002" not in s_re_cv["drafts"]
    assert any(c["id"] == "c_cv_fresh_after_del" for c in s_re_cv["comments"])

    # 4. Node VM frontend tests: offline file:// legacy draft conversion, online importJson legacy drafts, and resolveSelectionAudioRange
    node_bin = shutil.which("node")
    if node_bin:
        node_probe = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');

function extractFn(src, name) {
  const re = new RegExp(`function ${name}\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n  \\}`);
  const m = src.match(re);
  if (!m) throw new Error('Missing function ' + name);
  return m[0];
}

// A. resolveSelectionAudioRange: forward, backward, Text nodes, multi-segment span, nested <mark>, cross-card null
{
  const fnCode = extractFn(appSrc, 'resolveSelectionAudioRange');
  const resolveSelectionAudioRange = vm.runInNewContext(`(function(){ ${fnCode}; return resolveSelectionAudioRange; })()`);

  const entriesById = {
    'S01-001': {
      id: 'S01-001',
      startSeconds: 10,
      endSeconds: 25,
      audioSegments: [
        { startSeconds: 10, endSeconds: 14 },
        { startSeconds: 14.5, endSeconds: 19 },
        { startSeconds: 20, endSeconds: 25 },
      ],
    },
    'S01-002': { id: 'S01-002', startSeconds: 30, endSeconds: 40 },
  };

  function makeCard(id) {
    const segs = [];
    const card = {
      nodeType: 1,
      dataset: { id },
      closest: sel => (sel.includes('.entry-card') ? card : null),
      querySelectorAll: sel => (sel.includes('data-seg-idx') ? segs : []),
      addSeg(idx) {
        const segEl = {
          nodeType: 1,
          dataset: { segIdx: String(idx) },
          closest: sel => {
            if (sel.includes('data-seg-idx')) return segEl;
            if (sel.includes('.turn-txt') || sel.includes('.p-text')) return segEl;
            return card.closest(sel);
          },
        };
        segs.push(segEl);
        return segEl;
      },
    };
    return card;
  }

  const card1 = makeCard('S01-001');
  const seg0 = card1.addSeg(0);
  const seg1 = card1.addSeg(1);
  const seg2 = card1.addSeg(2);
  const markInSeg2 = { nodeType: 1, parentElement: seg2, closest: sel => seg2.closest(sel) };
  const textInSeg0 = { nodeType: 3, parentElement: seg0 };
  const textInMark2 = { nodeType: 3, parentElement: markInSeg2 };

  const card2 = makeCard('S01-002');
  const segOther = card2.addSeg(0);
  const textOther = { nodeType: 3, parentElement: segOther };

  // Forward selection from Text in seg0 to Text inside <mark> in seg2
  const rFwd = resolveSelectionAudioRange({
    rangeCount: 1,
    toString: () => '选中的两句',
    getRangeAt: () => ({
      collapsed: false,
      startContainer: textInSeg0,
      endContainer: textInMark2,
      intersectsNode: node => node === seg0 || node === seg1 || node === seg2,
    }),
  }, entriesById);
  if (!rFwd || !rFwd.sameCard || rFwd.audioRange[0] !== 10 || rFwd.audioRange[1] !== 25) {
    throw new Error('Forward multi-seg selection failed: ' + JSON.stringify(rFwd));
  }

  // Backward selection (swapped endpoints) produces consistent [minStart, maxEnd]
  const rBack = resolveSelectionAudioRange({
    rangeCount: 1,
    toString: () => '反向拖选',
    getRangeAt: () => ({
      collapsed: false,
      startContainer: textInMark2,
      endContainer: textInSeg0,
      intersectsNode: node => node === seg0 || node === seg1 || node === seg2,
    }),
  }, entriesById);
  if (!rBack || !rBack.sameCard || rBack.audioRange[0] !== 10 || rBack.audioRange[1] !== 25) {
    throw new Error('Backward selection must produce consistent [minStart, maxEnd]: ' + JSON.stringify(rBack));
  }

  // Cross-card selection returns sameCard:false & audioRange:null (hides 听选区)
  const rCross = resolveSelectionAudioRange({
    rangeCount: 1,
    toString: () => '跨卡片选区',
    getRangeAt: () => ({
      collapsed: false,
      startContainer: textInSeg0,
      endContainer: textOther,
      intersectsNode: () => true,
    }),
  }, entriesById);
  if (!rCross || rCross.sameCard !== false || rCross.audioRange !== null) {
    throw new Error('Cross-card selection must hide audio audition range: ' + JSON.stringify(rCross));
  }
}

// B. Offline file:// legacy draft one-click conversion & Online importJson legacy drafts conversion
function runUiScenario(opts) {
  const storageMap = new Map();
  const storage = {
    get length() { return storageMap.size; },
    key: i => Array.from(storageMap.keys())[i] ?? null,
    getItem: k => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v)),
    removeItem: k => storageMap.delete(k),
  };
  if (opts.seedLocal) {
    if (opts.seedLocal.comments) storage.setItem('rc_script_review:pkg-leg:comments', JSON.stringify(opts.seedLocal.comments));
    if (opts.seedLocal.drafts) storage.setItem('rc_script_review:pkg-leg:drafts', JSON.stringify(opts.seedLocal.drafts));
  }
  const elements = new Map();
  function makeEl(id) {
    const listeners = new Map();
    const classes = new Set();
    const el = {
      id, value: '', textContent: '', innerHTML: '', title: '', disabled: false,
      dataset: {}, style: {}, files: [],
      classList: {
        add: (...c) => c.forEach(x => classes.add(x)),
        remove: (...c) => c.forEach(x => classes.delete(x)),
        toggle: (c, f) => { if (f === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
        contains: c => classes.has(c),
      },
      addEventListener: (ev, fn) => { if (!listeners.has(ev)) listeners.set(ev, []); listeners.get(ev).push(fn); },
      dispatch: (ev, eventObj = {}) => { for (const fn of (listeners.get(ev) || [])) fn(Object.assign({ preventDefault() {}, stopPropagation() {}, target: el }, eventObj)); },
      click() { this.dispatch('click'); },
      focus() {}, select() {}, blur() {}, scrollIntoView() {},
      closest: () => null, querySelector: () => null, querySelectorAll: () => [],
      getBoundingClientRect: () => ({ left: 0, top: 0, right: 100, bottom: 20, width: 100, height: 20 }),
      contains: () => false,
    };
    return el;
  }
  const getEl = id => { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); };
  let lastExport = null;
  const postedBatches = [];
  const doc = {
    body: makeEl('body'),
    getElementById: getEl,
    querySelector: sel => (sel === 'meta[name="roughcut-snapshot-sha"]' ? null : null),
    querySelectorAll: () => [],
    addEventListener: () => {},
    createElement: tag => {
      const el = makeEl(tag);
      if (tag === 'a') el.click = () => {};
      return el;
    },
    execCommand: () => true,
  };
  const win = {
    location: { protocol: opts.protocol, search: '', pathname: '/', hash: '' },
    top: null, self: null, innerWidth: 1280, innerHeight: 800,
    localStorage: storage,
    history: { replaceState: () => {} },
    addEventListener: () => {},
    getSelection: () => ({ rangeCount: 0, toString: () => '', removeAllRanges: () => {} }),
    confirm: () => true,
    URL: {
      createObjectURL: blob => { lastExport = blob._parts.join(''); return 'blob:x'; },
      revokeObjectURL: () => {},
    },
    Blob: function(parts) { this._parts = parts; },
    Audio: function() { this.addEventListener = () => {}; this.pause = () => {}; },
    fetch: (url, init) => {
      if (url.startsWith('/api/health')) {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, audio_enabled: false }) });
      }
      if (url.startsWith('/api/state') && (!init || !init.method || init.method === 'GET')) {
        return Promise.resolve({
          ok: true, status: 200,
          json: () => Promise.resolve({ state_revision: 1, comments: [], drafts: {}, deletedIds: [] }),
        });
      }
      if (url.startsWith('/api/state') && init && init.method === 'POST') {
        const body = JSON.parse(init.body);
        postedBatches.push(body);
        const added = (body.client_ops && body.client_ops.upsertComments) || [];
        return Promise.resolve({
          ok: true, status: 200,
          json: () => Promise.resolve({
            ok: true,
            state: {
              state_revision: 2,
              comments: added.map(c => Object.assign({ rev: 2 }, c)),
              drafts: {},
              deletedIds: [],
            },
            conflicts: [],
          }),
        });
      }
      return Promise.reject(new Error('offline'));
    },
    setTimeout: (fn) => { if (opts.immediateTimers) fn(); return 1; },
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    requestAnimationFrame: fn => fn(),
  };
  win.top = win; win.self = win;
  const ctx = vm.createContext({
    window: win, location: win.location, document: doc, navigator: { clipboard: { writeText: () => Promise.resolve() } },
    localStorage: storage, Blob: win.Blob, URL: win.URL, Audio: win.Audio, fetch: win.fetch,
    setTimeout: win.setTimeout, clearTimeout: win.clearTimeout, setInterval: win.setInterval, clearInterval: win.clearInterval,
    requestAnimationFrame: win.requestAnimationFrame, confirm: win.confirm, console,
    DATA: {
      title: '遗留草稿测试', version: 'V1', mode: 'review', package_id: 'pkg-leg', draft_id: 'd_leg',
      sections: [{ id: 'S01', title: '一' }],
      entries: [{ id: 'S01-001', chapter: 'S01', type: '同期声', speaker: '甲', text: '测试句' }],
    },
  });
  vm.runInContext(appSrc, ctx);
  return { elements, storage, postedBatches, getLastExport: () => lastExport };
}

(async () => {
  // Offline file:// legacy localStorage draft conversion
  const off = runUiScenario({
    protocol: 'file:',
    seedLocal: { comments: [], drafts: { 'S01-001': { text: '离线旧草稿内容', status: '修改', quote: '测试句' } } },
  });
  if (!off.elements.get('legacyDraftBanner').classList.contains('show')) {
    throw new Error('Offline legacy draft banner must show on file://');
  }
  off.elements.get('legacyDraftBanner').dispatch('click', {
    target: {
      closest: sel => (sel === '[data-convert-draft]' ? { dataset: { convertDraft: 'S01-001', draftSource: 'offline' } } : null),
    },
  });
  if (off.elements.get('legacyDraftBanner').classList.contains('show')) {
    throw new Error('Offline legacy draft banner must hide after conversion');
  }
  off.elements.get('exportJson').click();
  const offComments = JSON.parse(off.getLastExport()).comments;
  if (offComments.length !== 1 || offComments[0].text !== '离线旧草稿内容') {
    throw new Error('Offline legacy draft must convert to formal comment: ' + JSON.stringify(offComments));
  }

  // Online importJson with legacy drafts -> banner appears -> convert pushes to /api/state
  const on = runUiScenario({ protocol: 'http:', immediateTimers: true });
  await new Promise(r => setImmediate(r));
  const importPayload = JSON.stringify({
    package_id: 'pkg-leg',
    comments: [],
    drafts: { 'S01-001': { text: '导入的旧草稿', status: '核实', quote: '测试句' } },
  });
  const fileInput = on.elements.get('fileImport');
  fileInput.files = [{ text: () => Promise.resolve(importPayload) }];
  fileInput.dispatch('change');
  await new Promise(r => setImmediate(r));
  if (!on.elements.get('legacyDraftBanner').classList.contains('show')) {
    throw new Error('Online importJson with legacy drafts must show legacyDraftBanner');
  }
  on.elements.get('legacyDraftBanner').dispatch('click', {
    target: {
      closest: sel => (sel === '[data-convert-draft]' ? { dataset: { convertDraft: 'S01-001', draftSource: 'imported' } } : null),
    },
  });
  await new Promise(r => setImmediate(r));
  if (on.elements.get('legacyDraftBanner').classList.contains('show')) {
    throw new Error('Online imported legacy draft banner must clear after conversion');
  }
  const pushed = on.postedBatches.some(b =>
    b.client_ops && Array.isArray(b.client_ops.upsertComments) && b.client_ops.upsertComments.some(c => c.text === '导入的旧草稿')
  );
  if (!pushed) {
    throw new Error('Online imported legacy draft conversion must POST upsertComments to /api/state');
  }
  console.log('FRONTEND_XPARA_OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            [node_bin, "-e", node_probe, str(APP_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "FRONTEND_XPARA_OK" in proc.stdout


def test_serve_review_audio_contract_snapshot_meta_range_isolation_and_hotswap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure-Python /api/audio, snapshot-sha immutability, RFC 9110 Range, isolation & hot-swap tests (no external FFmpeg)."""
    srv_mod = _load_module("serve_review_audio_pure", SERVE_SCRIPT)

    # 1. project.json resolves BOTH linked (absolute_path) AND copied (project_relative_path)
    proj_dir = tmp_path / "roughcut_proj"
    media_dir = tmp_path / "source_media"
    proj_dir.mkdir()
    media_dir.mkdir()
    linked_file = media_dir / "camA.mp4"
    linked_file.write_bytes(b"LINKED_MEDIA_BYTES")
    copied_dir = proj_dir / "sources"
    copied_dir.mkdir()
    copied_file = copied_dir / "camB.mp4"
    copied_file.write_bytes(b"COPIED_MEDIA_BYTES")
    (proj_dir / "project.json").write_text(
        json.dumps(
            {
                "project_id": "p_audio",
                "sources": [
                    {"source_id": "src_linked", "import_mode": "linked", "locator": {"absolute_path": str(linked_file)}},
                    {
                        "source_id": "src_copied",
                        "import_mode": "copied",
                        "locator": {"project_relative_path": "sources/camB.mp4"},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    media_sources, media_parents = srv_mod._load_media_sources(project_dir=proj_dir, media_map_path=None)
    assert media_sources["by_source_id"]["src_linked"]["media_path"] == linked_file.resolve()
    assert media_sources["by_source_id"]["src_copied"]["media_path"] == copied_file.resolve()
    assert media_dir.resolve() in media_parents
    assert copied_dir.resolve() in media_parents

    # 2. Write-path isolation rejects state / backup / registry / ready-json inside project OR mapped media parent dirs
    for bad_path in (proj_dir / "state.json", media_dir / "cache", proj_dir / "sub" / "ready.json"):
        with pytest.raises(ValueError, match="Refusing to place"):
            srv_mod._assert_write_path_isolated(bad_path, "state", project_dir=proj_dir, media_dirs=media_parents)

    # 3. RFC 9110 single-range parser covers all 3 forms + 416 out-of-bounds + multi-range fallback
    assert srv_mod._parse_single_byte_range("bytes=0-15", 100) == ("ok", (0, 15))
    assert srv_mod._parse_single_byte_range("bytes=10-", 100) == ("ok", (10, 99))
    assert srv_mod._parse_single_byte_range("bytes=-8", 100) == ("ok", (92, 99))
    assert srv_mod._parse_single_byte_range("bytes=0-500", 100) == ("ok", (0, 99))
    assert srv_mod._parse_single_byte_range("bytes=100-120", 100) == ("unsatisfiable", None)
    assert srv_mod._parse_single_byte_range("bytes=-0", 100) == ("unsatisfiable", None)
    assert srv_mod._parse_single_byte_range("bytes=0-1, 2-3", 100) == ("none", None)

    # 4. Live HTTP tests with fake cached clip bytes (zero FFmpeg dependency) + LAN 403 + 404 + 409 + 503 + 206/416
    data = _sample_review_data(package_id="pkg-aud-v1", draft_id="d_aud_v1", version_label="V1")
    data["entries"][0]["source_id"] = "src_linked"
    data["entries"][0]["startSeconds"] = 1.0
    data["entries"][0]["endSeconds"] = 5.0
    html_in = tmp_path / "aud_v1.json"
    html_v1 = tmp_path / "aud_v1.html"
    html_in.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert _run_py(RENDER_SCRIPT, "--input", str(html_in), "--output", str(html_v1), "--require-roughcut-binding").returncode == 0
    v1_raw = html_v1.read_bytes()
    v1_sha12 = hashlib.sha256(v1_raw).hexdigest()[:12]

    # Foreground serve immutability: overwrite source HTML after starting server -> GET / & /download/html stay frozen!
    ready_file = tmp_path / "fg_ready.json"
    fg_state = tmp_path / "fg_state.json"
    fg_bak = tmp_path / "fg_bak"
    fg_proc = subprocess.Popen(
        [
            sys.executable,
            str(SERVE_SCRIPT),
            "serve",
            "--html",
            str(html_v1),
            "--port",
            "0",
            "--state",
            str(fg_state),
            "--backup-dir",
            str(fg_bak),
            "--ready-json",
            str(ready_file),
            "--project",
            str(proj_dir),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready_data = None
        for _ in range(100):
            if ready_file.is_file() and ready_file.stat().st_size > 0:
                ready_data = json.loads(ready_file.read_text(encoding="utf-8"))
                break
            import time as _t
            _t.sleep(0.05)
        assert ready_data is not None and ready_data["snapshot_sha12"] == v1_sha12
        # Overwrite source HTML on disk while foreground server is running
        html_v1.write_text("<html>OVERWRITTEN_ON_DISK</html>", encoding="utf-8")
        fg_origin = f"http://127.0.0.1:{ready_data['port']}"
        with urllib.request.urlopen(f"{fg_origin}/", timeout=5) as r_fg:
            assert r_fg.headers.get("X-Roughcut-Snapshot-Sha") == v1_sha12
            body_fg = r_fg.read().decode("utf-8")
            assert f'<meta name="roughcut-snapshot-sha" content="{v1_sha12}">' in body_fg
            assert "OVERWRITTEN_ON_DISK" not in body_fg
        with urllib.request.urlopen(f"{fg_origin}/download/html", timeout=5) as r_fg_dl:
            assert "OVERWRITTEN_ON_DISK" not in r_fg_dl.read().decode("utf-8")
    finally:
        fg_proc.terminate()
        fg_proc.wait(timeout=5)
        html_v1.write_bytes(v1_raw)

    # In-process ThreadingHTTPServer testing /api/audio status codes: 403 LAN unauth, 409 stale pkg/sha, 404 non-allowlist, 503 no ffmpeg, 206/416 Range
    fake_clip = tmp_path / "audio_cache_unit" / "clip.m4a"
    fake_clip.parent.mkdir(parents=True)
    fake_clip_bytes = bytes(range(64))
    fake_clip.write_bytes(fake_clip_bytes)

    class _FakeAudioMgr:
        def __init__(self, enabled: bool, allowlist: dict[str, Any]) -> None:
            self.enabled = enabled
            self.allowlist = allowlist

        def get_clip(self, entry_id: str):
            if entry_id not in self.allowlist:
                return None, None, None, (404, "Audio entry not available")
            if not self.enabled:
                return None, None, None, (503, "ffmpeg_unavailable")
            return fake_clip, "audio/mp4", self.allowlist[entry_id], None

    meta_v1 = srv_mod.extract_metadata_from_bytes(v1_raw)
    m_v1 = srv_mod.DATA_EMBED_RE.search(v1_raw.decode("utf-8"))
    assert m_v1 is not None
    allowlist_v1 = srv_mod._build_audio_allowlist(srv_mod._parse_embedded_data_json(m_v1.group(1)), media_sources)
    assert "S01-001" in allowlist_v1

    for lan_flag, ffmpeg_ok in ((True, True), (False, False)):
        store_u = srv_mod.ReviewStateStore(tmp_path / f"st_{lan_flag}.json", tmp_path / f"bk_{lan_flag}", meta_v1)
        handler_cls = srv_mod.make_handler(
            html_v1,
            store_u,
            "lan" if lan_flag else "local",
            {"port": 0, "lan_ip": "127.0.0.1", "mdns_host": None},
            server_id="srv_aud_unit",
            cookie_name="rc_aud_cookie",
            access_token="TOK_AUD_SECRET" if lan_flag else None,
            download_name="台本.html",
            raw_snapshot_bytes=v1_raw,
            served_html_bytes=srv_mod._inject_snapshot_meta(v1_raw, v1_sha12),
            snapshot_sha12=v1_sha12,
            audio_manager=_FakeAudioMgr(ffmpeg_ok, allowlist_v1),
        )
        httpd = srv_mod.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        import threading as _th
        th = _th.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            raw_opener = urllib.request.build_opener()
            if lan_flag:
                # Unauthenticated LAN /api/audio -> 403
                with pytest.raises(urllib.error.HTTPError) as exc_403:
                    raw_opener.open(f"{base}/api/audio?entry=S01-001&package_id=pkg-aud-v1&v={v1_sha12}", timeout=5)
                assert exc_403.value.code == 403

                # Authenticate via ?token=
                jar = http.cookiejar.CookieJar()
                auth_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
                with auth_opener.open(f"{base}/?token=TOK_AUD_SECRET", timeout=5) as r_auth:
                    assert r_auth.status == 200

                # Stale package_id -> 409
                with pytest.raises(urllib.error.HTTPError) as exc_409_pkg:
                    auth_opener.open(f"{base}/api/audio?entry=S01-001&package_id=old-pkg&v={v1_sha12}", timeout=5)
                assert exc_409_pkg.value.code == 409
                # Stale snapshot_sha12 -> 409
                with pytest.raises(urllib.error.HTTPError) as exc_409_sha:
                    auth_opener.open(f"{base}/api/audio?entry=S01-001&package_id=pkg-aud-v1&v=deadbeef0000", timeout=5)
                assert exc_409_sha.value.code == 409
                # Non-allowlisted entry -> 404
                with pytest.raises(urllib.error.HTTPError) as exc_404:
                    auth_opener.open(f"{base}/api/audio?entry=NOT_EXIST&package_id=pkg-aud-v1&v={v1_sha12}", timeout=5)
                assert exc_404.value.code == 404

                # RFC 9110 Range: bytes=0-15, bytes=10-, bytes=-8 -> 206; out-of-bounds -> 416
                for rng, expected in (
                    ("bytes=0-15", fake_clip_bytes[0:16]),
                    ("bytes=10-", fake_clip_bytes[10:]),
                    ("bytes=-8", fake_clip_bytes[-8:]),
                ):
                    req = urllib.request.Request(
                        f"{base}/api/audio?entry=S01-001&package_id=pkg-aud-v1&v={v1_sha12}",
                        headers={"Range": rng},
                    )
                    with auth_opener.open(req, timeout=5) as r_rng:
                        assert r_rng.status == 206
                        assert r_rng.headers.get("Accept-Ranges") == "bytes"
                        assert r_rng.read() == expected

                req_416 = urllib.request.Request(
                    f"{base}/api/audio?entry=S01-001&package_id=pkg-aud-v1&v={v1_sha12}",
                    headers={"Range": "bytes=999-1010"},
                )
                with pytest.raises(urllib.error.HTTPError) as exc_416:
                    auth_opener.open(req_416, timeout=5)
                assert exc_416.value.code == 416
                assert exc_416.value.headers.get("Content-Range") == f"bytes */{len(fake_clip_bytes)}"
            else:
                # Missing FFmpeg -> 503
                with pytest.raises(urllib.error.HTTPError) as exc_503:
                    raw_opener.open(f"{base}/api/audio?entry=S01-001&package_id=pkg-aud-v1&v={v1_sha12}", timeout=5)
                assert exc_503.value.code == 503
        finally:
            httpd.shutdown()
            httpd.server_close()

    # 5. Hot-swap V1 -> V2 inherits --project, returns 409 on old V1 pkg/sha, rollback restores project, and stop cleans audio_cache
    reg = tmp_path / "hotswap_aud_reg"
    html_v2 = _render_test_html(tmp_path, "aud_v2", package_id="pkg-aud-v2", draft_id="d_aud_v2", version_label="V2")
    try:
        st1 = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_hs_aud",
            "--html",
            str(html_v1),
            "--project",
            str(proj_dir),
            "--port",
            "0",
            "--registry-dir",
            str(reg),
        )
        assert st1.returncode == 0, st1.stderr
        i1 = json.loads(st1.stdout)
        origin = f"http://127.0.0.1:{i1['port']}"
        # Create an owned clip marker file inside session audio_cache to verify stop cleans it up
        cache_dir = reg / "audio_cache" / srv_mod._stable_id_slug("sess_hs_aud", "default")
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "rcclip_s01_001_000000000001.m4a").write_bytes(b"cache")

        # Hot-swap to V2 WITHOUT repeating --project -> must inherit project_dir
        st2 = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_hs_aud",
            "--html",
            str(html_v2),
            "--registry-dir",
            str(reg),
        )
        assert st2.returncode == 0, st2.stderr
        i2 = json.loads(st2.stdout)
        assert i2["port"] == i1["port"]
        sess_spec_2 = json.loads(srv_mod._session_file(reg, "sess_hs_aud").read_text(encoding="utf-8"))
        assert sess_spec_2["project_dir"] == str(proj_dir.resolve())
        with urllib.request.urlopen(f"{origin}/api/health", timeout=5) as r_h:
            h2 = json.loads(r_h.read().decode("utf-8"))
            assert h2["package_id"] == "pkg-aud-v2"
            assert h2["snapshot_sha12"] == i2["snapshot_sha12"]
        # Requesting /api/audio with old V1 package_id/sha -> 409!
        with pytest.raises(urllib.error.HTTPError) as exc_old:
            urllib.request.urlopen(f"{origin}/api/audio?entry=S01-001&package_id=pkg-aud-v1&v={v1_sha12}", timeout=5)
        assert exc_old.value.code == 409

        # Simulated V3 crash -> rollback restores V2 AND its project_dir
        html_v3 = _render_test_html(tmp_path, "aud_v3", package_id="pkg-aud-v3", draft_id="d_aud_v3", version_label="V3")
        real_spawn = srv_mod._spawn_detached_daemon

        def _crash_v3(reg_dir: Path, sess: str, spec: dict[str, Any]):
            if spec["meta"]["package_id"] == "pkg-aud-v3":
                return None, "boom v3"
            return real_spawn(reg_dir, sess, spec)

        monkeypatch.setattr(srv_mod, "_spawn_detached_daemon", _crash_v3)
        rc3 = srv_mod.main(["start", "--session", "sess_hs_aud", "--html", str(html_v3), "--registry-dir", str(reg)])
        assert rc3 == 1
        monkeypatch.undo()
        st_after = json.loads(
            _run_py(SERVE_SCRIPT, "status", "--session", "sess_hs_aud", "--registry-dir", str(reg)).stdout
        )
        assert st_after["running"] is True
        assert st_after["package_id"] == "pkg-aud-v2"
        sess_spec_rb = json.loads(srv_mod._session_file(reg, "sess_hs_aud").read_text(encoding="utf-8"))
        assert sess_spec_rb["project_dir"] == str(proj_dir.resolve())

        # Stop cleans session audio_cache (invoke in-process so rollback child spawned in-process is cleanly reaped)
        assert srv_mod.main(["stop", "--session", "sess_hs_aud", "--registry-dir", str(reg)]) == 0
        assert not cache_dir.exists()
    finally:
        srv_mod.main(["stop", "--session", "sess_hs_aud", "--registry-dir", str(reg)])


def test_serve_review_real_ffmpeg_audio_audition_e2e(tmp_path: Path) -> None:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        pytest.skip("ffmpeg not installed in this environment")

    media_dir = tmp_path / "media"
    proj_dir = tmp_path / "proj"
    media_dir.mkdir()
    proj_dir.mkdir()
    wav_path = media_dir / "tone.wav"
    gen = subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-ar",
            "16000",
            "-ac",
            "1",
            str(wav_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert gen.returncode == 0, gen.stderr

    missing_path = media_dir / "deleted_clip.wav"
    (proj_dir / "project.json").write_text(
        json.dumps(
            {
                "project_id": "p_e2e_aud",
                "sources": [
                    {"source_id": "src_tone", "import_mode": "linked", "locator": {"absolute_path": str(wav_path)}},
                    {"source_id": "src_missing", "import_mode": "linked", "locator": {"absolute_path": str(missing_path)}},
                ],
            }
        ),
        encoding="utf-8",
    )

    data = _sample_review_data(package_id="pkg-ff-e2e", draft_id="d_ff_e2e", version_label="V1")
    data["entries"][0]["source_id"] = "src_tone"
    data["entries"][0]["startSeconds"] = 0.2
    data["entries"][0]["endSeconds"] = 1.4
    data["entries"].append(
        {
            "id": "S01-002",
            "chapter": data["entries"][0]["chapter"],
            "type": "同期声",
            "draftBlockId": "blk_missing",
            "speaker": "受访者",
            "source_id": "src_missing",
            "source": "deleted_clip",
            "stamp": "00:00-00:01",
            "startSeconds": 0.0,
            "endSeconds": 1.0,
            "text": "缺失原片测试",
        }
    )
    in_j = tmp_path / "ff.json"
    out_h = tmp_path / "ff.html"
    in_j.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert _run_py(RENDER_SCRIPT, "--input", str(in_j), "--output", str(out_h), "--require-roughcut-binding").returncode == 0

    reg = tmp_path / "ff_reg"
    try:
        # 1. With --project: /api/health reports audio_enabled=True, /api/audio transcodes .m4a + serves 206 Range
        st = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_ff_e2e",
            "--html",
            str(out_h),
            "--project",
            str(proj_dir),
            "--port",
            "0",
            "--registry-dir",
            str(reg),
        )
        assert st.returncode == 0, st.stderr
        info = json.loads(st.stdout)
        origin = f"http://127.0.0.1:{info['port']}"
        sha12 = info["snapshot_sha12"]
        with urllib.request.urlopen(f"{origin}/api/health", timeout=5) as r_h:
            health = json.loads(r_h.read().decode("utf-8"))
            assert health["audio_enabled"] is True

        req = urllib.request.Request(
            f"{origin}/api/audio?entry=S01-001&package_id=pkg-ff-e2e&v={sha12}",
            headers={"Range": "bytes=0-31"},
        )
        with urllib.request.urlopen(req, timeout=15) as r_aud:
            assert r_aud.status == 206
            assert r_aud.headers.get("X-Audio-Mode") == "padded"
            chunk = r_aud.read()
            assert len(chunk) == 32

        # Exact-cut mode (&mode=exact) returns strict [core_start, core_end] with zero trailing pad!
        req_exact = urllib.request.Request(
            f"{origin}/api/audio?entry=S01-001&package_id=pkg-ff-e2e&v={sha12}&mode=exact",
            headers={"Range": "bytes=0-31"},
        )
        with urllib.request.urlopen(req_exact, timeout=15) as r_ex:
            assert r_ex.status == 206
            assert r_ex.headers.get("X-Audio-Mode") == "exact"
            assert r_ex.headers.get("X-Clip-Start") == r_ex.headers.get("X-Core-Start")
            assert r_ex.headers.get("X-Clip-End") == r_ex.headers.get("X-Core-End")
            assert len(r_ex.read()) == 32
        srv_ff = _load_module("serve_review_ff_e2e_check", SERVE_SCRIPT)
        cache_dir = reg / "audio_cache" / srv_ff._stable_id_slug("sess_ff_e2e", "default")
        cache_files = [f for f in cache_dir.rglob("*") if f.is_file()]
        assert any(f.suffix in (".m4a", ".wav") and f.stat().st_size > 100 for f in cache_files)
        assert not any(f.name.endswith(".tmp") for f in cache_files)

        # Missing source file -> 404
        with pytest.raises(urllib.error.HTTPError) as exc_miss:
            urllib.request.urlopen(
                f"{origin}/api/audio?entry=S01-002&package_id=pkg-ff-e2e&v={sha12}",
                timeout=10,
            )
        assert exc_miss.value.code == 404

        # 2. Without --project / --media-map: /api/health reports audio_enabled=False
        st_nomap = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            "sess_ff_nomap",
            "--html",
            str(out_h),
            "--port",
            "0",
            "--registry-dir",
            str(reg),
        )
        assert st_nomap.returncode == 0, st_nomap.stderr
        nomap_info = json.loads(st_nomap.stdout)
        with urllib.request.urlopen(f"http://127.0.0.1:{nomap_info['port']}/api/health", timeout=5) as r_nh:
            assert json.loads(r_nh.read().decode("utf-8"))["audio_enabled"] is False
    finally:
        _run_py(SERVE_SCRIPT, "stop", "--session", "sess_ff_e2e", "--registry-dir", str(reg))
        _run_py(SERVE_SCRIPT, "stop", "--session", "sess_ff_nomap", "--registry-dir", str(reg))


def test_audio_cache_symlink_fail_closed_and_scoped_lru_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding #1 [P0]: Symlinked audio_cache fails closed and LRU eviction only removes generated rcclip_* files."""
    srv_mod = _load_module("serve_review_symlink_evict", SERVE_SCRIPT)

    media_dir = tmp_path / "source_media"
    media_dir.mkdir()
    orig_media = media_dir / "C0001.mp4"
    orig_media.write_bytes(b"ORIGINAL_CAMERA_FOOTAGE_DO_NOT_DELETE")

    # 1. Symlinked audio_cache root -> _assert_audio_cache_safe raises ValueError
    reg_sym = tmp_path / "reg_sym"
    reg_sym.mkdir()
    (reg_sym / "audio_cache").symlink_to(media_dir)
    with pytest.raises(ValueError, match="symlink"):
        srv_mod._assert_audio_cache_safe(
            reg_sym / "audio_cache",
            reg_sym / "audio_cache" / "sess1",
            reg_sym / "audio_cache" / "sess1" / "pkg1",
            project_dir=None,
            media_dirs=[media_dir],
        )

    # CLI `serve_review.py start` must also fail closed when audio_cache is symlinked
    html_p = _render_test_html(tmp_path, "sym_test", package_id="pkg-sym-1", draft_id="d_sym", version_label="V1")
    res_sym = _run_py(
        SERVE_SCRIPT,
        "start",
        "--session",
        "sess_sym",
        "--html",
        str(html_p),
        "--port",
        "0",
        "--registry-dir",
        str(reg_sym),
    )
    assert res_sym.returncode == 1
    assert "symlink" in res_sym.stderr.lower() or "refused" in res_sym.stderr.lower()
    assert orig_media.is_file()

    # 2. Symlinked session subdir -> AudioClipManager.get_clip fails closed and leaves media untouched
    reg_sym2 = tmp_path / "reg_sym2"
    (reg_sym2 / "audio_cache").mkdir(parents=True)
    sess_sym = reg_sym2 / "audio_cache" / "sess_evil"
    sess_sym.symlink_to(media_dir)
    mgr_sym = srv_mod.AudioClipManager(
        allowlist={"S01-001": {"source_path": str(orig_media), "clip_start": 0.0, "clip_end": 2.0, "clip_duration": 2.0}},
        ffmpeg_path="/usr/bin/true",
        cache_dir=sess_sym / "pkg1",
        session_cache_dir=sess_sym,
        snapshot_sha12="abc123456789",
        package_id="pkg-sym-1",
    )
    clip_p, _, _, err = mgr_sym.get_clip("S01-001")
    assert clip_p is None and err is not None and err[0] == 500
    assert orig_media.is_file()

    # 3. Scoped LRU eviction: evicts oldest rcclip_* cache files only, NEVER touches arbitrary files or symlinks
    cache_root = tmp_path / "clean_reg" / "audio_cache" / "sess_ok"
    pkg_dir = cache_root / "pkg_ok"
    pkg_dir.mkdir(parents=True)

    old_clip = pkg_dir / "rcclip_s01_001_000000000001.m4a"
    new_clip = pkg_dir / "rcclip_s01_002_000000000002.m4a"
    foreign_file = pkg_dir / "important_footage.mp4"
    foreign_m4a = pkg_dir / "user_recording.m4a"
    symlink_clip = pkg_dir / "rcclip_s01_003_000000000003.m4a"

    old_clip.write_bytes(b"A" * 100)
    new_clip.write_bytes(b"B" * 100)
    foreign_file.write_bytes(b"C" * 500)
    foreign_m4a.write_bytes(b"D" * 500)
    symlink_clip.symlink_to(orig_media)
    os.utime(old_clip, (1000, 1000))
    os.utime(new_clip, (2000, 2000))

    monkeypatch.setattr(srv_mod, "AUDIO_SESSION_CACHE_LIMIT_BYTES", 120)
    mgr_ok = srv_mod.AudioClipManager(
        allowlist={},
        ffmpeg_path=None,
        cache_dir=pkg_dir,
        session_cache_dir=cache_root,
        snapshot_sha12="abc123456789",
        package_id="pkg-ok-1",
    )
    mgr_ok._evict_lru_cache(new_clip)

    assert not old_clip.exists(), "Oldest rcclip_* cache file should be evicted"
    assert new_clip.is_file(), "Newest rcclip_* cache file within quota should remain"
    assert foreign_file.is_file(), "Non-cache .mp4 file must NEVER be unlinked by eviction"
    assert foreign_m4a.is_file(), "Non-rcclip .m4a file must NEVER be unlinked by eviction"
    assert symlink_clip.is_symlink(), "Symlink inside cache dir must NEVER be unlinked or followed"
    assert orig_media.is_file() and orig_media.read_bytes() == b"ORIGINAL_CAMERA_FOOTAGE_DO_NOT_DELETE"

    # 4. Round 2 P0: Bidirectional path isolation rejects cache dir that is an ANCESTOR of mapped media dir
    nested_media = cache_root / "nested_user_media"
    nested_media.mkdir()
    nested_footage = nested_media / "CAM_A_ORIG.mp4"
    nested_footage.write_bytes(b"NESTED_ORIGINAL_FOOTAGE_MUST_SURVIVE")
    with pytest.raises(ValueError, match="Refusing to place"):
        srv_mod._assert_audio_cache_safe(
            cache_root.parent,
            cache_root,
            pkg_dir,
            project_dir=None,
            media_dirs=[nested_media],
        )

    # 5. Round 2 P0: _cleanup_owned_audio_cache (used by `stop`) deletes ONLY rcclip_* & .rcclip_*.tmp, NEVER non-owned media or non-empty dirs
    owned_tmp = pkg_dir / ".rcclip_s01_002_000000000002_abcdef12.tmp"
    owned_tmp.write_bytes(b"TMP")
    empty_pkg_dir = cache_root / "pkg_empty"
    empty_pkg_dir.mkdir()
    empty_pkg_clip = empty_pkg_dir / "rcclip_s01_009_000000000009.m4a"
    empty_pkg_clip.write_bytes(b"CLIP")

    srv_mod._cleanup_owned_audio_cache(cache_root.parent, cache_root)
    assert not new_clip.exists() and not owned_tmp.exists() and not empty_pkg_clip.exists()
    assert not empty_pkg_dir.exists(), "Empty package cache dir should be removed via rmdir"
    assert foreign_file.is_file(), "Non-owned footage inside cache dir must survive stop cleanup"
    assert foreign_m4a.is_file(), "Non-owned .m4a inside cache dir must survive stop cleanup"
    assert nested_footage.is_file() and nested_footage.read_bytes() == b"NESTED_ORIGINAL_FOOTAGE_MUST_SURVIVE"
    assert orig_media.is_file() and orig_media.read_bytes() == b"ORIGINAL_CAMERA_FOOTAGE_DO_NOT_DELETE"


def test_recursive_token_scrubbing_and_download_html_original_file_sanitization(tmp_path: Path) -> None:
    """Finding #2 [P0] + [P1 #6]: Recursive list/string token scrubbing and /download/html original_file sanitization."""
    srv_mod = _load_module("serve_review_sanitize_check", SERVE_SCRIPT)

    data = _sample_review_data(package_id="pkg-scrub-1", draft_id="d_scrub", version_label="V1")
    data["intro_summary"] = [
        "请勿分享 http://192.168.1.5:8765/?token=SECRET_INTRO_TOK&keep=1 授权地址",
        "备用 https://studio.local:8765/review?a=1&token=SECRET_SECOND_TOK",
        "HTML实体 http://192.168.1.5:8765/?view=1&amp;token=SECRET_ENTITY_TOK&amp;keep2=2",
        "数值实体 http://192.168.1.5:8765/?view=1&#38;token=SECRET_NUM_ENT_TOK",
    ]
    data["footer_notes"] = ["日志地址 http://10.0.0.2:8765/api/state?token=SECRET_FOOTER_TOK"]
    data["access_token"] = "TOP_LEVEL_SECRET"
    data["nested_extra"] = [{"urls": ["http://127.0.0.1:8765/?token=SECRET_DEEP_TOK"]}]
    data["source_index"] = {
        "http://192.168.1.5:8765/?token=SECRET_JSON_KEY_TOK&k=1": "CamA",
        "http://192.168.1.5:8765/?&#x09;token=SECRET_JSON_KEY_TAB_TOK": "CamB",
    }

    in_json = tmp_path / "scrub.json"
    out_html = tmp_path / "scrub.html"
    in_json.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    r_ren = _run_py(RENDER_SCRIPT, "--input", str(in_json), "--output", str(out_html), "--require-roughcut-binding")
    assert r_ren.returncode == 0, r_ren.stderr
    rendered = out_html.read_text(encoding="utf-8")

    for secret in (
        "SECRET_INTRO_TOK",
        "SECRET_SECOND_TOK",
        "SECRET_ENTITY_TOK",
        "SECRET_NUM_ENT_TOK",
        "SECRET_FOOTER_TOK",
        "SECRET_DEEP_TOK",
        "SECRET_JSON_KEY_TOK",
        "SECRET_JSON_KEY_TAB_TOK",
        "TOP_LEVEL_SECRET",
    ):
        assert secret not in rendered, f"Rendered HTML leaked token {secret}"
    assert "keep=1" in rendered
    assert "a=1" in rendered
    assert "keep2=2" in rendered

    # Legacy/historical HTML snapshot with BOTH list-embedded token, JSON key URL token, HTML-entity/WHATWG-tab <a href>, AND raw Unix/Windows/UNC original_file paths
    unix_abs = "/home/example/shoot/CamA/C0001.MP4"
    win_abs = "D:\\Shoot\\CamB\\B0002.MP4"
    unc_abs = "//fileserver/share/CamC/C0003.MP4"
    legacy_data = {
        "title": "历史快照",
        "version": "V1",
        "mode": "review",
        "package_id": "pkg-legacy-snap",
        "source_index": {"http://192.168.1.5:8765/?token=LEGACY_KEY_SECRET": "src_1"},
        "intro_summary": [
            "历史链接 http://192.168.1.5:8765/?token=LEGACY_LIST_SECRET",
            "实体链接 http://192.168.1.5:8765/?view=1&amp;token=LEGACY_ENTITY_LIST_SECRET",
        ],
        "lan_url": "http://192.168.1.5:8765/?token=LEGACY_LAN_SECRET",
        "sections": [{"id": "S01", "title": "第一章"}],
        "entries": [
            {"id": "S01-001", "chapter": "S01", "type": "同期声", "text": "一", "original_file": unix_abs},
            {"id": "S01-002", "chapter": "S01", "type": "同期声", "text": "二", "original_file": win_abs},
            {"id": "S01-003", "chapter": "S01", "type": "同期声", "text": "三", "original_file": unc_abs},
        ],
    }
    legacy_html = (
        "<!DOCTYPE html><html><head><title>t</title></head><body>\n"
        '<a href="http://192.168.1.5:8765/?view=1&amp;token=LEGACY_HREF_AMP_SECRET&amp;ok=1">打开</a>\n'
        '<a href="/review?view=2&amp;&#116;oken=LEGACY_HREF_NUM_SECRET">相对</a>\n'
        '<a href="http://192.168.1.5:8765/?&#x09;token=LEGACY_HREF_TAB_SECRET">制表符</a>\n'
        '<a href="http://192.168.1.5:8765/?view=3&amp;&#x09;t&#x0a;oken=LEGACY_HREF_SPLIT_TAB_SECRET&amp;ok2=1">拆行</a>\n'
        "<script>\n"
        f"const DATA = {json.dumps(legacy_data, ensure_ascii=False)};\n"
        "</script>\n</body></html>"
    ).encode("utf-8")

    sanitized_bytes = srv_mod._sanitize_html_for_download(legacy_html)
    sanitized_text = sanitized_bytes.decode("utf-8")
    for leak in (
        "LEGACY_KEY_SECRET",
        "LEGACY_LIST_SECRET",
        "LEGACY_ENTITY_LIST_SECRET",
        "LEGACY_LAN_SECRET",
        "LEGACY_HREF_AMP_SECRET",
        "LEGACY_HREF_NUM_SECRET",
        "LEGACY_HREF_TAB_SECRET",
        "LEGACY_HREF_SPLIT_TAB_SECRET",
    ):
        assert leak not in sanitized_text, f"/download/html leaked token {leak}"
    assert "ok=1" in sanitized_text
    assert "ok2=1" in sanitized_text
    assert "/home/example" not in sanitized_text
    assert "D:\\\\Shoot" not in sanitized_text and "D:\\Shoot" not in sanitized_text
    assert "fileserver" not in sanitized_text

    m = srv_mod.DATA_EMBED_RE.search(sanitized_text)
    assert m is not None
    parsed_dl = srv_mod._parse_embedded_data_json(m.group(1))
    assert parsed_dl["entries"][0]["original_file"] == "CamA/C0001.MP4"
    assert parsed_dl["entries"][1]["original_file"] == "CamB/B0002.MP4"
    assert parsed_dl["entries"][2]["original_file"] == "CamC/C0003.MP4"

    # Also verify live HTTP /download/html endpoint returns sanitized legacy HTML
    legacy_path = tmp_path / "legacy_snap.html"
    legacy_path.write_bytes(legacy_html)
    meta = srv_mod.extract_metadata_from_bytes(legacy_html)
    store = srv_mod.ReviewStateStore(tmp_path / "dl_st.json", tmp_path / "dl_bk", meta)
    handler_cls = srv_mod.make_handler(
        legacy_path,
        store,
        "local",
        {"port": 0, "lan_ip": "127.0.0.1", "mdns_host": None},
        server_id="srv_dl_san",
        cookie_name="rc_dl_san",
        access_token=None,
        download_name="legacy.html",
        raw_snapshot_bytes=legacy_html,
    )
    httpd = srv_mod.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    import threading as _th
    th = _th.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/download/html", timeout=5) as resp:
            dl_body = resp.read().decode("utf-8")
            assert "LEGACY_LIST_SECRET" not in dl_body
            assert "CamA/C0001.MP4" in dl_body
            assert "CamB/B0002.MP4" in dl_body
            assert "CamC/C0003.MP4" in dl_body
            assert "/home/example" not in dl_body
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_strict_rfc9110_byte_range_rejects_signed_offsets(tmp_path: Path) -> None:
    """Finding #8 [P2]: Strict RFC 9110 byte range parser rejects signed/whitespace offsets with HTTP 416."""
    srv_mod = _load_module("serve_review_range_strict", SERVE_SCRIPT)

    huge_num = "9" * 5000
    for bad_hdr in (
        "bytes=+2-+4",
        "bytes=+0-5",
        "bytes=0-+5",
        "bytes= 0-5",
        "bytes=0 -5",
        "bytes=-+4",
        "bytes=a-b",
        f"bytes={huge_num}-",
        f"bytes=0-{huge_num}",
        f"bytes=-{huge_num}",
    ):
        status, rng = srv_mod._parse_single_byte_range(bad_hdr, 100)
        assert status == "unsatisfiable" and rng is None, f"Header {bad_hdr!r} must be unsatisfiable, got {(status, rng)}"

    assert srv_mod._parse_single_byte_range("bytes=0-15", 100) == ("ok", (0, 15))
    assert srv_mod._parse_single_byte_range("bytes=10-", 100) == ("ok", (10, 99))
    assert srv_mod._parse_single_byte_range("bytes=-8", 100) == ("ok", (92, 99))

    # Verify live HTTP /api/audio returns 416 on Range: bytes=+2-+4
    fake_clip = tmp_path / "rcclip_s01_001_000000000001.m4a"
    fake_clip.write_bytes(bytes(range(64)))
    html_p = _render_test_html(tmp_path, "rng_test", package_id="pkg-rng-1", draft_id="d_rng", version_label="V1")
    raw_bytes = html_p.read_bytes()
    sha12 = hashlib.sha256(raw_bytes).hexdigest()[:12]
    meta = srv_mod.extract_metadata_from_bytes(raw_bytes)
    store = srv_mod.ReviewStateStore(tmp_path / "rng_st.json", tmp_path / "rng_bk", meta)

    class _MockAudioMgr:
        def get_clip(self, entry_id: str):
            return fake_clip, "audio/mp4", {"clip_start": 0.0, "clip_end": 2.0, "clip_duration": 2.0}, None

    handler_cls = srv_mod.make_handler(
        html_p,
        store,
        "local",
        {"port": 0, "lan_ip": "127.0.0.1", "mdns_host": None},
        server_id="srv_rng",
        cookie_name="rc_rng",
        access_token=None,
        download_name="rng.html",
        raw_snapshot_bytes=raw_bytes,
        served_html_bytes=srv_mod._inject_snapshot_meta(raw_bytes, sha12),
        snapshot_sha12=sha12,
        audio_manager=_MockAudioMgr(),
    )
    httpd = srv_mod.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    import threading as _th
    th = _th.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_address[1]}/api/audio?entry=S01-001&package_id=pkg-rng-1&v={sha12}",
            headers={"Range": "bytes=+2-+4"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_416:
            urllib.request.urlopen(req, timeout=5)
        assert exc_416.value.code == 416
        assert exc_416.value.headers.get("Content-Range") == "bytes */64"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_review_app_round1_regressions_in_node_vm() -> None:
    """Findings #4, #5, #6, #7 in Node VM: legacy draft double-click/reload, corrected text rendering, cross-card quote, stale audio metadata."""
    node_bin = shutil.which("node")
    assert node_bin, "node is required to run review_app.js regression tests"

    node_probe = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');

function createHarness(opts = {}) {
  const storageMap = opts.storageMap || new Map();
  const storage = {
    get length() { return storageMap.size; },
    key: i => Array.from(storageMap.keys())[i] ?? null,
    getItem: k => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v)),
    removeItem: k => storageMap.delete(k),
  };
  const elements = new Map();
  const docListeners = new Map();
  const postedBatches = [];
  const deferredPostResolvers = [];
  const audioInstances = [];

  function makeEl(id) {
    const listeners = new Map();
    const classes = new Set();
    const el = {
      id, value: '', textContent: '', innerHTML: '', title: '', disabled: false,
      dataset: {}, style: {}, files: [],
      classList: {
        add: (...c) => c.forEach(x => classes.add(x)),
        remove: (...c) => c.forEach(x => classes.delete(x)),
        toggle: (c, f) => { if (f === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
        contains: c => classes.has(c),
      },
      addEventListener: (ev, fn) => { if (!listeners.has(ev)) listeners.set(ev, []); listeners.get(ev).push(fn); },
      dispatch: (ev, eventObj = {}) => { for (const fn of (listeners.get(ev) || [])) fn(Object.assign({ preventDefault() {}, stopPropagation() {}, target: el }, eventObj)); },
      click() { this.dispatch('click'); },
      focus() {}, select() {}, blur() {}, scrollIntoView() {},
      closest: () => null, querySelector: () => null, querySelectorAll: () => [],
      getBoundingClientRect: () => ({ left: 100, top: 120, right: 200, bottom: 140, width: 100, height: 20 }),
      contains: () => false,
    };
    return el;
  }
  const getEl = id => { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); };

  function MockAudio() {
    const ls = new Map();
    const inst = {
      dataset: {},
      src: '',
      readyState: 0,
      _currentTime: 0,
      currentTimeHistory: [],
      playCount: 0,
      pauseCount: 0,
      metaListenersAdded: [],
      get currentTime() { return this._currentTime; },
      set currentTime(v) { this._currentTime = v; this.currentTimeHistory.push(v); },
      addEventListener(ev, fn) {
        if (!ls.has(ev)) ls.set(ev, []);
        ls.get(ev).push(fn);
        if (ev === 'loadedmetadata') this.metaListenersAdded.push(fn);
      },
      removeEventListener(ev, fn) {
        if (!ls.has(ev)) return;
        ls.set(ev, ls.get(ev).filter(f => f !== fn));
      },
      fire(ev) { for (const fn of [...(ls.get(ev) || [])]) fn(); },
      activeListeners(ev) { return [...(ls.get(ev) || [])]; },
      load() {},
      play() { this.playCount++; return Promise.resolve(); },
      pause() { this.pauseCount++; },
    };
    audioInstances.push(inst);
    return inst;
  }

  let currentSelection = { rangeCount: 0, toString: () => '', removeAllRanges: () => {} };
  const doc = {
    body: makeEl('body'),
    activeElement: null,
    getElementById: getEl,
    querySelector: sel => {
      if (sel === 'meta[name="roughcut-snapshot-sha"]' && opts.snapshotSha) {
        return { getAttribute: () => opts.snapshotSha };
      }
      return null;
    },
    querySelectorAll: () => [],
    addEventListener: (ev, fn) => { if (!docListeners.has(ev)) docListeners.set(ev, []); docListeners.get(ev).push(fn); },
    dispatch: (ev, eventObj = {}) => { for (const fn of (docListeners.get(ev) || [])) fn(Object.assign({ preventDefault() {}, stopPropagation() {} }, eventObj)); },
    createElement: tag => makeEl(tag),
    execCommand: () => true,
  };

  const winListeners = new Map();
  const win = {
    location: { protocol: opts.protocol || 'http:', search: '', pathname: '/', hash: '' },
    top: null, self: null, innerWidth: 1280, innerHeight: 800,
    localStorage: storage,
    history: { replaceState: () => {} },
    addEventListener: (ev, fn) => { if (!winListeners.has(ev)) winListeners.set(ev, []); winListeners.get(ev).push(fn); },
    getSelection: () => currentSelection,
    confirm: () => true,
    URL: { createObjectURL: () => 'blob:x', revokeObjectURL: () => {} },
    Blob: function(parts) { this._parts = parts; },
    Audio: MockAudio,
    fetch: (url, init) => {
      if (url.startsWith('/api/health')) {
        return Promise.resolve({
          ok: true, status: 200,
          json: () => Promise.resolve({
            ok: true,
            mode: 'local',
            package_id: (opts.data || {}).package_id || 'pkg-r1',
            snapshot_sha12: opts.snapshotSha || '',
            audio_enabled: Boolean(opts.audioEnabled),
          }),
        });
      }
      if (url.startsWith('/api/state') && (!init || !init.method || init.method === 'GET')) {
        return Promise.resolve({
          ok: true, status: 200,
          json: () => Promise.resolve({
            package_id: (opts.data || {}).package_id || 'pkg-r1',
            state_revision: 1,
            comments: [],
            drafts: {},
            deletedIds: [],
          }),
        });
      }
      if (url.startsWith('/api/state') && init && init.method === 'POST') {
        const body = JSON.parse(init.body);
        postedBatches.push(body);
        if (opts.deferPost) {
          return new Promise(resolve => {
            deferredPostResolvers.push(() => {
              const added = (body.client_ops && body.client_ops.upsertComments) || [];
              resolve({
                ok: true, status: 200,
                json: () => Promise.resolve({
                  ok: true,
                  state: {
                    package_id: (opts.data || {}).package_id || 'pkg-r1',
                    state_revision: 2,
                    comments: added.map(c => Object.assign({ rev: 2 }, c)),
                    drafts: {},
                    deletedIds: [],
                  },
                  conflicts: [],
                }),
              });
            });
          });
        }
        const added = (body.client_ops && body.client_ops.upsertComments) || [];
        return Promise.resolve({
          ok: true, status: 200,
          json: () => Promise.resolve({
            ok: true,
            state: {
              package_id: (opts.data || {}).package_id || 'pkg-r1',
              state_revision: 2,
              comments: added.map(c => Object.assign({ rev: 2 }, c)),
              drafts: {},
              deletedIds: [],
            },
            conflicts: [],
          }),
        });
      }
      return Promise.reject(new Error('offline'));
    },
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    requestAnimationFrame: fn => fn(),
  };
  win.top = win; win.self = win;

  const ctx = vm.createContext({
    window: win, location: win.location, document: doc,
    navigator: { clipboard: { writeText: () => Promise.resolve() } },
    localStorage: storage, Blob: win.Blob, URL: win.URL, Audio: win.Audio, fetch: win.fetch,
    getSelection: win.getSelection, innerWidth: win.innerWidth,
    setTimeout: win.setTimeout, clearTimeout: win.clearTimeout,
    setInterval: win.setInterval, clearInterval: win.clearInterval,
    requestAnimationFrame: win.requestAnimationFrame, confirm: win.confirm, console,
    DATA: opts.data,
  });
  vm.runInContext(appSrc, ctx);
  return {
    elements, doc, storage, storageMap, postedBatches, deferredPostResolvers, audioInstances,
    setSelection: s => { currentSelection = s; },
    dispatchWin: (ev, eventObj = {}) => { for (const fn of (winListeners.get(ev) || [])) fn(eventObj); },
  };
}

const flush = () => new Promise(r => setTimeout(r, 15));

(async () => {
  const baseData = {
    title: '回归测试台本', version: 'V1', mode: 'review', package_id: 'pkg-r1', draft_id: 'd_r1',
    sections: [{ id: 'S01', title: '第一章' }],
    entries: [
      {
        id: 'S01-001', chapter: 'S01', type: '同期声', speaker: '受访者',
        startSeconds: 10, endSeconds: 20,
        text: '这是校正后的正确台词',
        audioSegments: [
          { startSeconds: 10, endSeconds: 14, text: '这是错别字' },
          { startSeconds: 14, endSeconds: 20, text: '原台词' },
        ],
      },
      {
        id: 'S01-002', chapter: 'S01', type: '同期声',
        startSeconds: 30, endSeconds: 45,
        turns: [{ speaker: '受访者', text: '校正后的单轮台词' }],
        text: '校正后的单轮台词',
        audioSegments: [
          { startSeconds: 30, endSeconds: 36, text: '未校正前半' },
          { startSeconds: 36, endSeconds: 45, text: '未校正后半' },
        ],
      },
      {
        id: 'S01-003', chapter: 'S01', type: '同期声',
        startSeconds: 50, endSeconds: 60,
        text: '甲句乙句',
        audioSegments: [
          { startSeconds: 50, endSeconds: 55, text: '甲句' },
          { startSeconds: 55, endSeconds: 60, text: '乙句' },
        ],
      },
    ],
  };

  // --- Finding #5: Corrected script text MUST NOT be overwritten by stale raw audioSegments ---
  const h5 = createHarness({ protocol: 'file:', data: baseData });
  const scriptHtml = h5.elements.get('script').innerHTML;
  if (!scriptHtml.includes('这是校正后的正确台词') || scriptHtml.includes('这是错别字')) {
    throw new Error('Finding #5 failed for e.text: ' + scriptHtml);
  }
  if (!scriptHtml.includes('校正后的单轮台词') || scriptHtml.includes('未校正前半')) {
    throw new Error('Finding #5 failed for single-turn e.turns: ' + scriptHtml);
  }
  if (!scriptHtml.includes('data-seg-idx="0">甲句</span>') || !scriptHtml.includes('data-seg-idx="1">乙句</span>')) {
    throw new Error('Finding #5 broke matching audioSegments span emission: ' + scriptHtml);
  }

  // --- Finding #6: Cross-card selection keeps floating toolbar & 引用到批注 working ---
  const h6 = createHarness({ protocol: 'file:', data: baseData });
  function makeCardNode(id) {
    const card = { nodeType: 1, dataset: { id }, closest: sel => (sel.includes('.entry-card') ? card : null) };
    const body = { nodeType: 1, closest: sel => (sel.includes('.p-text') ? body : card.closest(sel)) };
    return { nodeType: 3, parentElement: body };
  }
  const n1 = makeCardNode('S01-001');
  const n2 = makeCardNode('S01-002');
  h6.setSelection({
    rangeCount: 1,
    toString: () => '跨卡片引用的台词片段',
    removeAllRanges: () => {},
    getRangeAt: () => ({
      collapsed: false,
      startContainer: n1,
      endContainer: n2,
      getBoundingClientRect: () => ({ left: 100, top: 150, width: 120, height: 24 }),
    }),
  });
  h6.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (!h6.elements.get('floatBar').classList.contains('show')) {
    throw new Error('Finding #6 failed: floatBar must stay visible on cross-card selection');
  }
  if (h6.elements.get('fbPlay').style.display !== 'none' || h6.elements.get('fbSep').style.display !== 'none') {
    throw new Error('Finding #6 failed: fbPlay and fbSep must be hidden on cross-card selection');
  }
  h6.elements.get('fbQuote').click();
  const asideHtml = h6.elements.get('asideBody').innerHTML;
  if (!asideHtml.includes('第 1–2 段') || !asideHtml.includes('跨卡片引用的台词片段')) {
    throw new Error('Finding #6 failed: fbQuote did not select cross-card range & insert quote: ' + asideHtml);
  }

  // --- Finding #4: Online imported legacy drafts persist across refresh & ignore rapid double-click ---
  const sharedStorage = new Map();
  const h4a = createHarness({ protocol: 'http:', data: baseData, storageMap: sharedStorage, deferPost: true });
  await flush();
  const importPayload = JSON.stringify({
    package_id: 'pkg-r1',
    comments: [],
    drafts: { 'S01-001': { text: '待确认的导入旧草稿', status: '修改', quote: '台词' } },
  });
  h4a.elements.get('fileImport').dispatch('change', {
    target: { files: [{ text: () => Promise.resolve(importPayload) }], value: 'x.json' },
  });
  await flush();
  if (!h4a.elements.get('legacyDraftBanner').classList.contains('show')) {
    throw new Error('Finding #4: legacyDraftBanner must show after import');
  }
  // Simulate page refresh BEFORE converting -> must survive via localStorage!
  const h4b = createHarness({ protocol: 'http:', data: baseData, storageMap: sharedStorage, deferPost: true });
  await flush();
  if (!h4b.elements.get('legacyDraftBanner').classList.contains('show') || !h4b.elements.get('legacyDraftList').innerHTML.includes('待确认的导入旧草稿')) {
    throw new Error('Finding #4 failed: imported legacy draft vanished after page refresh!');
  }
  // Rapid double-click on 转为正式批注 BEFORE server ack!
  const clickConvert = () => h4b.elements.get('legacyDraftBanner').dispatch('click', {
    target: { closest: sel => (sel === '[data-convert-draft]' ? { dataset: { convertDraft: 'S01-001', draftSource: 'imported' } } : null) },
  });
  clickConvert();
  clickConvert();
  if (!h4b.elements.get('legacyDraftList').innerHTML.includes('disabled') || !h4b.elements.get('legacyDraftList').innerHTML.includes('转存中')) {
    throw new Error('Finding #4: convert button must show disabled/in-flight state while awaiting server ack');
  }
  if (h4b.postedBatches.length !== 1 || h4b.postedBatches[0].client_ops.upsertComments.length !== 1) {
    throw new Error('Finding #4 failed: rapid double-click created duplicate upsertComments: ' + JSON.stringify(h4b.postedBatches));
  }
  // Resolve deferred server ack -> draft clears from memory AND localStorage
  while (h4b.deferredPostResolvers.length) h4b.deferredPostResolvers.shift()();
  await flush();
  if (h4b.elements.get('legacyDraftBanner').classList.contains('show')) {
    throw new Error('Finding #4: legacyDraftBanner must hide after server ack');
  }
  const persistedImp = JSON.parse(sharedStorage.get('rc_script_review:pkg-r1:imported_drafts') || '{}');
  if (Object.keys(persistedImp).length !== 0) {
    throw new Error('Finding #4: persisted imported_drafts must be empty after ack: ' + JSON.stringify(persistedImp));
  }

  // --- Round 2 P1: Importing a 2nd legacy draft for the SAME entryId while 1st convert is in-flight MUST NOT be wiped by 1st ack ---
  const r2Storage = new Map();
  const h4c = createHarness({ protocol: 'http:', data: baseData, storageMap: r2Storage, deferPost: true });
  await flush();
  h4c.elements.get('fileImport').dispatch('change', {
    target: {
      files: [{ text: () => Promise.resolve(JSON.stringify({ package_id: 'pkg-r1', comments: [], drafts: { 'S01-001': { text: '第一份导入旧稿', status: '', quote: '' } } })) }],
      value: 'imp1.json',
    },
  });
  await flush();
  // Start converting 1st draft (POST is deferred/in-flight)
  h4c.elements.get('legacyDraftBanner').dispatch('click', {
    target: { closest: sel => (sel === '[data-convert-draft]' ? { dataset: { convertDraft: 'S01-001', draftSource: 'imported' } } : null) },
  });
  // While 1st convert is still awaiting server ack, import a 2nd JSON with a DIFFERENT legacy draft on the SAME entryId!
  h4c.elements.get('fileImport').dispatch('change', {
    target: {
      files: [{ text: () => Promise.resolve(JSON.stringify({ package_id: 'pkg-r1', comments: [], drafts: { 'S01-001': { text: '第二份新导入旧稿', status: '', quote: '' } } })) }],
      value: 'imp2.json',
    },
  });
  await flush();
  // Resolve 1st convert ack -> ONLY 1st draft clears, 2nd draft MUST remain visible AND persisted!
  if (!h4c.deferredPostResolvers.length) throw new Error('Round 2 P1 setup: expected deferred POST for 1st draft');
  h4c.deferredPostResolvers.shift()();
  await flush();
  if (!h4c.elements.get('legacyDraftBanner').classList.contains('show')) {
    throw new Error('Round 2 P1 failed: 1st ack hid banner and dropped 2nd imported draft!');
  }
  const r2BannerHtml = h4c.elements.get('legacyDraftList').innerHTML;
  if (!r2BannerHtml.includes('第二份新导入旧稿') || r2BannerHtml.includes('第一份导入旧稿')) {
    throw new Error('Round 2 P1 failed: unexpected banner after 1st ack: ' + r2BannerHtml);
  }
  const r2Persisted = JSON.parse(r2Storage.get('rc_script_review:pkg-r1:imported_drafts') || '{}');
  const r2Vals = Object.values(r2Persisted);
  if (r2Vals.length !== 1 || r2Vals[0].text !== '第二份新导入旧稿') {
    throw new Error('Round 2 P1 failed: 2nd imported draft not preserved in localStorage: ' + JSON.stringify(r2Persisted));
  }

  // --- Round 3 P1: Two open tabs (Tab A & Tab B); importing legacy draft in Tab A MUST NOT be wiped when Tab B pulls remote state ---
  const multiTabStorage = new Map();
  const tabA = createHarness({ protocol: 'http:', data: baseData, storageMap: multiTabStorage });
  const tabB = createHarness({ protocol: 'http:', data: baseData, storageMap: multiTabStorage });
  await flush();
  // Import legacy draft in Tab A
  tabA.elements.get('fileImport').dispatch('change', {
    target: {
      files: [{ text: () => Promise.resolve(JSON.stringify({ package_id: 'pkg-r1', comments: [], drafts: { 'S01-001': { text: '多标签不丢失的导入旧稿', status: '', quote: '' } } })) }],
      value: 'mt.json',
    },
  });
  await flush();
  // Switch to Tab B and trigger visibilitychange / focus server pull (Tab B had empty in-memory importedLegacyDrafts)
  tabB.doc.visibilityState = 'visible';
  if (typeof tabB.dispatchWin === 'function') {
    tabB.dispatchWin('visibilitychange');
    tabB.dispatchWin('focus');
  }
  await flush();
  // Reload Tab A -> imported draft MUST still exist in shared localStorage AND show in banner!
  const tabAReload = createHarness({ protocol: 'http:', data: baseData, storageMap: multiTabStorage });
  await flush();
  if (!tabAReload.elements.get('legacyDraftBanner').classList.contains('show') || !tabAReload.elements.get('legacyDraftList').innerHTML.includes('多标签不丢失的导入旧稿')) {
    throw new Error('Round 3 P1 failed: Tab B server pull wiped Tab A imported legacy draft! storage=' + multiTabStorage.get('rc_script_review:pkg-r1:imported_drafts'));
  }

  // --- Finding #7: Stale loadedmetadata ignored after card switch and Escape ---
  const h7 = createHarness({ protocol: 'http:', data: baseData, audioEnabled: true, snapshotSha: 'sha123456789' });
  await flush();
  // Select S01-001 and start playing (seek to ratio 0.5 -> offset 7s on [8, 22])
  h7.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '.entry-card' ? { dataset: { id: 'S01-001' } } : null) },
    shiftKey: false,
  });
  h7.elements.get('script').dispatch('pointerdown', {
    target: {
      closest: sel => (sel === '.pl-track' ? {
        dataset: { track: 'S01-001' },
        classList: { add() {}, remove() {} },
        getBoundingClientRect: () => ({ left: 0, width: 100 }),
      } : null),
    },
    clientX: 50,
  });
  const aud = h7.audioInstances[0];
  if (!aud || aud.metaListenersAdded.length !== 1) {
    throw new Error('Finding #7 setup: expected 1 loadedmetadata listener on card A');
  }
  const staleMetaA = aud.metaListenersAdded[0];
  // Switch to S01-002 BEFORE card A's loadedmetadata fires!
  h7.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '.entry-card' ? { dataset: { id: 'S01-002' } } : null) },
    shiftKey: false,
  });
  if (aud.activeListeners('loadedmetadata').length !== 0) {
    throw new Error('Finding #7 failed: switching cards did not remove stale loadedmetadata listener');
  }
  // Start playing S01-002 at offset 0 (readyState still 0)
  h7.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-toggle]' ? { dataset: { toggle: 'S01-002' } } : null) },
  });
  // Manually fire stale A listener -> MUST be completely ignored!
  const beforeTimes = aud.currentTimeHistory.length;
  const beforePlays = aud.playCount;
  staleMetaA();
  if (aud.currentTimeHistory.length !== beforeTimes || aud.playCount !== beforePlays) {
    throw new Error('Finding #7 failed: stale card A loadedmetadata mutated card B playback!');
  }
  // Now press Escape BEFORE card B's loadedmetadata fires, then fire card B's captured listener -> MUST NOT throw or play!
  const staleMetaB = aud.metaListenersAdded[aud.metaListenersAdded.length - 1];
  h7.doc.dispatch('keydown', { key: 'Escape' });
  if (aud.activeListeners('loadedmetadata').length !== 0) {
    throw new Error('Finding #7 failed: Escape did not remove pending loadedmetadata listener');
  }
  const playsBeforeEscFire = aud.playCount;
  staleMetaB();
  if (aud.playCount !== playsBeforeEscFire) {
    throw new Error('Finding #7 failed: stale loadedmetadata resumed playback after Escape!');
  }

  // --- Auto-quote sync on selection, float-bar below positioning, #newText preservation, and #qx anti-resurrection ---
  const hAuto = createHarness({ protocol: 'file:', data: baseData });
  const autoNode = makeCardNode('S01-002');
  const autoRangeObj = {
    collapsed: false,
    startContainer: autoNode,
    endContainer: autoNode,
    getBoundingClientRect: () => ({ left: 120, top: 180, width: 100, height: 22 }),
  };
  hAuto.setSelection({
    rangeCount: 1,
    toString: () => '第二段划词自动引用',
    removeAllRanges: () => {},
    getRangeAt: () => autoRangeObj,
  });
  hAuto.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  const autoAside = hAuto.elements.get('asideBody').innerHTML;
  if (!autoAside.includes('第 2 段') || !autoAside.includes('第二段划词自动引用')) {
    throw new Error('Auto-quote failed: selecting text must immediately sync quote into asideBody: ' + autoAside);
  }
  const fbTopNum = parseFloat(hAuto.elements.get('floatBar').style.top || '0');
  if (!(fbTopNum >= 202)) {
    throw new Error('FloatBar must prefer positioning below selection (avoiding Edge Mini Menu), got top=' + fbTopNum);
  }
  // Clicking inside #aside (collapsing selection) MUST keep pendingQuote intact for typing
  const asideTarget = { closest: sel => (sel === '#aside' ? hAuto.doc.getElementById('aside') : null) };
  hAuto.doc.dispatch('mousedown', { target: asideTarget });
  hAuto.setSelection({ rangeCount: 0, toString: () => '', removeAllRanges: () => {} });
  hAuto.doc.dispatch('mouseup', { target: asideTarget, shiftKey: false });
  if (!hAuto.elements.get('asideBody').innerHTML.includes('第二段划词自动引用')) {
    throw new Error('Clicking inside #aside must preserve auto-synced pendingQuote');
  }
  // Clicking #qx dismisses the quote and prevents identical selection from resurrecting it
  hAuto.doc.dispatch('mousedown', { target: {} });
  hAuto.setSelection({
    rangeCount: 1,
    toString: () => '可撤销的引用片段',
    removeAllRanges: () => {},
    getRangeAt: () => autoRangeObj,
  });
  hAuto.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (!hAuto.elements.get('asideBody').innerHTML.includes('可撤销的引用片段')) {
    throw new Error('Second auto-quote did not appear before #qx test');
  }
  hAuto.elements.get('asideBody').dispatch('click', { target: { id: 'qx', closest: () => null } });
  if (hAuto.elements.get('asideBody').innerHTML.includes('可撤销的引用片段')) {
    throw new Error('Clicking #qx did not clear pendingQuote');
  }
  // Re-dispatching mouseup/selectionchange for identical selection MUST NOT resurrect dismissed quote
  hAuto.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (hAuto.elements.get('asideBody').innerHTML.includes('可撤销的引用片段')) {
    throw new Error('Dismissed quote was resurrected by identical selection event');
  }
  // Clicking outside #aside with collapsed selection clears idle auto-quote
  hAuto.setSelection({
    rangeCount: 1,
    toString: () => '待取消自动引用',
    removeAllRanges: () => {},
    getRangeAt: () => autoRangeObj,
  });
  hAuto.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (!hAuto.elements.get('asideBody').innerHTML.includes('待取消自动引用')) {
    throw new Error('Fresh auto-quote did not appear');
  }
  hAuto.doc.dispatch('mousedown', { target: {} });
  hAuto.setSelection({ rangeCount: 0, toString: () => '', removeAllRanges: () => {} });
  hAuto.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (hAuto.elements.get('asideBody').innerHTML.includes('待取消自动引用')) {
    throw new Error('Collapsing selection outside #aside must clear idle auto-quote');
  }

  // --- VERIFY R1 P1 #2: Shift multi-select (1..3) -> select phrase A -> re-select phrase B inside card 2 MUST preserve multi-card range ---
  const hShift = createHarness({ protocol: 'file:', data: baseData });
  hShift.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '.entry-card' ? { dataset: { id: 'S01-001' } } : null) },
    shiftKey: false,
  });
  hShift.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '.entry-card' ? { dataset: { id: 'S01-003' } } : null) },
    shiftKey: true,
  });
  if (!hShift.elements.get('asideBody').innerHTML.includes('第 1–3 段')) {
    throw new Error('Shift multi-select 1..3 failed before quote adjustment test');
  }
  const shiftCard2Node = makeCardNode('S01-002');
  const shiftRange = {
    collapsed: false,
    startContainer: shiftCard2Node,
    endContainer: shiftCard2Node,
    getBoundingClientRect: () => ({ left: 100, top: 180, width: 80, height: 20 }),
  };
  hShift.setSelection({ rangeCount: 1, toString: () => '初次划选片段', removeAllRanges: () => {}, getRangeAt: () => shiftRange });
  hShift.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (!hShift.elements.get('asideBody').innerHTML.includes('第 1–3 段') || !hShift.elements.get('asideBody').innerHTML.includes('初次划选片段')) {
    throw new Error('First quote inside Shift range 1..3 broke range or quote: ' + hShift.elements.get('asideBody').innerHTML);
  }
  // Adjust quote inside card 2 a second time -> MUST STILL preserve 第 1–3 段!
  hShift.setSelection({ rangeCount: 1, toString: () => '调整后的引用片段', removeAllRanges: () => {}, getRangeAt: () => shiftRange });
  hShift.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  const shiftAsideAfter = hShift.elements.get('asideBody').innerHTML;
  if (!shiftAsideAfter.includes('第 1–3 段') || !shiftAsideAfter.includes('调整后的引用片段')) {
    throw new Error('VERIFY R1 P1 #2 regression: re-selecting inside Shift range shrank multi-card range: ' + shiftAsideAfter);
  }

  // --- VERIFY R1 P1 #1: Clicking #fbPlay (听选区) preserves auto-synced pendingQuote across removeAllRanges + selectionchange ---
  const hPlay = createHarness({ protocol: 'http:', data: baseData, snapshotSha: 'sha123456789', audioEnabled: true });
  await flush();
  const playCard1 = { nodeType: 1, dataset: { id: 'S01-001' }, closest: sel => (sel.includes('.entry-card') ? playCard1 : null) };
  const playSeg0 = {
    nodeType: 1, dataset: { segIdx: '0' },
    closest: sel => (sel.includes('data-seg-idx') ? playSeg0 : (sel.includes('.turn-txt') || sel.includes('.p-text') ? playSeg0 : playCard1.closest(sel))),
  };
  const playTxt = { nodeType: 3, parentElement: playSeg0 };
  const playRange = {
    collapsed: false, startContainer: playTxt, endContainer: playTxt,
    getBoundingClientRect: () => ({ left: 100, top: 160, width: 90, height: 20 }),
  };
  hPlay.setSelection({
    rangeCount: 1,
    toString: () => '试听后要批注的原句',
    removeAllRanges: () => {
      hPlay.setSelection({ rangeCount: 0, toString: () => '', removeAllRanges: () => {} });
      hPlay.doc.dispatch('selectionchange', {});
    },
    getRangeAt: () => playRange,
  });
  hPlay.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (!hPlay.elements.get('asideBody').innerHTML.includes('试听后要批注的原句')) {
    throw new Error('Pre-fbPlay auto-quote missing');
  }
  hPlay.elements.get('fbPlay').click();
  if (!hPlay.elements.get('asideBody').innerHTML.includes('试听后要批注的原句')) {
    throw new Error('VERIFY R1 P1 #1 regression: clicking #fbPlay cleared auto-synced pendingQuote');
  }
  // Re-dragging another snippet after #fbPlay still auto-updates pendingQuote cleanly
  hPlay.setSelection({
    rangeCount: 1,
    toString: () => '听完后重新划选的片段',
    removeAllRanges: () => {},
    getRangeAt: () => playRange,
  });
  hPlay.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (!hPlay.elements.get('asideBody').innerHTML.includes('听完后重新划选的片段')) {
    throw new Error('Re-dragging after #fbPlay failed to update auto-synced pendingQuote');
  }

  // --- VERIFY R2 P1: Locking quote on card 1 via #fbQuote, then auditioning card 2 via #fbPlay MUST NOT leak card 1's quote onto card 2 ---
  hPlay.elements.get('fbQuote').click();
  if (!hPlay.elements.get('asideBody').innerHTML.includes('听完后重新划选的片段') || !hPlay.elements.get('asideBody').innerHTML.includes('第 1 段')) {
    throw new Error('Locking quote on card 1 via #fbQuote failed');
  }
  const playCard2 = { nodeType: 1, dataset: { id: 'S01-002' }, closest: sel => (sel.includes('.entry-card') ? playCard2 : null) };
  const playCard2Seg0 = {
    nodeType: 1, dataset: { segIdx: '0' },
    closest: sel => (sel.includes('data-seg-idx') ? playCard2Seg0 : (sel.includes('.turn-txt') || sel.includes('.p-text') ? playCard2Seg0 : playCard2.closest(sel))),
  };
  const playCard2Txt = { nodeType: 3, parentElement: playCard2Seg0 };
  const playCard2Range = {
    collapsed: false, startContainer: playCard2Txt, endContainer: playCard2Txt,
    getBoundingClientRect: () => ({ left: 100, top: 240, width: 90, height: 20 }),
  };
  hPlay.setSelection({
    rangeCount: 1,
    toString: () => '第二段试听句子',
    removeAllRanges: () => {
      hPlay.setSelection({ rangeCount: 0, toString: () => '', removeAllRanges: () => {} });
      hPlay.doc.dispatch('selectionchange', {});
    },
    getRangeAt: () => playCard2Range,
  });
  hPlay.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  hPlay.elements.get('fbPlay').click();
  const afterCrossPlayAside = hPlay.elements.get('asideBody').innerHTML;
  if (!afterCrossPlayAside.includes('第 2 段') || afterCrossPlayAside.includes('听完后重新划选的片段')) {
    throw new Error('VERIFY R2 P1 regression: #fbPlay on card 2 leaked locked quote from card 1: ' + afterCrossPlayAside);
  }

  console.log('ROUND1_VM_ALL_OK');
})().catch(err => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", node_probe, str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "ROUND1_VM_ALL_OK"


def test_review_theme_css_excludes_card_chrome_from_cross_card_selection() -> None:
    css = (SKILL_DIR / "assets" / "review_theme.css").read_text(encoding="utf-8")
    for selector in (".p-no", ".p-head", ".spk", ".check", ".player", ".d-meta-line", ".d-notes"):
        match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
        assert match is not None, f"Missing CSS block for {selector}"
        block = match.group(1)
        assert "user-select: none;" in block, f"{selector} must set user-select: none"
        assert "-webkit-user-select: none;" in block, f"{selector} must set -webkit-user-select: none"
    orig_match = re.search(r"(?m)^\.orig\s*\{([^}]*)\}", css)
    assert orig_match is not None
    assert "user-select: none" not in orig_match.group(1)


def test_render_transcripts_page_project_cli_and_exact_adoption(tmp_path: Path) -> None:
    """Verify read-only CLI flags (--content-draft-id, --offset/--limit, transcript-page),
    exact Core _adoption_by_segment coverage (adopted vs partial vs unadopted),
    and zero leakage of local absolute paths."""
    cli_log = tmp_path / "cli_calls.jsonl"
    fake_cli = tmp_path / "fake_roughcut_cli.py"
    view_hash = "b" * 64
    tr_mod = _load_module("render_transcripts_unit_helper", RENDER_TRANSCRIPTS_SCRIPT)
    draft_payload = {
        "schema_version": 2,
        "content_draft_id": "draft_v2",
        "source_bindings": [{"source_id": "src_01", "transcript_version_id": "tv_01"}],
        "blocks": [
            {
                "kind": "source_excerpt",
                "block_id": "blk_001",
                "refs": [
                    {"source_id": "src_01", "transcript_version_id": "tv_01", "segment_id": "seg_01", "start_ticks": 120000, "end_ticks": 360000},
                    {"source_id": "src_01", "transcript_version_id": "tv_01", "segment_id": "seg_02", "start_ticks": 360000, "end_ticks": 600000},
                ],
            },
            {
                "kind": "source_excerpt",
                "block_id": "blk_002",
                "refs": [
                    {"source_id": "src_01", "transcript_version_id": "tv_01", "segment_id": "seg_03", "start_ticks": 600000, "end_ticks": 840000},
                ],
            },
            {
                "kind": "narration",
                "block_id": "blk_003",
                "status": "recorded",
                "recorded_refs": [
                    {"source_id": "src_01", "transcript_version_id": "tv_01", "segment_id": "seg_05", "start_ticks": 1440000, "end_ticks": 1920000},
                ],
            },
            {
                "kind": "narration",
                "block_id": "blk_004",
                "status": "unrecorded",
                "text": "未录解说占位\r\n第二行Windows换行\r第三行CR",
            },
        ],
    }
    from roughcut.domain.workflow import subject_content_hash

    draft_hash = tr_mod._content_draft_subject_hash(draft_payload)
    assert draft_hash == subject_content_hash("content_draft", 2, draft_payload)
    assert draft_hash and len(draft_hash) == 64

    fake_cli.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

args = sys.argv[1:]
sub = args[0]
with open({str(cli_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")

def flag(name):
    idx = args.index(name)
    return args[idx + 1]

if sub == "workflow-status":
    raise SystemExit("FORBIDDEN: render_transcripts_page must never call workflow-status")

if sub == "project-open":
    print(json.dumps({{
        "ok": True,
        "project": {{
            "project_id": "proj_demo",
            "name": "示例人物片",
            "revision": 7,
            "active_transcript_versions": {{"src_01": "tv_01"}},
            "sources": [{{
                "source_id": "src_01",
                "display_name": "01_深度采访",
                "probe": {{"duration_ticks": 120_000 * 300}},
                "locator": {{"absolute_path": "/Users/secretuser/Movies/A机/C0011.MP4"}}
            }}]
        }}
    }}, ensure_ascii=False))
elif sub == "content-draft-read":
    did = flag("--content-draft-id")
    assert did == "draft_v2", f"Unexpected draft id: {{did}}"
    print(json.dumps({{
        "ok": True,
        "content_draft": {json.dumps(draft_payload, ensure_ascii=False)}
    }}, ensure_ascii=False))
elif sub == "readable-transcript-read":
    offset = int(flag("--offset"))
    limit = int(flag("--limit"))
    assert limit == 200
    all_paras = [
        {{
            "paragraph_id": "para_001",
            "display_number": "P001",
            "source_id": "src_01",
            "transcript_version_id": "tv_01",
            "source_display_name": "01_深度采访",
            "person_name": "张三",
            "local_speaker_id": "spk_0",
            "text": "第一句已校对文本。\\n第二句完整入选。",
            "start_ticks": 120000,
            "end_ticks": 600000,
            "refs": [
                {{"segment_id": "seg_01", "start_ticks": 120000, "end_ticks": 360000}},
                {{"segment_id": "seg_02", "start_ticks": 360000, "end_ticks": 600000}},
            ]
        }},
        {{
            "paragraph_id": "para_002",
            "display_number": "P002",
            "source_id": "src_01",
            "transcript_version_id": "tv_01",
            "source_display_name": "01_深度采访",
            "person_name": "张三",
            "local_speaker_id": "spk_0",
            "text": "第三句只用了一半。\\n第四句完全没用。",
            "start_ticks": 600000,
            "end_ticks": 1320000,
            "refs": [
                {{"segment_id": "seg_03", "start_ticks": 600000, "end_ticks": 1080000}},
                {{"segment_id": "seg_04", "start_ticks": 1080000, "end_ticks": 1320000}},
            ]
        }},
        {{
            "paragraph_id": "para_003",
            "display_number": "P003",
            "source_id": "src_01",
            "transcript_version_id": "tv_01",
            "source_display_name": "01_深度采访",
            "person_name": "旁白",
            "local_speaker_id": "spk_nar",
            "text": "这是一段已录解说，已被草稿采用。",
            "start_ticks": 1440000,
            "end_ticks": 1920000,
            "refs": [
                {{"segment_id": "seg_05", "start_ticks": 1440000, "end_ticks": 1920000}},
            ]
        }},
        {{
            "paragraph_id": "para_004",
            "display_number": "P004",
            "source_id": "src_01",
            "transcript_version_id": "tv_01",
            "source_display_name": "01_深度采访",
            "person_name": "李四",
            "local_speaker_id": "spk_1",
            "text": "哈哈，我真的哈哈，最后哈哈。",
            "start_ticks": 2040000,
            "end_ticks": 2400000,
            "refs": [
                {{"segment_id": "seg_06", "start_ticks": 2040000, "end_ticks": 2400000}},
            ]
        }},
    ]
    if offset == 0:
        page_items, next_cursor = all_paras[:2], 2
    else:
        page_items, next_cursor = all_paras[2:], None
    print(json.dumps({{
        "ok": True,
        "readable_transcript": {{
            "view_hash": {view_hash!r},
            "project_id": "proj_demo",
            "project_revision": 7,
            "source_bindings": [{{"source_id": "src_01", "transcript_version_id": "tv_01"}}],
            "paragraphs": page_items,
            "next_cursor": next_cursor,
        }}
    }}, ensure_ascii=False))
elif sub == "transcript-page":
    offset = int(flag("--offset"))
    limit = int(flag("--limit"))
    assert flag("--source-id") == "src_01"
    assert flag("--transcript-id") == "tv_01"
    segs = [
        {{"segment_id": "seg_01", "start_ticks": 120000, "end_ticks": 360000, "original_text": "第一句原错字。", "corrected_text": "第一句已校对文本。"}},
        {{"segment_id": "seg_02", "start_ticks": 360000, "end_ticks": 600000, "original_text": "第二句完整入选。", "corrected_text": None}},
        {{"segment_id": "seg_03", "start_ticks": 600000, "end_ticks": 1080000, "original_text": "第三句只用了一半。", "corrected_text": None}},
        {{"segment_id": "seg_04", "start_ticks": 1080000, "end_ticks": 1320000, "original_text": "第四句完全没用。", "corrected_text": None}},
        {{"segment_id": "seg_05", "start_ticks": 1440000, "end_ticks": 1920000, "original_text": "这是一段已录解说，已被草稿采用。", "corrected_text": None}},
        {{"segment_id": "seg_06", "start_ticks": 2040000, "end_ticks": 2400000, "original_text": "哈哈，我真的哈哈，最后哈哈。", "corrected_text": None}},
    ]
    if offset == 0:
        out_segs, next_off = segs[:3], 3
    else:
        out_segs, next_off = segs[3:], None
    print(json.dumps({{
        "ok": True,
        "transcript_page": {{"segments": out_segs, "next_offset": next_off}}
    }}, ensure_ascii=False))
else:
    raise SystemExit(f"Unexpected subcommand: {{sub}}")
""",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)

    review_data_path = tmp_path / "review_data.json"
    review_data = {
        "package_id": "pkg-demo-v2",
        "title": "示例人物片",
        "version": "V2｜初稿",
        "draft_id": "draft_v2",
        "draft_schema_version": 2,
        "draft_content_hash": draft_hash,
        "version_label": "V2",
        "sections": [{"id": "01", "title": "第一章 开场"}],
        "entries": [
            {"id": "S01-001", "chapter": "01", "type": "同期声", "draftBlockId": "blk_001", "text": "第一句"},
            {"id": "S01-002", "chapter": "01", "type": "同期声", "draftBlockId": "blk_002", "text": "第三句"},
            {"id": "S01-003", "chapter": "01", "type": "解说", "draftBlockId": "blk_003", "text": "这是一段已录解说"},
        ],
    }
    review_data_path.write_text(json.dumps(review_data, ensure_ascii=False), encoding="utf-8")

    out_html = tmp_path / "transcripts_v2.html"
    proj_dir = tmp_path / "fake_project"
    proj_dir.mkdir()

    # Cross-version mismatch guards: wrong --content-draft-id or wrong draft_content_hash MUST fail fast!
    res_bad_id = _run_py(
        RENDER_TRANSCRIPTS_SCRIPT,
        "--project", str(proj_dir),
        "--content-draft-id", "draft_v1",
        "--review-data", str(review_data_path),
        "--cli", str(fake_cli),
        "--output", str(tmp_path / "bad_id.html"),
    )
    assert res_bad_id.returncode != 0 and "does not match review_data.draft_id" in res_bad_id.stderr

    bad_rd = copy.deepcopy(review_data)
    bad_rd["draft_content_hash"] = "9" * 64
    bad_rd_path = tmp_path / "bad_review_data.json"
    bad_rd_path.write_text(json.dumps(bad_rd, ensure_ascii=False), encoding="utf-8")
    res_bad_hash = _run_py(
        RENDER_TRANSCRIPTS_SCRIPT,
        "--project", str(proj_dir),
        "--content-draft-id", "draft_v2",
        "--review-data", str(bad_rd_path),
        "--cli", str(fake_cli),
        "--output", str(tmp_path / "bad_hash.html"),
    )
    assert res_bad_hash.returncode != 0 and "does not match authoritative" in res_bad_hash.stderr

    cli_log.unlink(missing_ok=True)
    res = _run_py(
        RENDER_TRANSCRIPTS_SCRIPT,
        "--project",
        str(proj_dir),
        "--content-draft-id",
        "draft_v2",
        "--review-data",
        str(review_data_path),
        "--cli",
        str(fake_cli),
        "--output",
        str(out_html),
    )
    assert res.returncode == 0, res.stderr + res.stdout
    summary = json.loads(res.stdout)
    assert summary["ok"] is True
    assert summary["adopted_count"] == 2  # P001 (source_excerpt) + P003 (recorded narration!)
    assert summary["partial_count"] == 1  # P002
    assert summary["unadopted_count"] == 1  # P004

    calls = [json.loads(line) for line in cli_log.read_text(encoding="utf-8").splitlines()]
    assert all(c[0] != "workflow-status" for c in calls)
    assert any(c[0] == "content-draft-read" and "--content-draft-id" in c for c in calls)
    assert sum(1 for c in calls if c[0] == "readable-transcript-read") == 2
    assert sum(1 for c in calls if c[0] == "transcript-page") == 2

    raw_html = out_html.read_text(encoding="utf-8")
    assert "/Users/secretuser" not in raw_html
    serve_mod = _load_module("serve_review_tr_render_test", SERVE_SCRIPT)
    embedded = serve_mod._extract_embedded_data_from_bytes(out_html.read_bytes(), str(out_html))
    assert embedded["page_kind"] == "transcripts"
    assert embedded["package_id"] == "pkg-demo-v2"
    assert embedded["draft_content_hash"] == draft_hash
    assert embedded["sources"][0]["original_file"] == "A机/C0011.MP4"
    # Source duration comes from probe.duration_ticks (300.0s), NOT last segment end (20.0s)!
    assert embedded["sources"][0]["duration_sec"] == 300.0

    p1, p2, p3, p4 = embedded["paragraphs"]
    assert p1["adoption_status"] == "adopted"
    assert p1["segments"][0]["char_start"] == 0
    assert p1["segments"][0]["char_end"] == len("第一句已校对文本。")
    assert p1["segments"][1]["char_start"] == len("第一句已校对文本。") + 1
    assert p1["segments"][1]["text"] == "第二句完整入选。"
    assert p2["adoption_status"] == "partial"
    assert p2["segments"][0]["adoption_status"] == "partial"
    assert p2["segments"][1]["adoption_status"] == "unadopted"
    assert p3["adoption_status"] == "adopted"  # recorded narration!
    assert p4["adoption_status"] == "unadopted"


def test_transcripts_app_js_vm_citations_occurrences_and_adjacency_guards() -> None:
    """Verify transcripts_app.js citation formatting, repeated occurrence numbering (matching Core
    overlapping scan), emoji codepoints, filtered non-adjacent blocking, and copy event exclusions."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    probe = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');

const DATA = {
  page_kind: 'transcripts',
  package_id: 'pkg-tr-vm',
  title: 'VM测试',
  view_hash: 'abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890',
  sources: [
    { source_id: 'src_01', transcript_version_id: 'tv_01', display_name: '01_主采', duration_sec: 120, adopted_pct: 50, adopted_count: 1, partial_count: 0, unadopted_count: 2 },
    { source_id: 'src_02', transcript_version_id: 'tv_02', display_name: '02_补采', duration_sec: 60, adopted_pct: 0, adopted_count: 0, partial_count: 0, unadopted_count: 1 },
  ],
  paragraphs: [
    {
      index: 0, paragraph_id: 'para_01', display_number: 'P001',
      source_id: 'src_01', transcript_version_id: 'tv_01', source_display_name: '01_主采',
      speaker: '张三', text: '哈哈哈，我真的哈哈。', start_sec: 1.0, end_sec: 5.0, adoption_status: 'unadopted', used_by: [],
      segments: [{ segment_id: 'seg_01', start_sec: 1.0, end_sec: 5.0, char_start: 0, char_end: 10, text: '哈哈哈，我真的哈哈。' }],
    },
    {
      index: 1, paragraph_id: 'para_02', display_number: 'P002',
      source_id: 'src_01', transcript_version_id: 'tv_01', source_display_name: '01_主采',
      speaker: '张三', text: '😀笑完继续说。', start_sec: 5.5, end_sec: 9.0, adoption_status: 'adopted', used_by: [],
      segments: [{ segment_id: 'seg_02', start_sec: 5.5, end_sec: 9.0, char_start: 0, char_end: 7, text: '😀笑完继续说。' }],
    },
    {
      index: 2, paragraph_id: 'para_03', display_number: 'P003',
      source_id: 'src_01', transcript_version_id: 'tv_01', source_display_name: '01_主采',
      speaker: '张三', text: '第三段未采用。', start_sec: 10.0, end_sec: 14.0, adoption_status: 'unadopted', used_by: [],
      segments: [{ segment_id: 'seg_03', start_sec: 10.0, end_sec: 14.0, char_start: 0, char_end: 7, text: '第三段未采用。' }],
    },
    {
      index: 3, paragraph_id: 'para_04', display_number: 'P004',
      source_id: 'src_02', transcript_version_id: 'tv_02', source_display_name: '02_补采',
      speaker: '李四', text: '另一个素材。', start_sec: 2.0, end_sec: 6.0, adoption_status: 'unadopted', used_by: [],
      segments: [{ segment_id: 'seg_04', start_sec: 2.0, end_sec: 6.0, char_start: 0, char_end: 6, text: '另一个素材。' }],
    },
  ],
};

const docListeners = {};
const stubEl = () => ({
  innerHTML: '', textContent: '', value: '', style: {}, hidden: false,
  classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
  addEventListener(){}, querySelectorAll(){ return []; }, querySelector(){ return null; },
  contains(){ return false; }, getAttribute(){ return ''; },
});
const els = new Map();
const getEl = id => { if (!els.has(id)) els.set(id, stubEl()); return els.get(id); };
const doc = {
  readyState: 'complete',
  activeElement: null,
  getElementById: getEl,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};
const win = {
  location: { protocol: 'file:', hash: '', href: 'file:///tmp/t.html' },
  addEventListener() {},
  getSelection: () => ({ rangeCount: 0, isCollapsed: true }),
  isSecureContext: false,
};
const ctx = vm.createContext({
  window: win, document: doc, location: win.location, navigator: {}, DATA,
  URLSearchParams, setTimeout, clearTimeout, console,
});
vm.runInContext(appSrc, ctx);
const T = win.__ROUGHCUT_TRANSCRIPTS_TEST__;

// 1. Overlapping occurrences matching Core _occurrences (cursor = pos + 1): '哈哈' in '哈哈哈，我真的哈哈。' -> [0, 1, 7]
const occs = T.findCodePointOccurrences('哈哈哈，我真的哈哈。', '哈哈');
if (JSON.stringify(occs) !== '[0,1,7]') throw new Error('Occurrence mismatch: ' + JSON.stringify(occs));

// 2. Partial repeated citation emits exact #occurrence
const rRep = T.formatTranscriptCitation([{ paragraph: DATA.paragraphs[0], startCp: 7, endCp: 9, text: '哈哈' }], DATA);
if (!rRep.ok || !rRep.citation.includes('p=para_01[7:9]#2') || !rRep.citation.includes('vh=abcdef123456') || !rRep.citation.includes('tv=tv_01')) {
  throw new Error('Repeated partial citation wrong: ' + JSON.stringify(rRep));
}

// 3. Full paragraph copy omits [0:N]
const rFull = T.buildFullParagraphSelection(DATA.paragraphs[0]);
if (!rFull.ok || !rFull.citation.includes('（定位：p=para_01｜src=src_01｜tv=tv_01｜seg=seg_01｜vh=abcdef123456）')) {
  throw new Error('Full paragraph citation wrong: ' + JSON.stringify(rFull));
}

// 4. Astral Unicode codepoint offset matches Python len()
const cpOff = T.utf16ToCodePoints('😀笑完继续说。', 2); // UTF-16 offset 2 is after 😀 (1 codepoint)
if (cpOff !== 1 || T.codePointSlice('😀笑完继续说。', 1, 3) !== '笑完') {
  throw new Error('Codepoint offset mismatch: ' + cpOff);
}

// 5. Cross-paragraph adjacent succeeds
const rAdj = T.formatTranscriptCitation([
  { paragraph: DATA.paragraphs[0], startCp: 4, endCp: 10, text: '我真的哈哈。' },
  { paragraph: DATA.paragraphs[1], startCp: 0, endCp: 7, text: '😀笑完继续说。' },
], DATA);
if (!rAdj.ok || !rAdj.citation.includes('跨2段') || !rAdj.citation.includes('p=para_01[4:10],p=para_02')) {
  throw new Error('Adjacent cross-para wrong: ' + JSON.stringify(rAdj));
}

// 6. Filtered non-adjacent (index 0 -> index 2 skipping hidden index 1) MUST fail
const rSkip = T.formatTranscriptCitation([
  { paragraph: DATA.paragraphs[0], startCp: 0, endCp: 10, text: DATA.paragraphs[0].text },
  { paragraph: DATA.paragraphs[2], startCp: 0, endCp: 7, text: DATA.paragraphs[2].text },
], DATA);
if (rSkip.ok || !rSkip.error.includes('中间段落')) {
  throw new Error('Non-adjacent filtered selection should have been blocked: ' + JSON.stringify(rSkip));
}

// 7. Cross-source MUST fail
const rCrossSrc = T.formatTranscriptCitation([
  { paragraph: DATA.paragraphs[2], startCp: 0, endCp: 7, text: DATA.paragraphs[2].text },
  { paragraph: DATA.paragraphs[3], startCp: 0, endCp: 6, text: DATA.paragraphs[3].text },
], DATA);
if (rCrossSrc.ok || !rCrossSrc.error.includes('不同素材')) {
  throw new Error('Cross-source selection should have been blocked: ' + JSON.stringify(rCrossSrc));
}

// 8. Deep link hash parser
const dl = T.parseDeepLinkHash('#src=src_01&t=42.5&entry=S01-002');
if (!dl || dl.src !== 'src_01' || dl.t !== 42.5 || dl.entry !== 'S01-002') {
  throw new Error('Deep link parse failed: ' + JSON.stringify(dl));
}

// 9. Document copy listener ignores selected text inside search <input>
doc.activeElement = { tagName: 'INPUT', selectionStart: 0, selectionEnd: 2 };
let prevented = false;
for (const fn of (docListeners.copy || [])) {
  fn({ preventDefault: () => { prevented = true; }, clipboardData: { setData() {} } });
}
if (prevented) throw new Error('Copy listener must not hijack copy inside search <input>');

console.log('TRANSCRIPTS_VM_OK');
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(TRANSCRIPTS_APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "TRANSCRIPTS_VM_OK"


def test_serve_review_transcripts_routes_lan_auth_hotswap_and_audio_truncation(tmp_path: Path) -> None:
    """Verify /transcripts LAN cookie auth, stale-version HTTP 409, /download/transcripts sanitization,
    /api/audio?kind=transcript accurate truncation (clip_end < core_end), version-safe hot-swap
    non-inheritance, and ReviewStateStore quoteRange passthrough."""
    serve_mod = _load_module("serve_review_tr_http_test", SERVE_SCRIPT)

    draft_hash_v1 = "1" * 64
    draft_hash_v2 = "2" * 64
    review_v1 = _sample_review_data(package_id="pkg-tr-srv")
    review_v1["title"] = "联调片"
    review_v1["draft_id"] = "draft_v1"
    review_v1["draft_content_hash"] = draft_hash_v1
    review_v1["version_label"] = "V1"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    review_v1_json = work_dir / "review_v1.json"
    review_v1_html = work_dir / "review_v1.html"
    review_v1_json.write_text(json.dumps(review_v1, ensure_ascii=False), encoding="utf-8")
    r_rev = _run_py(RENDER_SCRIPT, "--input", str(review_v1_json), "--output", str(review_v1_html))
    assert r_rev.returncode == 0, r_rev.stderr

    # Build matching transcripts V1 HTML (include a long 210s segment & a 177.5s segment to test truncation rule)
    tr_v1_data = {
        "package_id": "pkg-tr-srv",
        "draft_id": "draft_v1",
        "draft_content_hash": draft_hash_v1,
        "version_label": "V1",
        "title": "联调片",
        "view_hash": "d" * 64,
        "sources": [
            {
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "display_name": "01_主采",
                "original_file": "/Users/alice/Movies/A机/C0011.MP4",
                "duration_sec": 260.0,
            }
        ],
        "paragraphs": [
            {
                "paragraph_id": "para_a",
                "display_number": "P001",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_主采",
                "speaker": "张三",
                "text": "短句试听。\n接近上限但不截断正文。\n超长需要截断。",
                "segments": [
                    {"segment_id": "seg_short", "start_sec": 1.0, "end_sec": 3.0, "text": "短句试听。"},
                    {"segment_id": "seg_pad_only", "start_sec": 10.0, "end_sec": 187.5, "text": "接近上限但不截断正文。"},
                    {"segment_id": "seg_long", "start_sec": 10.0, "end_sec": 210.0, "text": "超长需要截断。"},
                ],
            }
        ],
    }
    tr_v1_json = work_dir / "tr_v1.json"
    tr_v1_html = work_dir / "tr_v1.html"
    tr_v1_json.write_text(json.dumps(tr_v1_data, ensure_ascii=False), encoding="utf-8")
    r_tr = _run_py(RENDER_TRANSCRIPTS_SCRIPT, "--input", str(tr_v1_json), "--output", str(tr_v1_html))
    assert r_tr.returncode == 0, r_tr.stderr

    # Mismatched transcripts coupling must fail fast
    bad_tr = copy.deepcopy(tr_v1_data)
    bad_tr["draft_content_hash"] = draft_hash_v2
    bad_tr_json = work_dir / "tr_bad.json"
    bad_tr_html = work_dir / "tr_bad.html"
    bad_tr_json.write_text(json.dumps(bad_tr, ensure_ascii=False), encoding="utf-8")
    assert _run_py(RENDER_TRANSCRIPTS_SCRIPT, "--input", str(bad_tr_json), "--output", str(bad_tr_html)).returncode == 0
    with pytest.raises(ValueError, match="draft_content_hash"):
        serve_mod._validate_transcripts_coupling(
            serve_mod.extract_metadata_from_html(review_v1_html),
            bad_tr_html.read_bytes(),
            str(bad_tr_html),
        )
    # Asymmetric coupling check: unbound transcripts missing draft_content_hash/draft_id MUST be rejected by bound review HTML
    unbound_tr = copy.deepcopy(tr_v1_data)
    unbound_tr.pop("draft_id", None)
    unbound_tr.pop("draft_content_hash", None)
    unbound_tr_json = work_dir / "tr_unbound.json"
    unbound_tr_html = work_dir / "tr_unbound.html"
    unbound_tr_json.write_text(json.dumps(unbound_tr, ensure_ascii=False), encoding="utf-8")
    assert _run_py(RENDER_TRANSCRIPTS_SCRIPT, "--input", str(unbound_tr_json), "--output", str(unbound_tr_html)).returncode == 0
    with pytest.raises(ValueError, match="draft_content_hash|draft_id"):
        serve_mod._validate_transcripts_coupling(
            serve_mod.extract_metadata_from_html(review_v1_html),
            unbound_tr_html.read_bytes(),
            str(unbound_tr_html),
        )

    # Create a tiny synthetic WAV file in an isolated source_media folder if ffmpeg is available
    ffmpeg_bin = serve_mod._discover_ffmpeg()
    media_dir = tmp_path / "source_media"
    media_dir.mkdir()
    media_map_path = work_dir / "media_map.json"
    media_wav = media_dir / "sample_src.wav"
    if ffmpeg_bin:
        ff = subprocess.run(
            [ffmpeg_bin, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-ar", "16000", "-ac", "1", str(media_wav)],
            capture_output=True,
            check=False,
        )
        assert ff.returncode == 0
        media_map_path.write_text(json.dumps({"src_01": str(media_wav)}), encoding="utf-8")

    # Unit-verify accurate truncation rule on AudioClipManager directly (clip_end < core_end)
    if media_wav.is_file():
        src_cat, _ = serve_mod._load_media_sources(None, media_map_path)
        tr_idx = serve_mod._build_transcript_audio_index(
            serve_mod._extract_embedded_data_from_bytes(tr_v1_html.read_bytes()),
            src_cat,
        )
        # Verify seg_pad_only (10.0..187.5 -> clip_start=8.0, clip_end=188.0 >= 187.5): truncated MUST be False!
        mgr = serve_mod.AudioClipManager(
            allowlist={},
            ffmpeg_path=ffmpeg_bin,
            cache_dir=tmp_path / "acache" / "pkg",
            session_cache_dir=tmp_path / "acache",
            snapshot_sha12="rev123456789",
            package_id="pkg-tr-srv",
            transcript_audio_index=tr_idx,
            transcripts_sha12="trs123456789",
        )
        # Monkeypatch _get_clip_for_info to inspect exact computed info without transcoding 210s audio
        captured: list[dict[str, Any]] = []
        def _fake_extract(*, cache_id, sha_namespace, info):
            captured.append(dict(info))
            return media_wav, "audio/wav", info, None
        mgr._get_clip_for_info = _fake_extract  # type: ignore[method-assign]
        _, _, info_pad, err_pad = mgr.get_transcript_clip("src_01", "seg_pad_only", "seg_pad_only")
        assert err_pad is None and info_pad["truncated"] is False
        assert info_pad["core_end"] == 187.5 and info_pad["clip_end"] == 188.0
        _, _, info_long, err_long = mgr.get_transcript_clip("src_01", "seg_long", "seg_long")
        assert err_long is None and info_long["truncated"] is True
        assert info_long["core_end"] == 210.0 and info_long["clip_end"] == 188.0

    # Launch detached LAN session via CLI start/stop with isolated registry_dir
    reg_dir = tmp_path / "registry"
    sess_name = "test-tr-lan"
    start_args = [
        "start",
        "--session",
        sess_name,
        "--html",
        str(review_v1_html),
        "--transcripts-html",
        str(tr_v1_html),
        "--port",
        "0",
        "--lan",
        "--registry-dir",
        str(reg_dir),
    ]
    if media_wav.is_file():
        start_args.extend(["--media-map", str(media_map_path)])

    try:
        st = _run_py(SERVE_SCRIPT, *start_args)
        assert st.returncode == 0, st.stderr + st.stdout
        info = json.loads(st.stdout)
        assert info["ok"] is True
        assert info["transcripts_enabled"] is True
        tr_sha = info["transcripts_sha12"]
        rev_sha = info["snapshot_sha12"]
        assert tr_sha and rev_sha
        port = int(info["port"])
        auth_local = info["authorized_local_url"]
        token = auth_local.split("token=")[1]
        base = f"http://127.0.0.1:{port}"

        # 1. Unauthenticated /transcripts in LAN mode -> 403
        with pytest.raises(urllib.error.HTTPError) as exc_unauth:
            urllib.request.urlopen(f"{base}/transcripts")
        assert exc_unauth.value.code == 403

        # 2. Authenticate via /transcripts?token=... -> 200 + SameSite=Strict cookie
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with opener.open(f"{base}/transcripts?token={token}") as resp:
            assert resp.status == 200
            set_cookie = resp.headers.get("Set-Cookie") or ""
            assert "SameSite=Strict" in set_cookie and "Path=/" in set_cookie
            assert resp.headers.get("X-Roughcut-Snapshot-Sha") == tr_sha

        # 3. Subsequent /transcripts with valid package_id & v=review_sha works via cookie
        with opener.open(f"{base}/transcripts?package_id=pkg-tr-srv&v={rev_sha}") as resp:
            assert resp.status == 200

        # 4. Stale version query -> HTTP 409 HTML warning
        with pytest.raises(urllib.error.HTTPError) as exc_stale:
            opener.open(f"{base}/transcripts?package_id=pkg-tr-srv&v=deadbeef0000")
        assert exc_stale.value.code == 409
        stale_body = exc_stale.value.read().decode("utf-8")
        assert "当前台本已更新到新版本" in stale_body

        # 5. /download/transcripts strips token & absolute path
        with opener.open(f"{base}/download/transcripts") as resp:
            assert resp.status == 200
            dl_text = resp.read().decode("utf-8")
            assert token not in dl_text
            assert "/Users/alice" not in dl_text
            assert "A机/C0011.MP4" in dl_text

        # 6. /api/health reports transcripts_enabled & transcripts_sha12
        with opener.open(f"{base}/api/health") as resp:
            health = json.loads(resp.read().decode("utf-8"))
            assert health["transcripts_enabled"] is True
            assert health["transcripts_sha12"] == tr_sha
            if media_wav.is_file():
                assert health["transcripts_audio_enabled"] is True

        # 7. Real /api/audio?kind=transcript serves clip + headers
        if media_wav.is_file():
            audio_url = f"{base}/api/audio?kind=transcript&package_id=pkg-tr-srv&v={tr_sha}&src=src_01&seg_from=seg_short&seg_to=seg_short"
            with opener.open(audio_url) as resp:
                assert resp.status == 200
                assert float(resp.headers["X-Core-Start"]) == 1.0
                assert float(resp.headers["X-Core-End"]) == 3.0
                assert resp.headers.get("X-Audio-Truncated") is None
                assert len(resp.read()) > 100

        # 8. ReviewStateStore quoteRange passthrough via /api/state
        req_post = urllib.request.Request(
            f"{base}/api/state",
            data=json.dumps({
                "package_id": "pkg-tr-srv",
                "client_ops": {
                    "upsertComments": [{
                        "id": "c_qr_1",
                        "entryId": "S01-001",
                        "quote": "重复词",
                        "quoteRange": {"start": 5, "end": 8, "occurrence": 1},
                        "text": "把第二处换掉",
                        "baseRev": 0,
                    }]
                }
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": base},
            method="POST",
        )
        with opener.open(req_post) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            saved_c = body["state"]["comments"][0]
            assert saved_c["quoteRange"] == {"start": 5, "end": 8, "occurrence": 1}

        # 9. Version-safe hot-swap: new draft_content_hash WITHOUT --transcripts-html MUST disable /transcripts
        review_v2 = copy.deepcopy(review_v1)
        review_v2["draft_id"] = "draft_v2"
        review_v2["draft_content_hash"] = draft_hash_v2
        review_v2["version_label"] = "V2"
        review_v2_json = work_dir / "review_v2.json"
        review_v2_html = work_dir / "review_v2.html"
        review_v2_json.write_text(json.dumps(review_v2, ensure_ascii=False), encoding="utf-8")
        assert _run_py(RENDER_SCRIPT, "--input", str(review_v2_json), "--output", str(review_v2_html)).returncode == 0

        hs = _run_py(
            SERVE_SCRIPT,
            "start",
            "--session",
            sess_name,
            "--html",
            str(review_v2_html),
            "--registry-dir",
            str(reg_dir),
        )
        assert hs.returncode == 0, hs.stderr + hs.stdout
        hs_info = json.loads(hs.stdout)
        assert hs_info["transcripts_enabled"] is False
        hs_base = f"http://127.0.0.1:{hs_info['port']}"
        with pytest.raises(urllib.error.HTTPError) as exc_404:
            opener.open(f"{hs_base}/transcripts")
        assert exc_404.value.code == 404
        # Old Taiben tab link with old v= still returns clear 409 warning!
        with pytest.raises(urllib.error.HTTPError) as exc_409_hs:
            opener.open(f"{hs_base}/transcripts?package_id=pkg-tr-srv&v={rev_sha}")
        assert exc_409_hs.value.code == 409
        # Old Taiben/transcripts tab download link with old v= MUST ALSO return HTTP 409 (never silently download V2!)
        with pytest.raises(urllib.error.HTTPError) as exc_409_dl:
            opener.open(f"{hs_base}/download/transcripts?package_id=pkg-tr-srv&v={tr_sha}")
        assert exc_409_dl.value.code == 409
        with pytest.raises(urllib.error.HTTPError) as exc_409_dl_rev:
            opener.open(f"{hs_base}/download/html?package_id=pkg-tr-srv&v={rev_sha}")
        assert exc_409_dl_rev.value.code == 409
    finally:
        _run_py(SERVE_SCRIPT, "stop", "--session", sess_name, "--registry-dir", str(reg_dir))


def test_review_app_js_order_b_local_preview_and_quote_range() -> None:
    """Verify Order B (paste first -> drag script -> pure local preview with ZERO premature POST
    -> collapse rollback -> x dismiss anti-resurrection -> commit via #fbQuote / click note)
    and repeated-phrase quoteRange disambiguation in Markdown export."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    probe = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');

function createHarness() {
  const docListeners = {};
  const winListeners = {};
  const elements = new Map();
  let activeElement = null;
  let selection = { rangeCount: 0, toString: () => '', removeAllRanges: () => {} };
  let postCount = 0;
  let lastPostedBody = null;
  let lastMdCopied = '';

  function makeEl(id, extra = {}) {
    const listeners = {};
    const cls = new Set();
    const el = {
      id,
      value: '',
      innerHTML: '',
      textContent: '',
      style: {},
      dataset: {},
      offsetWidth: 160,
      offsetHeight: 30,
      classList: {
        add: (...a) => a.forEach(x => cls.add(x)),
        remove: (...a) => a.forEach(x => cls.delete(x)),
        toggle: (x, f) => { if (f === undefined ? !cls.has(x) : f) cls.add(x); else cls.delete(x); },
        contains: x => cls.has(x),
      },
      addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
      dispatch: (ev, eObj = {}) => { for (const fn of (listeners[ev] || [])) fn(eObj); },
      click: () => el.dispatch('click', { target: el, preventDefault() {}, stopPropagation() {} }),
      focus: () => { activeElement = el; },
      blur: () => { if (activeElement === el) activeElement = null; },
      contains: () => false,
      querySelector: () => null,
      querySelectorAll: () => [],
      ...extra,
    };
    return el;
  }

  for (const id of [
    'headerMode', 'headerTitle', 'headerVersion', 'hmetaSummary', 'hmeta', 'saveText',
    'filterNoteLabel', 'copyMd', 'exportMd', 'exportJson', 'importBtn', 'fbQuote', 'fbPlay', 'fbSep',
    'briefSummaryText', 'briefBody', 'pageFooter', 'chapters', 'cntNote', 'cntCheck', 'navFoot',
    'script', 'asideBody', 'floatBar', 'toast', 'toastText', 'toastUndo', 'q', 'qClear', 'qStat',
    'qStatText', 'qReset', 'seg', 'menu', 'menuBtn', 'conflictBanner', 'conflictText',
    'legacyDraftBanner', 'legacyDraftList', 'main', 'openTranscripts', 'downloadHtmlLink', 'downloadTranscriptsLink',
  ]) {
    elements.set(id, makeEl(id));
  }

  // Track dynamic preview element injected into asideBody for Order B verification
  let previewHtml = '';
  const asideBody = elements.get('asideBody');
  asideBody.querySelectorAll = sel => {
    if (sel === '[data-preview-quote]') {
      return previewHtml ? [{ remove: () => { previewHtml = ''; } }] : [];
    }
    if (sel === '.note[data-note]') {
      const m = asideBody.innerHTML.match(/data-note="([^"]+)"/);
      if (!m) return [];
      const cid = m[1];
      return [{
        dataset: { note: cid },
        querySelector: () => null,
        insertAdjacentHTML: (_pos, h) => { previewHtml = h; },
      }];
    }
    return [];
  };
  asideBody.querySelector = () => null;

  const doc = {
    get activeElement() { return activeElement; },
    getElementById: id => elements.get(id) || null,
    querySelector: sel => (sel === 'meta[name="roughcut-snapshot-sha"]' ? { getAttribute: () => 'sha123456789' } : null),
    querySelectorAll: () => [],
    addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
    dispatch: (ev, eObj = {}) => { for (const fn of (docListeners[ev] || [])) fn(eObj); },
    body: { appendChild() {} },
  };
  const storage = new Map();
  const localStorage = {
    getItem: k => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: k => storage.delete(k),
  };

  const DATA = {
    package_id: 'pkg-orderb',
    title: 'OrderB测试',
    version: 'V1',
    sections: [{ id: '01', title: '第一章', exactSeconds: 10 }],
    entries: [
      {
        id: 'S01-001', chapter: '01', type: '同期声', source: '01_主采', source_id: 'src_01',
        stamp: '00:01–00:08', startSeconds: 1, endSeconds: 8, exactSeconds: 7,
        text: '对，我觉得对，确实如此。',
        turns: [{ speaker: '张三', text: '对，我觉得对，确实如此。' }],
        audioSegments: [{ text: '对，我觉得对，确实如此。', startSeconds: 1, endSeconds: 8 }],
      },
    ],
  };

  const fetchMock = async (url, opts = {}) => {
    if (url === '/api/health') {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true, mode: 'local', package_id: 'pkg-orderb',
          snapshot_sha123: 'sha123456789', snapshot_sha12: 'sha123456789',
          audio_enabled: true, transcripts_enabled: true,
        }),
      };
    }
    if (url === '/api/state' && (!opts.method || opts.method === 'GET')) {
      return {
        ok: true, status: 200,
        json: async () => ({ package_id: 'pkg-orderb', state_revision: 1, comments: [], drafts: {}, deletedIds: [], draftClearedRev: {} }),
      };
    }
    if (url === '/api/state' && opts.method === 'POST') {
      postCount += 1;
      lastPostedBody = JSON.parse(opts.body);
      const up = (lastPostedBody.client_ops && lastPostedBody.client_ops.upsertComments) || [];
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          state_revision: 1 + postCount,
          conflicts: [],
          state: {
            package_id: 'pkg-orderb',
            state_revision: 1 + postCount,
            comments: up.map(c => ({ ...c, rev: 1 + postCount })),
            drafts: {},
            deletedIds: [],
            draftClearedRev: {},
          },
        }),
      };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  const navigator = {
    clipboard: { writeText: async txt => { lastMdCopied = txt; } },
  };
  const win = {
    self: null, top: null, innerWidth: 1280, innerHeight: 800,
    location: { protocol: 'http:', href: 'http://127.0.0.1:8765/' },
    addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  };
  win.self = win; win.top = win;
  const ctx = vm.createContext({
    window: win, document: doc, location: win.location, localStorage, navigator,
    fetch: fetchMock, DATA, URLSearchParams,
    getSelection: () => selection,
    innerWidth: 1280, innerHeight: 800,
    setTimeout: fn => { fn(); return 1; },
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    requestAnimationFrame: fn => { fn(); return 1; },
    Audio: function() { this.addEventListener = () => {}; this.pause = () => {}; this.play = () => Promise.resolve(); this.load = () => {}; this.dataset = {}; },
    console,
  });
  vm.runInContext(appSrc, ctx);
  return {
    elements, doc,
    setSelection: s => { selection = s; },
    getPreviewHtml: () => previewHtml,
    getPostCount: () => postCount,
    getLastPostedBody: () => lastPostedBody,
    getLastMdCopied: () => lastMdCopied,
  };
}

function makeCardRange(id) {
  const card = { nodeType: 1, dataset: { id }, closest: sel => (sel.includes('.entry-card') ? card : null) };
  const seg = { nodeType: 1, dataset: { segIdx: '0' }, closest: sel => (sel.includes('data-seg-idx') ? seg : (sel.includes('.turn-txt') || sel.includes('.p-text') ? seg : card.closest(sel))) };
  const txt = { nodeType: 3, parentElement: seg };
  return {
    collapsed: false, startContainer: txt, endContainer: txt,
    getBoundingClientRect: () => ({ left: 100, top: 180, width: 90, height: 20 }),
  };
}

(async () => {
  const h = createHarness();
  const flush = () => new Promise(r => setImmediate(r));
  await flush();

  // Verify transcripts top link & versioned download links became visible when health.transcripts_enabled === true
  if (h.elements.get('openTranscripts').style.display !== '') {
    throw new Error('openTranscripts should be visible when transcripts_enabled=true');
  }
  const dlTrHref = h.elements.get('downloadTranscriptsLink').href || '';
  if (!dlTrHref.includes('package_id=pkg-orderb') || !dlTrHref.includes('v=sha123456789')) {
    throw new Error('downloadTranscriptsLink must carry version params: ' + dlTrHref);
  }

  // Select card 1
  h.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '.entry-card' ? { dataset: { id: 'S01-001' } } : null) },
    shiftKey: false,
  });

  // Step 4 (Order B): Paste transcript citation into #newText -> creates note n1
  const fakeNewTa = {
    id: 'newText',
    value: '【引用同期声｜01_主采｜00:10.0–00:14.0｜张三】（定位：p=para_03｜src=src_01｜tv=tv_01｜seg=seg_03）「第三段未采用。」把划的这段换成我粘贴的这段',
    dataset: {},
    style: {},
    removeAttribute() {},
  };
  h.elements.get('asideBody').dispatch('input', { target: fakeNewTa });
  await flush();
  // Simulate focusout when moving pointer to #script
  const firstNoteId = h.getLastPostedBody().client_ops.upsertComments[0].id;
  h.elements.get('asideBody').dispatch('focusout', { target: { dataset: { edit: firstNoteId } } });
  await flush();
  const postsBeforeDrag = h.getPostCount();

  // Drag script phrase on S01-001 -> MUST show pure local preview, ZERO extra POST!
  const rng = makeCardRange('S01-001');
  h.setSelection({ rangeCount: 1, toString: () => '我觉得对', removeAllRanges: () => {}, getRangeAt: () => rng });
  h.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  await flush();
  if (!h.getPreviewHtml().includes('我觉得对')) {
    throw new Error('Order B local preview did not render inside pasted note');
  }
  if (h.getPostCount() !== postsBeforeDrag) {
    throw new Error('Order B drag triggered premature POST! Expected ' + postsBeforeDrag + ', got ' + h.getPostCount());
  }

  // Collapse selection outside #aside -> preview disappears with ZERO POST!
  h.doc.dispatch('mousedown', { target: {} });
  h.setSelection({ rangeCount: 0, toString: () => '', removeAllRanges: () => {} });
  h.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  await flush();
  if (h.getPreviewHtml() !== '') {
    throw new Error('Collapsing selection outside #aside must clear Order B preview');
  }
  if (h.getPostCount() !== postsBeforeDrag) {
    throw new Error('Collapsing Order B preview must not POST');
  }

  // Re-drag and click preview × -> dismisses AND blocks resurrection of same selection
  h.setSelection({ rangeCount: 1, toString: () => '我觉得对', removeAllRanges: () => {}, getRangeAt: () => rng });
  h.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (!h.getPreviewHtml().includes('我觉得对')) throw new Error('Re-drag preview failed');
  h.elements.get('asideBody').dispatch('click', { target: { dataset: { previewQx: firstNoteId } } });
  if (h.getPreviewHtml() !== '') throw new Error('Preview × did not clear preview');
  h.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (h.getPreviewHtml() !== '') throw new Error('Same selection resurrected after clicking preview ×');

  // Drag different phrase -> click #fbQuote -> COMMITS into SAME note firstNoteId (1 note total, NOT 2!)
  h.setSelection({ rangeCount: 1, toString: () => '确实如此', removeAllRanges: () => {}, getRangeAt: () => rng });
  h.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  if (!h.getPreviewHtml().includes('确实如此')) throw new Error('Second phrase preview failed');
  h.elements.get('fbQuote').click();
  await flush();
  if (h.getPostCount() <= postsBeforeDrag) throw new Error('#fbQuote commit did not persist Order B quote');
  const committed = h.getLastPostedBody().client_ops.upsertComments;
  if (committed.length !== 1 || committed[0].id !== firstNoteId || committed[0].quote !== '确实如此') {
    throw new Error('Order B commit did not attach quote to same note: ' + JSON.stringify(committed));
  }
  if (!committed[0].text.includes('【引用同期声')) {
    throw new Error('Order B commit lost pasted transcript text');
  }

  // Also test clicking back into pasted note ([data-open]) commits Order B preview
  h.elements.get('asideBody').dispatch('click', { target: { dataset: { clearQuote: firstNoteId } } });
  await flush();
  h.elements.get('asideBody').dispatch('focusout', { target: { dataset: { edit: firstNoteId } } });
  await flush();
  const postsAfterFocusout = h.getPostCount();
  h.setSelection({ rangeCount: 1, toString: () => '我觉得对', removeAllRanges: () => {}, getRangeAt: () => rng });
  h.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  await flush();
  if (!h.getPreviewHtml().includes('我觉得对')) throw new Error('Order B preview after clear-quote failed');
  if (h.getPostCount() !== postsAfterFocusout) throw new Error('Order B preview after clear-quote must not POST prematurely');
  h.elements.get('asideBody').dispatch('click', {
    target: { closest: sel => (sel.includes('data-open') ? { dataset: { open: firstNoteId } } : null) },
  });
  await flush();
  if (h.getPostCount() <= postsAfterFocusout) throw new Error('Clicking [data-open] did not commit Order B preview');
  const committedByOpen = h.getLastPostedBody().client_ops.upsertComments;
  if (committedByOpen[0].id !== firstNoteId || committedByOpen[0].quote !== '我觉得对') {
    throw new Error('Clicking [data-open] committed wrong quote: ' + JSON.stringify(committedByOpen));
  }

  // Long selection >140 chars MUST NOT be silently truncated to 140 chars!
  h.elements.get('asideBody').dispatch('click', { target: { dataset: { clearQuote: firstNoteId } } });
  await flush();
  h.elements.get('asideBody').dispatch('focusout', { target: { dataset: { edit: firstNoteId } } });
  await flush();
  const longText = '这是一段超过一百四十个字符的完整同期声选中片段，用来验证不会在预览或确认提交时被静默截断为前缀。'.repeat(4);
  if (longText.length <= 140) throw new Error('Test fixture must exceed 140 chars');
  h.setSelection({ rangeCount: 1, toString: () => longText, removeAllRanges: () => {}, getRangeAt: () => rng });
  h.doc.dispatch('mouseup', { target: {}, shiftKey: false });
  await flush();
  h.elements.get('fbQuote').click();
  await flush();
  const committedLong = h.getLastPostedBody().client_ops.upsertComments;
  if (committedLong[0].quote !== longText) {
    throw new Error('Long selection (>140 chars) was silently truncated! len=' + committedLong[0].quote.length);
  }

  console.log('ORDER_B_VM_OK');
})().catch(err => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "ORDER_B_VM_OK"


def test_editorial_workflow_v2_contracts_and_strict_model_neutrality() -> None:
    """Verify Branch 1 Deliverables 1-5 across all public skills with zero model/vendor names."""
    skills_root = ROOT / "agent-skill" / "skills"
    strict_model_re = re.compile(
        r"\b(?:GPT-[0-9]|Gemini|Claude|OpenAI|Anthropic|Google|Codex|Carbon|Neon|Sol|Opus)\b",
        re.IGNORECASE,
    )
    # Audit every Markdown skill/reference file in agent-skill/ (excluding tool-contract.md which is Core-synced)
    for md_path in sorted(skills_root.rglob("*.md")):
        if md_path.name == "tool-contract.md":
            continue
        text = md_path.read_text(encoding="utf-8")
        assert not strict_model_re.search(text), f"Hardcoded model/vendor term leaked in {md_path}"
        assert not PRIVATE_OR_MODEL_RE.search(text), f"Private path or vendor marker leaked in {md_path}"

    # Deliverable 1: Emotion/atmosphere-first perception, pre-placed frame check, full relative path disambiguation
    perception = (SKILL_DIR / "references" / "scene-perception.md").read_text(encoding="utf-8")
    for phrase in (
        "主观情绪与现场氛围主标签",
        "客观音频能量（dB）",
        "低音量哽咽",
        "后拍现场素材前置",
        "完整相对目录＋文件名",
    ):
        assert phrase in perception, f"Missing Deliverable 1 phrase in scene-perception.md: {phrase}"

    # Deliverable 2: Narration trigger calibration (never auto-trigger by topic complexity)
    create_md = (skills_root / "create-roughcut" / "SKILL.md").read_text(encoding="utf-8")
    editorial = (SKILL_DIR / "references" / "editorial-principles.md").read_text(encoding="utf-8")
    checklist = (SKILL_DIR / "references" / "review-checklist.md").read_text(encoding="utf-8")
    script_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    for label, text in (
        ("create-roughcut", create_md),
        ("editorial-principles", editorial),
        ("script-roughcut", script_md),
    ):
        for phrase in (
            "严禁按题材复杂度自动触发微解说",
            "平实人话",
            "反俯视",
            "锁准下段主语",
            "与导视",
            "导演授权依据",
        ):
            assert phrase in text, f"Missing Deliverable 2 phrase in {label}: {phrase}"
    assert "导演授权依据" in checklist

    # Deliverable 3: Exactly 2 universal editorial hard gates + 5 non-blocking lightweight reminders + dual-ledger duration
    for phrase in (
        "仅保留 2 条高泛用组稿硬门禁",
        "陌生观众因果连读",
        "不得只留结果砍掉前因",
        "替受访者",
        "拐杖字幕卡",
        "采访与有声现场节奏平衡",
        "60s",
        "4s",
        "全时间线总账",
        "不重复扣减",
        "轻量编导提示（非阻塞提醒",
        "同空间多事件视觉转场",
        "公开荣誉",
        "情绪蒙太奇",
        "公共传播观感争议",
        "终剪精剪备选包",
    ):
        assert phrase in editorial, f"Missing Deliverable 3 phrase in editorial-principles.md: {phrase}"
    revise_md = (skills_root / "revise-roughcut" / "SKILL.md").read_text(encoding="utf-8")
    assert "陌生观众因果连读" in revise_md and "采访与有声现场节奏平衡" in revise_md

    # Deliverable 4: Three-channel supplement alignment protocol (never hardcoded as family-photo-only list)
    for phrase in (
        "三渠道补料对齐协议",
        "主人公/受访方提供",
        "公开报道或官方影像引用",
        "AI 生成意境画面辅助叙事",
        "《待补素材清单》",
        "粗剪期现有实拍兜底画",
    ):
        assert phrase in editorial, f"Missing Deliverable 4 phrase in editorial-principles.md: {phrase}"
    assert "三渠道补料对齐协议" in script_md and "《待补素材清单》" in script_md
    assert "三渠道补料对齐协议" in create_md and "《待补素材清单》" in create_md

    # Deliverable 5: Decoupled review checklist reinforcement (no veto escalation, zero model hardcoding)
    for phrase in (
        "绝对模型中立、绝不升格一票否决",
        "跳接挖空前情导致严重答非所问",
        "半截残词未收口",
        "现场忘词反问场外或场外乱麻直出",
        "拍摄时序/昼夜/背景人物穿帮",
        "变相留存",
        "精剪再压",
        "全时间线总账",
    ):
        assert phrase in checklist, f"Missing Deliverable 5 phrase in review-checklist.md: {phrase}"


def test_taiben_av_mode_badges_rhythm_summary_and_exact_ticks_passthrough(tmp_path: Path) -> None:
    """Verify Deliverable 6: avMode badges, rhythm summary, full_timeline_seconds, exact start_ticks/end_ticks
    passthrough across render_review_page.py, serve_review.py, render_transcripts_page.py, and review_app.js."""
    ren_mod = _load_module("render_review_v2_test", RENDER_SCRIPT)
    srv_mod = _load_module("serve_review_v2_test", SERVE_SCRIPT)
    tr_mod = _load_module("render_transcripts_v2_test", RENDER_TRANSCRIPTS_SCRIPT)

    # 1. --schema example itself passes strict binding validation cleanly
    schema_norm = ren_mod.normalize_and_validate(copy.deepcopy(ren_mod.SCHEMA_EXAMPLE), require_roughcut_binding=True)
    assert schema_norm["full_timeline_seconds"] == 648.0
    assert schema_norm["entries"][0]["avMode"] == "有声气口"
    assert schema_norm["entries"][1]["avMode"] == "现场实拍"
    assert schema_norm["entries"][1]["start_ticks"] == 1_488_000
    assert schema_norm["entries"][1]["end_ticks"] == 2_184_000

    # 2. Word-trimmed start_ticks/end_ticks win over stale untrimmed startSeconds/endSeconds and coarse stamp!
    trimmed_data = _sample_review_data(package_id="pkg-ticks-av", draft_id="draft_ticks_01", version_label="V2")
    trimmed_data["full_timeline_seconds"] = 24.5
    trimmed_data["sections"] = [{"id": "01", "title": "第一章｜节奏测试", "desc": "声画与精确剪点"}]
    trimmed_data["entries"] = [
        {
            "id": "S01-001",
            "chapter": "01",
            "subId": "1.1",
            "subTitle": "1.1 呼吸起势",
            "type": "画面",
            "av_mode": "breath",  # snake_case + alias -> normalized to 有声气口
            "exactSeconds": 4.5,
            "text": "推门进场自然声效气口 4.5s。",
        },
        {
            "id": "S01-002",
            "chapter": "01",
            "subId": "1.1",
            "subTitle": "1.1 呼吸起势",
            "type": "同期声",
            "avMode": "live",  # alias -> 现场实拍
            "draftBlockId": "blk_live_trim",
            "source_id": "src_01",
            "turns": [{"speaker": "主人公", "text": "其实我觉得应该坚持下去。"}],
            "source": "01_现场",
            "stamp": "00:10.00–00:20.00",  # coarse untrimmed segment stamp!
            "startSeconds": 10.0,  # stale untrimmed startSeconds!
            "endSeconds": 20.0,    # stale untrimmed endSeconds!
            "start_ticks": 1_500_000,  # 12.500s exact word-trimmed in-point
            "end_ticks": 2_100_000,    # 17.500s exact word-trimmed out-point
            "audioSegments": [
                {
                    "start_ticks": 1_500_000,
                    "end_ticks": 1_800_000,
                    "text": "其实我觉得",
                },
                {
                    "start_ticks": 1_800_000,
                    "end_ticks": 2_100_000,
                    "text": "应该坚持下去。",
                },
            ],
        },
        {
            "id": "S01-003",
            "chapter": "01",
            "subId": "1.2",
            "subTitle": "1.2 画外音与采访",
            "type": "同期声",
            "avMode": "画外音",
            "draftBlockId": "blk_vo_refs",
            "source_id": "src_01",
            "turns": [{"speaker": "主人公", "text": "后来我们换了方法。"}],
            "source": "01_现场",
            "stamp": "00:20.00–00:30.00",
            "refs": [
                {"source_id": "src_01", "segment_id": "seg_2", "start_ticks": 2_640_000, "end_ticks": 3_240_000},
            ],
        },
        {
            "id": "S01-004",
            "chapter": "01",
            "subId": "1.2",
            "subTitle": "1.2 画外音与采访",
            "type": "同期声",
            "avMode": "坐姿采访",
            "draftBlockId": "blk_iv_aseg",
            "source_id": "src_01",
            "turns": [{"speaker": "受访者", "text": "那一年很关键。"}],
            "source": "02_采访",
            "stamp": "00:30.00–00:45.00",
            "startSeconds": 30.0,
            "endSeconds": 45.0,
            "audioSegments": [
                {"start_ticks": 3_960_000, "end_ticks": 4_560_000, "text": "那一年很关键。"},
            ],
        },
    ]

    in_json = tmp_path / "trimmed.json"
    out_html = tmp_path / "trimmed.html"
    in_json.write_text(json.dumps(trimmed_data, ensure_ascii=False), encoding="utf-8")
    res = _run_py(RENDER_SCRIPT, "--input", str(in_json), "--output", str(out_html), "--require-roughcut-binding")
    assert res.returncode == 0, res.stderr
    summary = json.loads(res.stdout)
    assert summary["full_timeline_seconds"] == 24.5
    assert summary["av_mode_counts"] == {"有声气口": 1, "现场实拍": 1, "画外音": 1, "坐姿采访": 1}
    # 5.0s + 5.0s + 5.0s auto-derived from exact ticks on the 3 voice entries!
    assert summary["exact_total_seconds"] == 15.0

    embedded = srv_mod._extract_embedded_data_from_bytes(out_html.read_bytes(), str(out_html))
    e0, e1, e2, e3 = embedded["entries"]
    assert e0["avMode"] == "有声气口" and "av_mode" not in e0
    assert e1["avMode"] == "现场实拍"
    assert e1["start_ticks"] == 1_500_000 and e1["end_ticks"] == 2_100_000
    assert e1["startSeconds"] == 12.5 and e1["endSeconds"] == 17.5 and e1["exactSeconds"] == 5.0
    assert e1["audioSegments"][0]["start_ticks"] == 1_500_000 and e1["audioSegments"][0]["endSeconds"] == 15.0
    # refs[] propagated exact ticks (22.0s .. 27.0s) over coarse stamp (20..30)
    assert e2["start_ticks"] == 2_640_000 and e2["end_ticks"] == 3_240_000
    assert e2["startSeconds"] == 22.0 and e2["endSeconds"] == 27.0
    # audioSegments[] ticks propagated (33.0s .. 38.0s) over stale startSeconds/endSeconds (30..45)
    assert e3["start_ticks"] == 3_960_000 and e3["end_ticks"] == 4_560_000
    assert e3["startSeconds"] == 33.0 and e3["endSeconds"] == 38.0

    # 3. Fail-closed validation for malformed ticks / avMode / full_timeline_seconds
    for bad_mut in (
        lambda d: d["entries"][1].pop("end_ticks"),
        lambda d: d["entries"][1].update({"start_ticks": True}),
        lambda d: d["entries"][1].update({"start_ticks": 2_200_000, "end_ticks": 2_100_000}),
        lambda d: d["entries"][1].update({"startTicks": 1_000_000}),
        lambda d: d["entries"][0].update({"avMode": "现场实拍", "av_mode": "坐姿采访"}),
        lambda d: d["entries"][0].update({"avMode": ["bad"]}),
        lambda d: d.update({"full_timeline_seconds": -1}),
    ):
        bad_doc = copy.deepcopy(trimmed_data)
        bad_mut(bad_doc)
        with pytest.raises(ValueError):
            ren_mod.normalize_and_validate(bad_doc, require_roughcut_binding=True)

    # 4. Backward compatibility: legacy review_data without avMode / ticks / full_timeline_seconds
    legacy_data = _sample_review_data(package_id="pkg-legacy-compat", draft_id="draft_leg", version_label="V1")
    leg_in = tmp_path / "leg.json"
    leg_out = tmp_path / "leg.html"
    leg_in.write_text(json.dumps(legacy_data, ensure_ascii=False), encoding="utf-8")
    leg_res = _run_py(RENDER_SCRIPT, "--input", str(leg_in), "--output", str(leg_out), "--require-roughcut-binding")
    assert leg_res.returncode == 0, leg_res.stderr
    leg_sum = json.loads(leg_res.stdout)
    assert "av_mode_counts" not in leg_sum
    assert "full_timeline_seconds" not in leg_sum
    leg_emb = srv_mod._extract_embedded_data_from_bytes(leg_out.read_bytes(), str(leg_out))
    assert "avMode" not in leg_emb["entries"][0]

    # 5. serve_review.py _entry_core_seconds, Core playback_groups contiguity, & physical exact vs padded audio slicing
    fake_media = tmp_path / "src01.wav"
    fake_media.write_bytes(b"RIFF")
    src_cat = {"by_source_id": {"src_01": {"media_path": fake_media, "is_copied": False, "project_root": None}}, "by_display_name": {}, "by_basename": {}}
    # Multi-ref card with an unmerged >0.5s cut gap MUST fail-closed (never play back cut-out gap)
    gap_refs_entry = {
        "id": "E_MULTI_GAP",
        "chapter": "01",
        "type": "同期声",
        "draftBlockId": "blk_gap",
        "source_id": "src_01",
        "text": "前句后句",
        "stamp": "00:04.00–00:11.00",
        "startSeconds": 4.0,
        "endSeconds": 11.0,
        "refs": [
            {"source_id": "src_01", "segment_id": "seg_a", "start_ticks": 480_000, "end_ticks": 720_000},   # 4.0..6.0
            {"source_id": "src_01", "segment_id": "seg_b", "start_ticks": 1_020_000, "end_ticks": 1_320_000},  # 8.5..11.0 (2.5s cut gap!)
        ],
    }
    # Multi-ref card explicitly merged by Core continuous_ranges IS one continuous playback clip
    merged_refs_entry = {
        "id": "E_MULTI_MERGED",
        "chapter": "01",
        "type": "同期声",
        "draftBlockId": "blk_merged",
        "source_id": "src_01",
        "text": "连续合并句",
        "refs": [
            {"source_id": "src_01", "segment_id": "seg_c", "start_ticks": 480_000, "end_ticks": 600_000},  # 4.0..5.0
            {"source_id": "src_01", "segment_id": "seg_d", "start_ticks": 648_000, "end_ticks": 780_000},  # 5.4..6.5 (0.4s merged by Core)
        ],
        "continuous_ranges": [
            {"first_ref": 0, "ref_count": 2, "start_ticks": 480_000, "end_ticks": 780_000},
        ],
    }
    # Tick-bearing audioSegments with an unmerged cut gap (no card ticks, no continuous_ranges) MUST also fail-closed
    gap_aseg_entry = {
        "id": "E_ASEG_GAP",
        "chapter": "01",
        "type": "同期声",
        "draftBlockId": "blk_aseg_gap",
        "source_id": "src_01",
        "text": "拆段句",
        "stamp": "00:01.00–00:09.00",
        "audioSegments": [
            {"start_ticks": 120_000, "end_ticks": 360_000, "text": "拆"},   # 1.0..3.0
            {"start_ticks": 720_000, "end_ticks": 1_080_000, "text": "段句"},  # 6.0..9.0 (3.0s cut gap!)
        ],
    }
    contiguity_doc = _sample_review_data(package_id="pkg-contig", draft_id="draft_contig", version_label="V2")
    contiguity_doc["entries"] = [copy.deepcopy(gap_refs_entry), copy.deepcopy(merged_refs_entry), copy.deepcopy(gap_aseg_entry)]
    norm_contig = ren_mod.normalize_and_validate(contiguity_doc, require_roughcut_binding=True)
    ne_gap, ne_merged, ne_aseg_gap = norm_contig["entries"]
    assert ne_gap["nonContiguousAudio"] is True
    assert "start_ticks" not in ne_gap and "end_ticks" not in ne_gap
    assert ne_gap["exactSeconds"] == 4.5  # 2.0s + 2.5s (excludes cut-out 2.5s middle gap!)
    assert ne_merged.get("nonContiguousAudio") is not True
    assert ne_merged["start_ticks"] == 480_000 and ne_merged["end_ticks"] == 780_000
    assert ne_merged["exactSeconds"] == 2.5
    assert ne_aseg_gap["nonContiguousAudio"] is True

    # Test raw un-normalized entries in serve_review.py directly (even when caller forgot nonContiguousAudio!)
    raw_conflict_data = {
        "entries": [
            {
                "id": "E_TICKS",
                "type": "同期声",
                "source_id": "src_01",
                "stamp": "00:10.00–00:20.00",
                "startSeconds": 10.0,
                "endSeconds": 20.0,
                "start_ticks": 1_500_000,
                "end_ticks": 2_100_000,
            },
            {
                "id": "E_PAD_BOUNDARY",
                "type": "同期声",
                "source_id": "src_01",
                "start_ticks": 1_200_000,   # 10.0s
                "end_ticks": 22_500_000,    # 187.5s -> clip [8.0..188.0], core_end 187.5 <= 188.0 -> NOT truncated!
            },
            copy.deepcopy(gap_refs_entry),
            copy.deepcopy(merged_refs_entry),
            copy.deepcopy(gap_aseg_entry),
        ]
    }
    allow = srv_mod._build_audio_allowlist(raw_conflict_data, src_cat)
    assert allow["E_TICKS"]["core_start"] == 12.5
    assert allow["E_TICKS"]["core_end"] == 17.5
    assert allow["E_TICKS"]["clip_start"] == 10.5
    assert allow["E_TICKS"]["clip_end"] == 19.5
    assert allow["E_TICKS"]["truncated"] is False
    assert allow["E_PAD_BOUNDARY"]["core_end"] == 187.5
    assert allow["E_PAD_BOUNDARY"]["clip_end"] == 188.0
    assert allow["E_PAD_BOUNDARY"]["truncated"] is False
    assert "E_MULTI_GAP" not in allow
    assert "E_ASEG_GAP" not in allow
    assert allow["E_MULTI_MERGED"]["core_start"] == 4.0 and allow["E_MULTI_MERGED"]["core_end"] == 6.5

    # Out-of-order raw refs[] MUST fail-closed (never fall through to coarse startSeconds/stamp)
    out_of_order_entry = {
        "id": "E_OUT_OF_ORDER",
        "type": "同期声",
        "source_id": "src_01",
        "startSeconds": 1.0,
        "endSeconds": 4.0,
        "refs": [
            {"source_id": "src_01", "start_ticks": 360_000, "end_ticks": 480_000},  # 3.0..4.0
            {"source_id": "src_01", "start_ticks": 120_000, "end_ticks": 240_000},  # 1.0..2.0 (reversed!)
        ],
    }
    assert srv_mod._entry_core_seconds(out_of_order_entry) is None

    # Verify AudioClipManager.get_exact_clip computes strict [core_start, core_end] with zero trailing buffer,
    # AND on real FFmpeg an ultra-short 30ms exact cut (4.000..4.030s) produces exact 30ms PCM (720 frames @ 24kHz), NOT 50ms!
    captured_exact: Dict[str, Any] = {}
    mgr_probe = srv_mod.AudioClipManager(
        allowlist=allow,
        ffmpeg_path="/usr/bin/ffmpeg",
        cache_dir=tmp_path / "ac_probe",
        session_cache_dir=tmp_path / "ac_probe",
        snapshot_sha12="abc123def456",
        package_id="pkg-exact-probe",
    )
    def _fake_extract_exact(*, cache_id, sha_namespace, info):
        captured_exact["cache_id"] = cache_id
        captured_exact["info"] = info
        return fake_media, "audio/mp4", info, None
    mgr_probe._get_clip_for_info = _fake_extract_exact  # type: ignore[method-assign]
    _, _, ex_info, ex_err = mgr_probe.get_exact_clip("E_TICKS")
    assert ex_err is None
    assert ex_info["audio_mode"] == "exact"
    assert ex_info["clip_start"] == 12.5 and ex_info["clip_end"] == 17.5
    assert ex_info["core_start"] == 12.5 and ex_info["core_end"] == 17.5
    assert ex_info["truncated"] is False

    real_ffmpeg = shutil.which("ffmpeg")
    if real_ffmpeg:
        import wave

        real_wav = tmp_path / "short_src.wav"
        with wave.open(str(real_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(b"\x01\x00" * (24000 * 6))
        short_allow = {
            "E_30MS": {
                "media_path": real_wav,
                "is_copied": False,
                "project_root": None,
                "clip_start": 2.0,
                "clip_end": 6.03,
                "core_start": 4.0,
                "core_end": 4.03,  # exact 30ms!
                "truncated": False,
            }
        }
        mgr_short = srv_mod.AudioClipManager(
            allowlist=short_allow,
            ffmpeg_path=real_ffmpeg,
            cache_dir=tmp_path / "ac_short",
            session_cache_dir=tmp_path / "ac_short",
            snapshot_sha12="short1234567",
            package_id="pkg-short-30ms",
        )
        short_clip, short_ctype, short_info, short_err = mgr_short.get_exact_clip("E_30MS")
        assert short_err is None and short_clip is not None
        assert short_ctype == "audio/wav"
        assert short_info["clip_start"] == 4.0 and short_info["clip_end"] == 4.03
        with wave.open(str(short_clip), "rb") as out_wf:
            out_dur = out_wf.getnframes() / float(out_wf.getframerate())
            assert abs(out_dur - 0.030) <= 0.002, f"Expected exact 30ms WAV, got {out_dur:.4f}s ({out_wf.getnframes()} frames)"

    # 6. render_transcripts_page.py --input --review-data end-to-end adoption accuracy:
    # Narrowed card-level start_ticks/end_ticks MUST win over stale audioSegments seconds,
    # and multi-ref cards MUST NOT mark cut-out middle gaps as adopted!
    tr_input_payload = {
        "package_id": "pkg-tr-fb",
        "title": "伴生页精确回退测试",
        "version": "V2｜全部同期声",
        "version_label": "V2",
        "draft_id": "draft_tr_fb",
        "draft_content_hash": "b" * 64,
        "view_hash": "c" * 64,
        "project_revision": 3,
        "sources": [
            {
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "display_name": "01_现场",
                "original_file": "A机/C0001.MP4",
                "duration_sec": 40.0,
            }
        ],
        "paragraphs": [
            {
                "paragraph_id": "p_pre",
                "display_number": "P001",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_现场",
                "speaker": "主人公",
                "text": "开头废字已被裁掉。",
                "start_ticks": 1_200_000,
                "end_ticks": 1_440_000,
                "segments": [{"segment_id": "seg_pre", "start_ticks": 1_200_000, "end_ticks": 1_440_000, "text": "开头废字已被裁掉。"}],
            },
            {
                "paragraph_id": "p_core",
                "display_number": "P002",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_现场",
                "speaker": "主人公",
                "text": "精确裁切保留的核心句。",
                "start_ticks": 1_500_000,
                "end_ticks": 2_100_000,
                "segments": [{"segment_id": "seg_core", "start_ticks": 1_500_000, "end_ticks": 2_100_000, "text": "精确裁切保留的核心句。"}],
            },
            {
                "paragraph_id": "p_post",
                "display_number": "P003",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_现场",
                "speaker": "主人公",
                "text": "尾部废字也已裁掉。",
                "start_ticks": 2_160_000,
                "end_ticks": 2_400_000,
                "segments": [{"segment_id": "seg_post", "start_ticks": 2_160_000, "end_ticks": 2_400_000, "text": "尾部废字也已裁掉。"}],
            },
            {
                "paragraph_id": "p_ref1",
                "display_number": "P004",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_现场",
                "speaker": "主人公",
                "text": "多引用前句。",
                "start_ticks": 2_640_000,
                "end_ticks": 2_880_000,
                "segments": [{"segment_id": "seg_r1", "start_ticks": 2_640_000, "end_ticks": 2_880_000, "text": "多引用前句。"}],
            },
            {
                "paragraph_id": "p_gap",
                "display_number": "P005",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_现场",
                "speaker": "主人公",
                "text": "中间被剪掉的停顿废话。",
                "start_ticks": 3_000_000,
                "end_ticks": 3_240_000,
                "segments": [{"segment_id": "seg_gap", "start_ticks": 3_000_000, "end_ticks": 3_240_000, "text": "中间被剪掉的停顿废话。"}],
            },
            {
                "paragraph_id": "p_ref2",
                "display_number": "P006",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_现场",
                "speaker": "主人公",
                "text": "多引用后句。",
                "start_ticks": 3_360_000,
                "end_ticks": 3_600_000,
                "segments": [{"segment_id": "seg_r2", "start_ticks": 3_360_000, "end_ticks": 3_600_000, "text": "多引用后句。"}],
            },
            {
                "paragraph_id": "p_mix_ticks",
                "display_number": "P007",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_现场",
                "speaker": "主人公",
                "text": "混合段一（ticks）。",
                "start_ticks": 3_720_000,
                "end_ticks": 3_960_000,
                "segments": [{"segment_id": "seg_m1", "start_ticks": 3_720_000, "end_ticks": 3_960_000, "text": "混合段一（ticks）。"}],
            },
            {
                "paragraph_id": "p_mix_sec",
                "display_number": "P008",
                "source_id": "src_01",
                "transcript_version_id": "tv_01",
                "source_display_name": "01_现场",
                "speaker": "主人公",
                "text": "混合段二（旧秒数）。",
                "start_ticks": 4_080_000,
                "end_ticks": 4_320_000,
                "segments": [{"segment_id": "seg_m2", "start_ticks": 4_080_000, "end_ticks": 4_320_000, "text": "混合段二（旧秒数）。"}],
            },
        ],
    }
    tr_review_data = _sample_review_data(package_id="pkg-tr-fb", draft_id="draft_tr_fb", version_label="V2")
    tr_review_data["draft_content_hash"] = "b" * 64
    tr_review_data["entries"] = [
        {
            "id": "S01-001",
            "chapter": "01",
            "type": "同期声",
            "draftBlockId": "blk_narrowed",
            "source_id": "src_01",
            "text": "精确裁切保留的核心句。",
            # Stale coarse seconds on audioSegments (10.0s..20.0s) MUST NOT override narrowed card ticks (12.5s..17.5s)!
            "audioSegments": [{"startSeconds": 10.0, "endSeconds": 20.0, "text": "旧整段"}],
            "start_ticks": 1_500_000,
            "end_ticks": 2_100_000,
        },
        {
            "id": "S01-002",
            "chapter": "01",
            "type": "同期声",
            "draftBlockId": "blk_multiref",
            "source_id": "src_01",
            "text": "多引用前句。多引用后句。",
            "refs": [
                {"source_id": "src_01", "segment_id": "seg_r1", "start_ticks": 2_640_000, "end_ticks": 2_880_000},
                {"source_id": "src_01", "segment_id": "seg_r2", "start_ticks": 3_360_000, "end_ticks": 3_600_000},
            ],
        },
        {
            "id": "S01-003",
            "chapter": "01",
            "type": "同期声",
            "draftBlockId": "blk_mixed_aseg",
            "source_id": "src_01",
            "text": "混合段一（ticks）。混合段二（旧秒数）。",
            # Mixed audioSegments (1st ticks, 2nd legacy seconds) without card-level bounds MUST retain BOTH segments!
            "audioSegments": [
                {"start_ticks": 3_720_000, "end_ticks": 3_960_000, "text": "混合段一（ticks）。"},
                {"startSeconds": 34.0, "endSeconds": 36.0, "text": "混合段二（旧秒数）。"},
            ],
        },
    ]
    tr_in_file = tmp_path / "tr_fb_in.json"
    tr_rd_file = tmp_path / "tr_fb_rd.json"
    tr_out_html = tmp_path / "tr_fb_out.html"
    tr_in_file.write_text(json.dumps(tr_input_payload, ensure_ascii=False), encoding="utf-8")
    tr_rd_file.write_text(json.dumps(tr_review_data, ensure_ascii=False), encoding="utf-8")
    tr_res = _run_py(
        RENDER_TRANSCRIPTS_SCRIPT,
        "--input", str(tr_in_file),
        "--review-data", str(tr_rd_file),
        "--output", str(tr_out_html),
    )
    assert tr_res.returncode == 0, tr_res.stderr
    tr_emb = srv_mod._extract_embedded_data_from_bytes(tr_out_html.read_bytes(), str(tr_out_html))
    by_pid = {p["paragraph_id"]: p["adoption_status"] for p in tr_emb["paragraphs"]}
    assert by_pid["p_pre"] == "unadopted"
    assert by_pid["p_core"] == "adopted"
    assert by_pid["p_post"] == "unadopted"
    assert by_pid["p_ref1"] == "adopted"
    assert by_pid["p_gap"] == "unadopted"
    assert by_pid["p_ref2"] == "adopted"
    assert by_pid["p_mix_ticks"] == "adopted"
    assert by_pid["p_mix_sec"] == "adopted"

    # 7. review_app.js Node VM: rhythm bar, avMode filtering, legacy zero-footprint, exact-ticks WYSIWYG player & +前后2s toggle
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    probe = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');

function createHarness(DATA, { audioEnabled = true, initialReadyState = 4 } = {}) {
  const elements = new Map();
  const audioInstances = [];
  function makeEl(id) {
    const listeners = {};
    const cls = new Set();
    const el = {
      id, value: '', innerHTML: '', textContent: '', hidden: false,
      style: {}, dataset: {},
      classList: {
        add: (...a) => a.forEach(x => cls.add(x)),
        remove: (...a) => a.forEach(x => cls.delete(x)),
        toggle: (x, f) => { if (f === undefined ? !cls.has(x) : f) cls.add(x); else cls.delete(x); },
        contains: x => cls.has(x),
      },
      addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
      dispatch: (ev, eObj = {}) => { for (const fn of (listeners[ev] || [])) fn(Object.assign({ preventDefault() {}, stopPropagation() {}, target: el }, eObj)); },
      querySelector: () => null,
      querySelectorAll: () => [],
      contains: () => false,
    };
    return el;
  }
  const getEl = id => { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); };
  const doc = {
    activeElement: null,
    getElementById: getEl,
    querySelector: sel => (sel === 'meta[name="roughcut-snapshot-sha"]' ? { getAttribute: () => 'sha123456789' } : null),
    querySelectorAll: () => [],
    addEventListener: () => {},
    body: { appendChild() {} },
  };
  const storage = new Map();
  const localStorage = {
    get length() { return storage.size; },
    key: i => Array.from(storage.keys())[i] ?? null,
    getItem: k => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: k => storage.delete(k),
  };
  function FakeAudio() {
    this.dataset = {};
    this.src = '';
    this.readyState = initialReadyState;
    this.currentTime = 0;
    this.paused = true;
    this.listeners = {};
    this.playCalls = [];
    this.playUrls = [];
    this.pauseCalls = 0;
    this.addEventListener = (ev, fn) => { (this.listeners[ev] = this.listeners[ev] || []).push(fn); };
    this.removeEventListener = (ev, fn) => {
      if (this.listeners[ev]) this.listeners[ev] = this.listeners[ev].filter(x => x !== fn);
    };
    this.load = () => {};
    this.play = () => { this.paused = false; this.playCalls.push(this.currentTime); this.playUrls.push(this.src); return Promise.resolve(); };
    this.pause = () => { this.paused = true; this.pauseCalls += 1; };
    this.emit = ev => { if (ev === 'ended') this.paused = true; for (const fn of [...(this.listeners[ev] || [])]) fn(); };
    audioInstances.push(this);
  }
  const fetchMock = async url => {
    if (url === '/api/health') {
      return { ok: true, status: 200, json: async () => ({ ok: true, mode: 'local', package_id: DATA.package_id, snapshot_sha12: 'sha123456789', audio_enabled: audioEnabled, transcripts_enabled: false }) };
    }
    if (url === '/api/state') {
      return { ok: true, status: 200, json: async () => ({ package_id: DATA.package_id, state_revision: 1, comments: [], drafts: {}, deletedIds: [], draftClearedRev: {} }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };
  const win = {
    self: null, top: null, innerWidth: 1280, innerHeight: 800,
    location: { protocol: 'http:', href: 'http://127.0.0.1:8765/' },
    addEventListener: () => {},
  };
  win.self = win; win.top = win;
  const ctx = vm.createContext({
    window: win, document: doc, location: win.location, localStorage, navigator: {},
    fetch: fetchMock, DATA, URLSearchParams, getSelection: () => null,
    innerWidth: 1280, innerHeight: 800,
    setTimeout: fn => { fn(); return 1; }, clearTimeout: () => {},
    setInterval: () => 1, clearInterval: () => {}, requestAnimationFrame: fn => { fn(); return 1; },
    Audio: FakeAudio, console,
  });
  vm.runInContext(appSrc, ctx);
  return { elements, win, audioInstances, helper: win.__ROUGHCUT_REVIEW_SYNC_HELPER__ };
}

(async () => {
  const flush = () => new Promise(r => setImmediate(r));

  // Case 1: Legacy data without avMode or full_timeline_seconds -> rhythmBar stays hidden, zero .p-av badges
  const hLeg = createHarness({
    package_id: 'pkg-leg-ui',
    title: '旧版',
    version: 'V1',
    exact_total_seconds: 10,
    sections: [{ id: '01', title: '第一章', exactSeconds: 10 }],
    entries: [{ id: 'S01-001', chapter: '01', type: '同期声', text: '旧段落', exactSeconds: 10, startSeconds: 0, endSeconds: 10 }],
  });
  await flush();
  if (hLeg.elements.get('rhythmBar').hidden !== true || hLeg.elements.get('rhythmBar').innerHTML !== '') {
    throw new Error('Legacy data without avMode must hide rhythmBar');
  }
  if (hLeg.elements.get('script').innerHTML.includes('p-av')) {
    throw new Error('Legacy data without avMode must not render .p-av badge');
  }
  if (hLeg.elements.get('hmetaSummary').textContent.includes('全线')) {
    throw new Error('Legacy data without full_timeline_seconds must not show 全线');
  }

  // Case 2: Rich avMode + full_timeline_seconds + word-trimmed start_ticks/end_ticks WYSIWYG player
  const hRich = createHarness({
    package_id: 'pkg-rich-ui',
    title: '新版',
    version: 'V2',
    exact_total_seconds: 15,
    full_timeline_seconds: 24.5,
    sections: [{ id: '01', title: '第一章', exactSeconds: 15 }],
    entries: [
      { id: 'S01-001', chapter: '01', type: '画面', avMode: '有声气口', exactSeconds: 4.5, text: '自然推门气口' },
      {
        id: 'S01-002', chapter: '01', type: '同期声', avMode: '现场实拍', source_id: 'src_01',
        stamp: '00:10.00–00:20.00', startSeconds: 10.0, endSeconds: 20.0,
        start_ticks: 1500000, end_ticks: 2100000, exactSeconds: 5.0,
        turns: [{ speaker: '主人公', text: '精确裁切后的核心台词。' }],
        audioSegments: [
          { start_ticks: 1500000, end_ticks: 1800000, startSeconds: 10.0, endSeconds: 15.0, text: '精确裁切后的' },
          { start_ticks: 1800000, end_ticks: 2100000, startSeconds: 15.0, endSeconds: 20.0, text: '核心台词。' },
        ],
      },
      { id: 'S01-003', chapter: '01', type: '同期声', avMode: '坐姿采访', exactSeconds: 10.0, text: '坐姿采访台词' },
    ],
  });
  await flush();

  // Verify header dual-ledger & rhythmBar
  if (!hRich.elements.get('hmetaSummary').textContent.includes('全线 0:24.5')) {
    throw new Error('Expected 全线 0:24.5 in hmetaSummary, got: ' + hRich.elements.get('hmetaSummary').textContent);
  }
  const rBar = hRich.elements.get('rhythmBar');
  if (rBar.hidden !== false || !rBar.innerHTML.includes('现场实拍') || !rBar.innerHTML.includes('有声气口') || !rBar.innerHTML.includes('坐姿采访')) {
    throw new Error('rhythmBar did not render expected avMode chips: ' + rBar.innerHTML);
  }
  // Partial-tagging honesty check via computeAvModeSummary: 10s tagged out of 100s total => 10.0%, NOT 100%!
  const partialSum = hRich.helper.computeAvModeSummary([{ avMode: '有声气口', exactSeconds: 10 }], 100);
  if (!partialSum || partialSum.items[0].pct !== 10.0) {
    throw new Error('Partial avMode summary must use max(taggedSec, baseTotalSec) denominator, got: ' + JSON.stringify(partialSum));
  }

  // Verify card badges & avMode filtering
  const scriptHtmlAll = hRich.elements.get('script').innerHTML;
  if (!scriptHtmlAll.includes('p-av av-live') || !scriptHtmlAll.includes('p-av av-breath') || !scriptHtmlAll.includes('p-av av-interview')) {
    throw new Error('Expected .p-av badges in rendered script HTML');
  }
  rBar.dispatch('click', {
    target: { closest: sel => (sel === '[data-av-filter]' ? { dataset: { avFilter: '坐姿采访' } } : null) },
  });
  const filteredHtml = hRich.elements.get('script').innerHTML;
  if (!filteredHtml.includes('S01-003') || filteredHtml.includes('S01-002') || filteredHtml.includes('S01-001')) {
    throw new Error('avMode chip filter failed: ' + filteredHtml);
  }
  // Clicking same chip again resets filter
  rBar.dispatch('click', {
    target: { closest: sel => (sel === '[data-av-filter]' ? { dataset: { avFilter: '坐姿采访' } } : null) },
  });
  if (!hRich.elements.get('script').innerHTML.includes('S01-002')) {
    throw new Error('Toggling active avMode chip off did not restore all entries');
  }

  // Verify resolveEntryClipBounds prioritizes start_ticks/end_ticks (12.5..17.5) over stale startSeconds (10..20),
  // rejects multi-ref cards with unmerged cut gaps, and accepts explicit Core continuous_ranges merges!
  const b = hRich.helper.resolveEntryClipBounds({
    type: '同期声', stamp: '00:10.00–00:20.00', startSeconds: 10, endSeconds: 20, start_ticks: 1500000, end_ticks: 2100000,
  });
  if (!b || b.coreStart !== 12.5 || b.coreEnd !== 17.5 || b.exactEnd !== 17.5 || b.start !== 10.5 || b.end !== 19.5 || !b.hasPad || !b.fromTicks) {
    throw new Error('resolveEntryClipBounds did not prioritize exact ticks: ' + JSON.stringify(b));
  }
  const bGap = hRich.helper.resolveEntryClipBounds({
    type: '同期声',
    stamp: '00:04.00–00:11.00',
    startSeconds: 4.0,
    endSeconds: 11.0,
    refs: [
      { source_id: 'src_01', start_ticks: 480000, end_ticks: 720000 },
      { source_id: 'src_01', start_ticks: 1020000, end_ticks: 1320000 },
    ],
  });
  if (bGap !== null) {
    throw new Error('resolveEntryClipBounds must refuse multi-ref card with unmerged cut gap, got: ' + JSON.stringify(bGap));
  }
  const bOutOfOrder = hRich.helper.resolveEntryClipBounds({
    type: '同期声',
    startSeconds: 1.0,
    endSeconds: 4.0,
    refs: [
      { source_id: 'src_01', start_ticks: 360000, end_ticks: 480000 },
      { source_id: 'src_01', start_ticks: 120000, end_ticks: 240000 },
    ],
  });
  if (bOutOfOrder !== null) {
    throw new Error('resolveEntryClipBounds must refuse out-of-order refs, got: ' + JSON.stringify(bOutOfOrder));
  }
  const bMerged = hRich.helper.resolveEntryClipBounds({
    type: '同期声',
    refs: [
      { source_id: 'src_01', start_ticks: 480000, end_ticks: 600000 },
      { source_id: 'src_01', start_ticks: 648000, end_ticks: 780000 },
    ],
    continuous_ranges: [{ first_ref: 0, ref_count: 2, start_ticks: 480000, end_ticks: 780000 }],
  });
  if (!bMerged || bMerged.coreStart !== 4.0 || bMerged.coreEnd !== 6.5) {
    throw new Error('resolveEntryClipBounds must allow Core continuous_ranges single group: ' + JSON.stringify(bMerged));
  }

  // Verify resolveSelectionAudioRange prioritizes audioSegments[].start_ticks/end_ticks over stale startSeconds!
  const mockCard = { nodeType: 1, dataset: { id: 'S01-002' }, closest: s => (s.includes('.entry-card') ? mockCard : null), querySelectorAll: () => [] };
  const mockSeg0 = { nodeType: 1, dataset: { segIdx: '0' }, closest: s => (s.includes('data-seg-idx') ? mockSeg0 : (s.includes('.turn-txt') ? mockSeg0 : mockCard.closest(s))) };
  const mockTxt = { nodeType: 3, parentElement: mockSeg0 };
  const selRes = hRich.helper.resolveSelectionAudioRange({
    rangeCount: 1,
    toString: () => '精确裁切后的',
    getRangeAt: () => ({ collapsed: false, startContainer: mockTxt, endContainer: mockTxt, intersectsNode: () => true }),
  }, {
    'S01-002': {
      id: 'S01-002',
      audioSegments: [{ start_ticks: 1500000, end_ticks: 1800000, startSeconds: 10.0, endSeconds: 15.0 }],
    },
  });
  if (!selRes || !selRes.audioRange || selRes.audioRange[0] !== 12.5 || selRes.audioRange[1] !== 15.0) {
    throw new Error('resolveSelectionAudioRange did not prioritize segment ticks: ' + JSON.stringify(selRes));
  }

  // Verify WYSIWYG default player fetches physical exact slice (&mode=exact, mediaOrigin=12.5s -> offset 0.0s)
  // and stops cleanly on physical EOF (ended), preventing any post-cut audio from bleeding!
  hRich.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-toggle]' ? { dataset: { toggle: 'S01-002' } } : null) },
  });
  const aud = hRich.audioInstances[0];
  if (!aud || !aud.src.includes('&mode=exact')) {
    throw new Error('Default exact-cut playback must request physical &mode=exact slice, got src: ' + (aud && aud.src));
  }
  if (aud.playCalls.length !== 1 || Math.abs(aud.playCalls[0] - 0.0) > 0.01) {
    throw new Error('Exact-mode slice starts at 0.0s (= coreStart 12.5s), got playCalls: ' + JSON.stringify(aud && aud.playCalls));
  }
  // Natural EOF at exact slice end stops playback cleanly
  aud.currentTime = 5.0;
  aud.emit('ended');
  if (!aud.paused) {
    throw new Error('Exact-mode playback did not stop cleanly on ended');
  }

  // Clicking [data-togglepad] switches to padded ±2s slice (no mode=exact, mediaOrigin=10.5s) -> plays from 0.0s (10.5s) through 18.5s to 19.5s!
  hRich.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-togglepad]' ? { dataset: { togglepad: 'S01-002' } } : null) },
  });
  hRich.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-toggle]' ? { dataset: { toggle: 'S01-002' } } : null) },
  });
  if (aud.src.includes('mode=exact')) {
    throw new Error('Pad mode (+前后2s) must switch away from mode=exact to padded clip URL, got src: ' + aud.src);
  }
  if (aud.playCalls.length !== 2 || Math.abs(aud.playCalls[1] - 0.0) > 0.01) {
    throw new Error('Pad mode (+前后2s) when toggled while paused should start at 0.0s (10.5s leading pad), got: ' + JSON.stringify(aud.playCalls));
  }
  aud.currentTime = 8.0;
  aud.emit('timeupdate');
  if (aud.paused) {
    throw new Error('Pad mode (+前后2s) should allow playing through 18.5s inside [10.5..19.5]');
  }
  aud.currentTime = 9.0;
  aud.emit('ended');
  if (!aud.paused) {
    throw new Error('Pad mode did not stop cleanly on ended');
  }

  // Case 3: Pending loadedmetadata race — Play (exact) followed immediately by +前后2s BEFORE metadata arrives
  // MUST cancel the old exact stream load and start ONLY the padded stream!
  const hRace = createHarness({
    package_id: 'pkg-race-ui',
    title: '竞态验证',
    version: 'V2',
    exact_total_seconds: 5,
    sections: [{ id: '01', title: '第一章', exactSeconds: 5 }],
    entries: [
      {
        id: 'S01-002', chapter: '01', type: '同期声', avMode: '现场实拍', source_id: 'src_01',
        start_ticks: 1500000, end_ticks: 2100000, exactSeconds: 5.0,
        turns: [{ speaker: '主人公', text: '首次加载切缓冲竞态测试。' }],
      },
    ],
  }, { initialReadyState: 0 });
  await flush();
  hRace.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-toggle]' ? { dataset: { toggle: 'S01-002' } } : null) },
  });
  const raceAud = hRace.audioInstances[0];
  if (!raceAud || !raceAud.src.includes('&mode=exact') || raceAud.playCalls.length !== 0) {
    throw new Error('Expected pending exact load waiting for loadedmetadata');
  }
  const oldMetaListeners = [...(raceAud.listeners.loadedmetadata || [])];
  // Click +前后2s BEFORE loadedmetadata fires!
  hRace.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-togglepad]' ? { dataset: { togglepad: 'S01-002' } } : null) },
  });
  if (raceAud.src.includes('mode=exact')) {
    throw new Error('togglePadMode during pending load must switch src to padded URL, got: ' + raceAud.src);
  }
  // Even if the stale old callback somehow ran, it MUST be ignored!
  for (const oldFn of oldMetaListeners) oldFn();
  if (raceAud.playCalls.length !== 0) {
    throw new Error('Stale loadedmetadata callback must NOT start playback! playUrls=' + JSON.stringify(raceAud.playUrls));
  }
  // Now the new padded stream fires loadedmetadata -> MUST play padded URL ONLY!
  raceAud.emit('loadedmetadata');
  if (raceAud.playUrls.length !== 1 || raceAud.playUrls[0].includes('mode=exact')) {
    throw new Error('Expected ONLY padded stream to start after pending togglePadMode, got: ' + JSON.stringify(raceAud.playUrls));
  }

  // Case 4: Pending loadedmetadata + clear-sub ('×') race:
  // Playing padded stream -> click in-core sub-selection (triggers exact load, readyState=0) -> click [data-clearsub] BEFORE metadata arrives!
  // MUST keep pending load alive for exact stream (not silently dropped!) and play full core when metadata arrives!
  const hClearRace = createHarness({
    package_id: 'pkg-clear-race',
    title: '清除选区竞态验证',
    version: 'V2',
    exact_total_seconds: 5,
    sections: [{ id: '01', title: '第一章', exactSeconds: 5 }],
    entries: [
      {
        id: 'S01-002', chapter: '01', type: '同期声', avMode: '现场实拍', source_id: 'src_01',
        start_ticks: 1500000, end_ticks: 2100000, exactSeconds: 5.0,
        turns: [{ speaker: '主人公', text: '前半句。后半句。' }],
        audioSegments: [
          { start_ticks: 1500000, end_ticks: 1800000, text: '前半句。' },
          { start_ticks: 1800000, end_ticks: 2100000, text: '后半句。' },
        ],
      },
    ],
  }, { initialReadyState: 4 });
  await flush();
  // Start padded playback first
  hClearRace.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-togglepad]' ? { dataset: { togglepad: 'S01-002' } } : null) },
  });
  hClearRace.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-toggle]' ? { dataset: { toggle: 'S01-002' } } : null) },
  });
  const crAud = hClearRace.audioInstances[0];
  if (!crAud || crAud.paused || crAud.src.includes('mode=exact')) {
    throw new Error('Case 4 setup failed: expected padded playback active');
  }
  // Simulate slow network for next URL switch: readyState drops to 0 when src changes to exact
  crAud.load = () => { crAud.readyState = 0; };
  crAud.readyState = 0;
  // Trigger in-core sub-segment play via data-clearsub flow: click Play with live selection or playSegment via togglepad->exact
  // Directly simulate switching from padded to exact load (readyState=0) via togglePadMode off -> pending exact load -> click [data-clearsub]
  hClearRace.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-togglepad]' ? { dataset: { togglepad: 'S01-002' } } : null) },
  });
  if (!crAud.src.includes('&mode=exact') || crAud.playCalls.length !== 1) {
    throw new Error('Case 4 expected exact load pending metadata (no immediate play call)');
  }
  const crOldListeners = [...(crAud.listeners.loadedmetadata || [])];
  // Click '×' ([data-clearsub]) while exact stream is still waiting for loadedmetadata!
  hClearRace.elements.get('script').dispatch('click', {
    target: { closest: sel => (sel === '[data-clearsub]' ? { dataset: { clearsub: 'S01-002' } } : null) },
  });
  // Stale old listener must not start playback
  for (const fn of crOldListeners) fn();
  if (crAud.playCalls.length !== 1) {
    throw new Error('Case 4 stale listener must not fire after resetSubRange');
  }
  // New loadedmetadata listener MUST be registered and start exact playback when metadata arrives!
  if (!(crAud.listeners.loadedmetadata || []).length) {
    throw new Error('Case 4 resetSubRange dropped pending loadedmetadata listener instead of preserving playback intent!');
  }
  crAud.readyState = 4;
  crAud.emit('loadedmetadata');
  if (crAud.playCalls.length !== 2 || !crAud.playUrls[1].includes('&mode=exact') || crAud.paused) {
    throw new Error('Case 4 expected exact playback to resume on loadedmetadata after resetSubRange, got: ' + JSON.stringify(crAud.playUrls));
  }

  console.log('TAIBEN_V2_AV_TICKS_OK');
})().catch(err => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "TAIBEN_V2_AV_TICKS_OK"




