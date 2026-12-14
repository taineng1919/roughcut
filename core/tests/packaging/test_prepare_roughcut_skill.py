from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from roughcut.domain.asr import source_filename_declares_cloud

ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = ROOT / "agent-skill" / "skills" / "prepare-roughcut"
BRIDGE_SCRIPT = SKILL_DIR / "scripts" / "material_notes_bridge.py"
NOTES_HTML = SKILL_DIR / "assets" / "material-notes.html"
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


@pytest.fixture(autouse=True)
def _isolate_tx_lock_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROUGHCUT_TX_LOCK_DIR", str(tmp_path / "_tx_locks"))


def _load_bridge():
    spec = importlib.util.spec_from_file_location("material_notes_bridge", BRIDGE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_bridge(*args: str, env_override: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, str(BRIDGE_SCRIPT), *args],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _make_sample_fixture(tmp_path: Path) -> tuple[Path, Path]:
    media_root = tmp_path / "shoot_media"
    cam_a = media_root / "CamA"
    cam_b = media_root / "CamB"
    xml_dir = cam_a / "XML"
    cam_a.mkdir(parents=True)
    cam_b.mkdir(parents=True)
    xml_dir.mkdir(parents=True)

    f_a1 = cam_a / "C0001.mp4"
    f_a2 = cam_a / "C0002.mp4"
    f_b1 = cam_b / "B0001.mp4"
    f_b2 = cam_b / "B0002.mp4"
    f_broll = cam_a / "C0003.mp4"
    f_reject = cam_a / "C0004.mp4"
    f_archive = media_root / "老照片说明.mp4"
    f_xml = xml_dir / "C0001M01.XML"

    f_a1.write_bytes(b"video-a1-dialect-" + b"x" * 128)
    f_a2.write_bytes(b"video-a2-main-" + b"y" * 128)
    f_b1.write_bytes(b"video-b1-aux-" + b"z" * 128)
    f_b2.write_bytes(b"video-b2-aux-" + b"w" * 128)
    f_broll.write_bytes(b"video-broll-" + b"b" * 64)
    f_reject.write_bytes(b"video-reject-" + b"r" * 64)
    f_archive.write_bytes(b"video-archive-" + b"a" * 64)
    f_xml.write_text("<NonRealTimeMeta><CreationDate value='2026-01-01T10:00:00Z'/></NonRealTimeMeta>", encoding="utf-8")

    notes_payload = {
        "format": "local-material-notes",
        "schema_version": 2,
        "project_id": "proj_notes_001",
        "exported_at": "2026-12-01T10:00:00Z",
        "root": {
            "name": "shoot_media",
            "absolute_path": str(media_root),
            "path_source": "manual",
            "absolute_path_verified_by_browser": False,
        },
        "sync_groups": [
            {
                "group_id": "sg_1to1",
                "group_no": 1,
                "content_label": "人物访谈",
                "note": "单主单副",
                "main_asset_ids": ["a_a1"],
                "aux_asset_ids": ["a_b1"],
            },
            {
                "group_id": "sg_m2m",
                "group_no": 2,
                "content_label": "大合影现场",
                "note": "双主双副组池",
                "main_asset_ids": ["a_a1", "a_a2"],
                "aux_asset_ids": ["a_b1", "a_b2"],
            },
        ],
        "assets": [
            {
                "asset_id": "a_a1",
                "relative_path": "CamA/C0001.mp4",
                "filename": "C0001.mp4",
                "camera_stem": "C0001",
                "media_type": "video",
                "size_bytes": f_a1.stat().st_size,
                "role": "main",
                "sync_group_id": "sg_1to1",
                "usage": "audio",
                "is_audio_main": True,
                "dialect": True,
                "shot_size": "近景",
                "content_label": "人物访谈",
                "user_note": "情绪非常好，方言原声",
            },
            {
                "asset_id": "a_a2",
                "relative_path": "CamA/C0002.mp4",
                "filename": "C0002.mp4",
                "camera_stem": "C0002",
                "media_type": "video",
                "size_bytes": f_a2.stat().st_size,
                "role": "main",
                "sync_group_id": "sg_m2m",
                "usage": "audio",
                "is_audio_main": True,
                "dialect": False,
                "shot_size": "",
                "content_label": "现场对话",
                "user_note": "普通话对话",
            },
            {
                "asset_id": "a_b1",
                "relative_path": "CamB/B0001.mp4",
                "filename": "B0001.mp4",
                "camera_stem": "B0001",
                "media_type": "video",
                "size_bytes": f_b1.stat().st_size,
                "role": "aux",
                "sync_group_id": "sg_1to1",
                "usage": "none",
                "is_audio_main": False,
                "dialect": False,
                "shot_size": "全景",
                "content_label": "",
                "user_note": "副机位全景",
            },
            {
                "asset_id": "a_b2",
                "relative_path": "CamB/B0002.mp4",
                "filename": "B0002.mp4",
                "camera_stem": "B0002",
                "media_type": "video",
                "size_bytes": f_b2.stat().st_size,
                "role": "aux",
                "sync_group_id": "sg_m2m",
                "usage": "none",
                "is_audio_main": False,
                "dialect": False,
                "shot_size": "",
                "content_label": "",
                "user_note": "第二副机位",
            },
            {
                "asset_id": "a_broll",
                "relative_path": "CamA/C0003.mp4",
                "filename": "C0003.mp4",
                "camera_stem": "C0003",
                "media_type": "video",
                "size_bytes": f_broll.stat().st_size,
                "role": "unassigned",
                "sync_group_id": None,
                "usage": "broll",
                "is_audio_main": False,
                "dialect": False,
                "shot_size": "远景",
                "content_label": "清晨街道",
                "user_note": "空镜定场",
            },
            {
                "asset_id": "a_reject",
                "relative_path": "CamA/C0004.mp4",
                "filename": "C0004.mp4",
                "camera_stem": "C0004",
                "media_type": "video",
                "size_bytes": f_reject.stat().st_size,
                "role": "unassigned",
                "sync_group_id": None,
                "usage": "reject",
                "is_audio_main": False,
                "dialect": False,
                "shot_size": "",
                "content_label": "误拍",
                "user_note": "淘汰镜头",
            },
            {
                "asset_id": "a_archive",
                "relative_path": "老照片说明.mp4",
                "filename": "老照片说明.mp4",
                "camera_stem": "老照片说明",
                "media_type": "video",
                "size_bytes": f_archive.stat().st_size,
                "role": "unassigned",
                "sync_group_id": None,
                "usage": "archive",
                "is_audio_main": False,
                "dialect": False,
                "shot_size": "",
                "content_label": "",
                "user_note": "资料素材，不改名",
            },
        ],
    }
    notes_path = tmp_path / "notes.json"
    notes_path.write_text(json.dumps(notes_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return media_root, notes_path


def test_prepare_roughcut_open_source_sanitization_and_html_contract() -> None:
    contract_rel = Path("references") / "tool-contract.md"
    assert (SKILL_DIR / contract_rel).read_bytes() == CANONICAL_CONTRACT.read_bytes()

    for path in sorted(SKILL_DIR.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        text = path.read_text(encoding="utf-8")
        assert not PRIVATE_OR_MODEL_RE.search(text), f"Sensitive or model term leaked in {path}"
        if path.relative_to(SKILL_DIR) != contract_rel:
            assert not HOST_SPECIFIC_RE.search(text), f"Host-specific term leaked in {path}"

    html = NOTES_HTML.read_text(encoding="utf-8")
    assert "const KNOWN=" not in html
    assert "dialectSuffix=a.dialect?'__方言':''" in html
    assert "nearbySidecar" in html
    assert "xml|metadata|sidecars?" in html
    assert "进入 Roughcut 粗剪起请勿再手动重命名或移动硬盘中的原素材文件" in html
    assert "严禁额外要求用户“先备份/拷贝原素材”" in html
    assert "aborted_no_changes" in html
    assert "in_progress" in html

    skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "严禁额外要求用户“先备份/拷贝原素材”" in skill_md
    assert "aborted_no_changes" in skill_md
    assert "in_progress" in skill_md
    assert "--confirm-no-external-refs" in skill_md
    assert "主观情绪与现场氛围主标签" in skill_md
    assert "完整相对目录＋文件名" in skill_md


def test_inspect_path_containment_sidecars_and_external_project_guard(tmp_path: Path) -> None:
    media_root, notes_path = _make_sample_fixture(tmp_path)

    # 1. Clean inspect discovers XML/ sidecar and reports rename_eligible=True
    res = _run_bridge("inspect", "--notes", str(notes_path))
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["ok"] is True
    assert data["rename_eligible"] is True
    assert "CamA/C0001.mp4" in data["sidecars_detected"]
    assert "CamA/XML/C0001M01.XML" in data["sidecars_detected"]["CamA/C0001.mp4"]
    assert len(data["many_to_many_sync_groups"]) == 1

    # 2. Path traversal is rejected
    bad_notes = json.loads(notes_path.read_text(encoding="utf-8"))
    bad_notes["assets"][0]["relative_path"] = "../escape.mp4"
    bad_path = tmp_path / "bad_notes.json"
    bad_path.write_text(json.dumps(bad_notes, ensure_ascii=False), encoding="utf-8")
    bad_res = _run_bridge("inspect", "--notes", str(bad_path))
    assert bad_res.returncode == 1
    assert json.loads(bad_res.stdout)["error_code"] == "path_escape"

    # 3. External known Roughcut project linking CamA/C0001.mp4 blocks renaming
    ext_projects = tmp_path / "known_projects"
    proj_dir = ext_projects / "ExistingProject"
    proj_dir.mkdir(parents=True)
    (proj_dir / "project.json").write_text(
        json.dumps(
            {
                "project_id": "proj_ext_1",
                "sources": [
                    {
                        "source_id": "src_linked_1",
                        "import_mode": "linked",
                        "locator": {"absolute_path": str((media_root / "CamA" / "C0001.mp4").resolve())},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    insp_ext = _run_bridge("inspect", "--notes", str(notes_path), "--known-projects-root", str(ext_projects))
    assert insp_ext.returncode == 0
    insp_data = json.loads(insp_ext.stdout)
    assert insp_data["rename_eligible"] is False
    assert len(insp_data["external_project_references"]) == 1

    # apply-rename without --confirm-no-external-refs fails closed
    unconfirmed = _run_bridge("apply-rename", "--notes", str(notes_path))
    assert unconfirmed.returncode == 1
    assert json.loads(unconfirmed.stdout)["error_code"] == "external_refs_unconfirmed"

    # apply-rename WITH --confirm-no-external-refs still fails closed when external ref hits
    blocked = _run_bridge(
        "apply-rename",
        "--notes",
        str(notes_path),
        "--known-projects-root",
        str(ext_projects),
        "--confirm-no-external-refs",
    )
    assert blocked.returncode == 1
    assert json.loads(blocked.stdout)["error_code"] == "external_project_reference_detected"
    assert (media_root / "CamA" / "C0001.mp4").is_file()


def test_build_index_zero_rename_and_many_to_many(tmp_path: Path) -> None:
    media_root, notes_path = _make_sample_fixture(tmp_path)
    res = _run_bridge("build-index", "--notes", str(notes_path))
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["renamed_applied"] is False
    idx = json.loads(Path(out["material_index_path"]).read_text(encoding="utf-8"))
    assert idx["summary"]["renamed_count"] == 0
    assert idx["summary"]["dialect_count"] == 1
    assert idx["summary"]["broll_count"] == 1
    assert idx["summary"]["archive_count"] == 1
    assert idx["summary"]["reject_count"] == 1
    assert len(idx["derived_roughcut_handoff"]["many_to_many_sync_groups"]) == 1
    assert (media_root / "CamA" / "C0001.mp4").is_file()


def test_apply_rename_dialect_core_match_xml_preserved_and_no_clobber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    media_root, notes_path = _make_sample_fixture(tmp_path)
    mnb = _load_bridge()

    # 1. Mock missing atomic no-clobber primitive -> fail-closed preserving original names
    def _no_prim(src: Path, dst: Path) -> None:
        raise mnb.NoAtomicNoClobberError()

    with monkeypatch.context() as mp:
        mp.setattr(mnb, "_rename_no_clobber", _no_prim)
        rc = mnb.main(["apply-rename", "--notes", str(notes_path), "--confirm-no-external-refs"])
    assert rc == 1
    assert (media_root / "CamA" / "C0001.mp4").is_file()

    # 2. Pre-existing destination file blocks rename (no-clobber)
    occupied = media_root / "CamA" / "C0001 人物访谈-近景-收声-主轨__方言.mp4"
    occupied.write_bytes(b"preexisting-important-file")
    blocked = _run_bridge("apply-rename", "--notes", str(notes_path), "--confirm-no-external-refs")
    assert blocked.returncode == 1
    assert json.loads(blocked.stdout)["error_code"] == "target_exists"
    assert occupied.read_bytes() == b"preexisting-important-file"
    occupied.unlink()

    # 3. Clean apply-rename succeeds
    res = _run_bridge("apply-rename", "--notes", str(notes_path), "--confirm-no-external-refs")
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["ok"] is True
    assert out["renamed_count"] == 5

    dialect_target = media_root / "CamA" / "C0001 人物访谈-近景-收声-主轨__方言.mp4"
    assert dialect_target.is_file()
    assert source_filename_declares_cloud(dialect_target.name) is True
    # XML subdir untouched
    assert (media_root / "CamA" / "XML" / "C0001M01.XML").is_file()
    # reject & unlabelled archive untouched
    assert (media_root / "CamA" / "C0004.mp4").is_file()
    assert (media_root / "老照片说明.mp4").is_file()

    # material_index.json reflects updated paths across explicit_source_pairs & many_to_many_sync_groups
    idx = json.loads(Path(out["material_index_path"]).read_text(encoding="utf-8"))
    pair = idx["derived_roughcut_handoff"]["explicit_source_pairs"][0]
    assert pair["main_relative_path"] == "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4"
    assert pair["auxiliary_relative_path"] == "CamB/B0001 人物访谈-全景-副轨.mp4"
    m2m = idx["derived_roughcut_handoff"]["many_to_many_sync_groups"][0]
    assert "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4" in m2m["main_relative_paths"]

    # 4. Rollback enforces external ref guard + --confirm-no-external-refs, then restores & re-publishes index
    journal_path = Path(out["rename_journal_path"])
    rb_no_confirm = _run_bridge("rollback-rename", "--journal", str(journal_path))
    assert rb_no_confirm.returncode == 1
    assert json.loads(rb_no_confirm.stdout)["error_code"] == "external_refs_unconfirmed"

    ext_projects = tmp_path / "ext_after_rename"
    pdir = ext_projects / "LinkedAfterRename"
    pdir.mkdir(parents=True)
    (pdir / "project.json").write_text(
        json.dumps(
            {
                "project_id": "proj_ext_2",
                "sources": [
                    {
                        "source_id": "src_new_1",
                        "import_mode": "linked",
                        "locator": {"absolute_path": str(dialect_target.resolve())},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rb_blocked = _run_bridge(
        "rollback-rename",
        "--journal",
        str(journal_path),
        "--known-projects-root",
        str(ext_projects),
        "--confirm-no-external-refs",
    )
    assert rb_blocked.returncode == 1
    assert json.loads(rb_blocked.stdout)["error_code"] == "external_project_reference_detected"
    assert dialect_target.is_file()

    # Clean rollback restores disk AND re-publishes material_index.json with original paths
    rb_ok = _run_bridge("rollback-rename", "--journal", str(journal_path), "--confirm-no-external-refs")
    assert rb_ok.returncode == 0, rb_ok.stderr
    assert (media_root / "CamA" / "C0001.mp4").is_file()
    assert not dialect_target.exists()
    idx_after_rb = json.loads(Path(out["material_index_path"]).read_text(encoding="utf-8"))
    assert idx_after_rb["summary"]["renamed_count"] == 0
    assert idx_after_rb["derived_roughcut_handoff"]["explicit_source_pairs"][0]["main_relative_path"] == "CamA/C0001.mp4"
    assert "CamA/C0001.mp4" in idx_after_rb["derived_roughcut_handoff"]["many_to_many_sync_groups"][0]["main_relative_paths"]


def test_recover_rename_hardlink_dual_path_and_crash_before_journal_flush(tmp_path: Path) -> None:
    media_root, notes_path = _make_sample_fixture(tmp_path)
    mnb = _load_bridge()

    # Build a synthetic interrupted write-ahead journal:
    # - Entry 0: hardlink-interrupted dual-path (os.path.samefile(old, new) == True)
    # - Entry 1: renamed on disk BEFORE journal flush (only_new exists while status == "planned")
    old0 = media_root / "CamA" / "C0001.mp4"
    new0 = media_root / "CamA" / "C0001 人物访谈-近景-收声-主轨__方言.mp4"
    old1 = media_root / "CamA" / "C0002.mp4"
    new1 = media_root / "CamA" / "C0002 现场对话-收声-主轨.mp4"

    id0 = mnb._file_identity(old0)
    id1 = mnb._file_identity(old1)
    os.link(old0, new0)
    assert os.path.samefile(old0, new0)
    os.rename(old1, new1)

    out_dir = media_root / "素材整理结果"
    out_dir.mkdir(parents=True)
    journal_path = out_dir / "rename_journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "format": "roughcut-rename-journal",
                "schema_version": 2,
                "root": str(media_root),
                "notes_path": str(notes_path),
                "state": "in_progress",
                "entries": [
                    {
                        "asset_id": "a_a1",
                        "old_relative_path": "CamA/C0001.mp4",
                        "new_relative_path": "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4",
                        "old_path": str(old0),
                        "new_path": str(new0),
                        "identity": id0,
                        "status": "planned",
                    },
                    {
                        "asset_id": "a_a2",
                        "old_relative_path": "CamA/C0002.mp4",
                        "new_relative_path": "CamA/C0002 现场对话-收声-主轨.mp4",
                        "old_path": str(old1),
                        "new_path": str(new1),
                        "identity": id1,
                        "status": "planned",
                    },
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # 1. reconcile-index refuses to guess/delete hardlink dual-path
    rec_idx = _run_bridge(
        "recover-rename",
        "--journal",
        str(journal_path),
        "--notes",
        str(notes_path),
        "--mode",
        "reconcile-index",
    )
    assert rec_idx.returncode == 1
    assert json.loads(rec_idx.stdout)["error_code"] == "hardlink_dual_path_present"
    assert old0.is_file() and new0.is_file()

    # 2. complete without --confirm-no-external-refs fails closed
    rec_unconf = _run_bridge(
        "recover-rename",
        "--journal",
        str(journal_path),
        "--notes",
        str(notes_path),
        "--mode",
        "complete",
    )
    assert rec_unconf.returncode == 1
    assert json.loads(rec_unconf.stdout)["error_code"] == "external_refs_unconfirmed"

    # 3. complete WITH --confirm-no-external-refs safely deduplicates old0 and finishes index
    rec_done = _run_bridge(
        "recover-rename",
        "--journal",
        str(journal_path),
        "--notes",
        str(notes_path),
        "--mode",
        "complete",
        "--confirm-no-external-refs",
    )
    assert rec_done.returncode == 0, rec_done.stderr
    done_payload = json.loads(rec_done.stdout)
    assert done_payload["deduplicated_hardlinks"] == 1
    assert not old0.exists() and new0.is_file()
    assert not old1.exists() and new1.is_file()
    idx = json.loads(Path(done_payload["material_index_path"]).read_text(encoding="utf-8"))
    assert idx["summary"]["renamed_count"] == 2


def test_case_only_rename_tx_lock_journal_overwrite_unreadable_manifest_and_cp1252_stdio(tmp_path: Path) -> None:
    media_root, notes_path = _make_sample_fixture(tmp_path)
    mnb = _load_bridge()

    # 1. P0-1: Case-only rename & single-link unlink are strictly refused
    orig = media_root / "CamA" / "C0001.mp4"
    case_only = media_root / "CamA" / "c0001.mp4"
    with pytest.raises(mnb.BridgeError) as exc_rename:
        mnb._rename_no_clobber(orig, case_only)
    assert exc_rename.value.code == "case_only_rename_refused"

    ident = mnb._file_identity(orig)
    with pytest.raises(mnb.BridgeError) as exc_unlink_case:
        mnb._verify_dual_hardlink_safe_to_unlink(orig, case_only, ident)
    assert exc_unlink_case.value.code == "case_only_unlink_refused"

    # Non-case-only single link (st_nlink == 1) cannot pass dual-hardlink unlink verification
    other = media_root / "CamA" / "C0002.mp4"
    with pytest.raises(mnb.BridgeError) as exc_not_same:
        mnb._verify_dual_hardlink_safe_to_unlink(orig, other, ident)
    assert exc_not_same.value.code == "recovery_conflict"

    # Synthetic in_progress journal for P0-2 & P1-1 & P1-2
    out_dir = media_root / "素材整理结果"
    out_dir.mkdir(parents=True, exist_ok=True)
    new0 = media_root / "CamA" / "C0001 人物访谈-近景-收声-主轨__方言.mp4"
    os.link(orig, new0)
    journal_path = out_dir / "rename_journal.json"
    journal_content = json.dumps(
        {
            "format": "roughcut-rename-journal",
            "schema_version": 2,
            "root": str(media_root),
            "notes_path": str(notes_path),
            "state": "in_progress",
            "entries": [
                {
                    "asset_id": "a_a1",
                    "old_relative_path": "CamA/C0001.mp4",
                    "new_relative_path": "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4",
                    "old_path": str(orig),
                    "new_path": str(new0),
                    "identity": ident,
                    "status": "planned",
                }
            ],
        },
        ensure_ascii=False,
        indent=2,
    )
    journal_path.write_text(journal_content, encoding="utf-8")

    # 2. P1-1: Re-running apply-rename refuses to overwrite an unrecovered in_progress journal
    rerun = _run_bridge("apply-rename", "--notes", str(notes_path), "--confirm-no-external-refs")
    assert rerun.returncode == 1
    assert json.loads(rerun.stdout)["error_code"] == "unrecovered_journal_exists"
    assert journal_path.read_text(encoding="utf-8") == journal_content

    # 3. P0-2 / R2-P0: Root-anchored transaction lock blocks concurrent recover-rename & rollback-rename
    # even when metadata files (--journal vs --rename-map) live in completely different directories!
    alt_meta_dir = tmp_path / "alt_meta_dir"
    alt_meta_dir.mkdir(parents=True)
    alt_map = alt_meta_dir / "rename_map.json"
    alt_map.write_text(
        json.dumps(
            {
                "format": "roughcut-rename-map",
                "schema_version": 2,
                "root": str(media_root),
                "entries": json.loads(journal_content)["entries"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with mnb._tx_lock(media_root):
        busy_rec = _run_bridge(
            "recover-rename",
            "--journal",
            str(journal_path),
            "--notes",
            str(notes_path),
            "--out-dir",
            str(alt_meta_dir),
            "--mode",
            "complete",
            "--confirm-no-external-refs",
        )
        assert busy_rec.returncode == 1
        assert json.loads(busy_rec.stdout)["error_code"] == "transaction_lock_busy"

        busy_rb = _run_bridge(
            "rollback-rename",
            "--rename-map",
            str(alt_map),
            "--confirm-no-external-refs",
        )
        assert busy_rb.returncode == 1
        assert json.loads(busy_rb.stdout)["error_code"] == "transaction_lock_busy"
    assert orig.is_file() and new0.is_file()

    # R2-P1: Journal root change detected inside lock
    with pytest.raises(mnb.BridgeError) as exc_root_chg:
        mnb._verify_locked_doc_root(str(media_root), str(tmp_path / "other_media"), None, media_root, "rename_journal.json")
    assert exc_root_chg.value.code == "journal_root_changed"

    # R4-P0 & R4-P1: Single global mutex lock blocks overlapping parent/child roots AND non-existent out_dir creation
    with mnb._tx_lock(media_root / "CamA"):
        busy_parent = _run_bridge(
            "rollback-rename",
            "--journal",
            str(journal_path),
            "--confirm-no-external-refs",
        )
        assert busy_parent.returncode == 1
        assert json.loads(busy_parent.stdout)["error_code"] == "transaction_lock_busy"

    brand_new_out = tmp_path / "never_created_out_dir"
    assert not brand_new_out.exists()
    with mnb._tx_lock(brand_new_out):
        busy_new_out = _run_bridge(
            "recover-rename",
            "--journal",
            str(journal_path),
            "--notes",
            str(notes_path),
            "--out-dir",
            str(brand_new_out),
            "--mode",
            "complete",
            "--confirm-no-external-refs",
        )
        assert busy_new_out.returncode == 1
        assert json.loads(busy_new_out.stdout)["error_code"] == "transaction_lock_busy"

    # R3-P0 & R3-P1: On case-insensitive volumes (e.g. macOS APFS / Windows NTFS), case-aliased paths
    # MUST share the exact same inode-anchored lock key AND trigger external project reference blocking!
    upper_root = media_root.parent / media_root.name.upper()
    if upper_root.exists() and os.path.samefile(media_root, upper_root):
        assert mnb._canonical_lock_key(media_root) == mnb._canonical_lock_key(upper_root)
        upper_file = upper_root / "cama" / "c0001.mp4"
        assert mnb._normalize_match_key(orig) & mnb._normalize_match_key(upper_file)
        with mnb._tx_lock(upper_root):
            busy_alias = _run_bridge(
                "rollback-rename",
                "--journal",
                str(journal_path),
                "--confirm-no-external-refs",
            )
            assert busy_alias.returncode == 1
            assert json.loads(busy_alias.stdout)["error_code"] == "transaction_lock_busy"

        case_ext_projects = tmp_path / "case_alias_projects"
        (case_ext_projects / "CaseAliasProj").mkdir(parents=True)
        (case_ext_projects / "CaseAliasProj" / "project.json").write_text(
            json.dumps(
                {
                    "project_id": "p_case_alias",
                    "sources": [
                        {
                            "source_id": "s_alias",
                            "import_mode": "linked",
                            "locator": {"absolute_path": str(upper_file)},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        rb_case_blocked = _run_bridge(
            "rollback-rename",
            "--journal",
            str(journal_path),
            "--known-projects-root",
            str(case_ext_projects),
            "--confirm-no-external-refs",
        )
        assert rb_case_blocked.returncode == 1
        assert json.loads(rb_case_blocked.stdout)["error_code"] == "external_project_reference_detected"

    # 4. P1-2: Unreadable known project.json fails closed across inspect & all 3 moving commands
    bad_projects = tmp_path / "corrupt_known_projects"
    (bad_projects / "BrokenProj").mkdir(parents=True)
    (bad_projects / "BrokenProj" / "project.json").write_text("{not valid json", encoding="utf-8")

    rec_bad = _run_bridge(
        "recover-rename",
        "--journal",
        str(journal_path),
        "--notes",
        str(notes_path),
        "--mode",
        "complete",
        "--known-projects-root",
        str(bad_projects),
        "--confirm-no-external-refs",
    )
    assert rec_bad.returncode == 1
    assert json.loads(rec_bad.stdout)["error_code"] == "external_project_scan_failed"

    rb_bad = _run_bridge(
        "rollback-rename",
        "--journal",
        str(journal_path),
        "--known-projects-root",
        str(bad_projects),
        "--confirm-no-external-refs",
    )
    assert rb_bad.returncode == 1
    assert json.loads(rb_bad.stdout)["error_code"] == "external_project_scan_failed"

    # Clean rollback unlocks the journal & restores original filenames so we can also test inspect & apply-rename
    rb_clean = _run_bridge("rollback-rename", "--journal", str(journal_path), "--confirm-no-external-refs")
    assert rb_clean.returncode == 0, rb_clean.stderr
    assert orig.is_file() and not new0.exists()

    insp_bad = _run_bridge("inspect", "--notes", str(notes_path), "--known-projects-root", str(bad_projects))
    assert insp_bad.returncode == 0, insp_bad.stdout + insp_bad.stderr
    insp_bad_data = json.loads(insp_bad.stdout)
    assert insp_bad_data["rename_eligible"] is False
    assert len(insp_bad_data["unreadable_project_manifests"]) == 1

    apply_bad = _run_bridge(
        "apply-rename",
        "--notes",
        str(notes_path),
        "--known-projects-root",
        str(bad_projects),
        "--confirm-no-external-refs",
    )
    assert apply_bad.returncode == 1
    assert json.loads(apply_bad.stdout)["error_code"] == "external_project_scan_failed"

    # R2-P1: Missing explicit --known-projects-root & malformed source entry in project.json both fail closed
    missing_known = tmp_path / "offline_external_disk" / "Projects"
    insp_missing_root = _run_bridge("inspect", "--notes", str(notes_path), "--known-projects-root", str(missing_known))
    assert insp_missing_root.returncode == 0
    assert json.loads(insp_missing_root.stdout)["rename_eligible"] is False
    apply_missing_root = _run_bridge(
        "apply-rename",
        "--notes",
        str(notes_path),
        "--known-projects-root",
        str(missing_known),
        "--confirm-no-external-refs",
    )
    assert apply_missing_root.returncode == 1
    assert json.loads(apply_missing_root.stdout)["error_code"] == "external_project_scan_failed"

    malformed_src_projects = tmp_path / "malformed_src_projects"
    (malformed_src_projects / "HalfBroken").mkdir(parents=True)
    (malformed_src_projects / "HalfBroken" / "project.json").write_text(
        json.dumps({"project_id": "p_half", "sources": [{"source_id": "s1", "import_mode": "linked", "locator": {}}]}),
        encoding="utf-8",
    )
    apply_malformed_src = _run_bridge(
        "apply-rename",
        "--notes",
        str(notes_path),
        "--known-projects-root",
        str(malformed_src_projects),
        "--confirm-no-external-refs",
    )
    assert apply_malformed_src.returncode == 1
    assert json.loads(apply_malformed_src.stdout)["error_code"] == "external_project_scan_failed"

    # Valid copied-mode project (Core real field project_relative_path + legacy relative_path compat) does NOT block renaming
    copied_only_projects = tmp_path / "copied_only_projects"
    (copied_only_projects / "CopiedProj").mkdir(parents=True)
    (copied_only_projects / "CopiedProj" / "project.json").write_text(
        json.dumps(
            {
                "project_id": "p_copied",
                "sources": [
                    {"source_id": "s1", "import_mode": "copied", "locator": {"project_relative_path": "sources/a.mp4"}},
                    {"source_id": "s2", "import_mode": "copied", "locator": {"relative_path": "sources/legacy_b.mp4"}},
                ],
            }
        ),
        encoding="utf-8",
    )
    insp_copied = _run_bridge("inspect", "--notes", str(notes_path), "--known-projects-root", str(copied_only_projects))
    assert insp_copied.returncode == 0
    assert json.loads(insp_copied.stdout)["rename_eligible"] is True

    # 5. P1-8: Under simulated Windows CP1252 pipe (PYTHONUTF8=0, PYTHONIOENCODING=cp1252), CLI reconfigures UTF-8 stdio
    cp_res = _run_bridge(
        "build-index",
        "--notes",
        str(notes_path),
        env_override={"PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252"},
    )
    assert cp_res.returncode == 0, cp_res.stderr
    cp_data = json.loads(cp_res.stdout)
    assert cp_data["ok"] is True
    assert "素材整理结果" in cp_data["material_index_path"]


def test_audio_driven_cam2_flip_and_no_audio_sync_group_exclusion(tmp_path: Path) -> None:
    media_root = tmp_path / "flip_media"
    (media_root / "Cam1").mkdir(parents=True)
    (media_root / "Cam2").mkdir(parents=True)
    c1 = media_root / "Cam1" / "C0010.mp4"
    c2 = media_root / "Cam2" / "C4010.mp4"
    b1 = media_root / "Cam1" / "C0011.mp4"
    b2 = media_root / "Cam2" / "C4011.mp4"
    for p, content in ((c1, b"cam1_wide"), (c2, b"cam2_tele_audio"), (b1, b"broll_c1"), (b2, b"broll_c2")):
        p.write_bytes(content)

    notes = {
        "format": "local-material-notes",
        "schema_version": 2,
        "project_id": "proj_flip",
        "exported_at": "2026-12-02T10:00:00Z",
        "root": {"name": "flip_media", "absolute_path": str(media_root)},
        "sync_groups": [
            {
                "group_id": "sg_flip",
                "group_no": 1,
                "content_label": "长焦收声访谈",
                "camera_sides": [["a_c1"], ["a_c2"]],
                "main_asset_ids": ["a_c1"],
                "aux_asset_ids": ["a_c2"],
            },
            {
                "group_id": "sg_no_audio",
                "group_no": 2,
                "content_label": "双机空镜对轨",
                "camera_sides": [["a_b1"], ["a_b2"]],
                "main_asset_ids": ["a_b1"],
                "aux_asset_ids": ["a_b2"],
            },
        ],
        "assets": [
            {
                "asset_id": "a_c1",
                "relative_path": "Cam1/C0010.mp4",
                "filename": "C0010.mp4",
                "camera_stem": "C0010",
                "media_type": "video",
                "size_bytes": c1.stat().st_size,
                "role": "main",  # Intentionally stale: Cam2 has is_audio_main=True!
                "sync_group_id": "sg_flip",
                "usage": "none",
                "is_audio_main": False,
                "dialect": False,
                "shot_size": "全景",
                "content_label": "长焦收声访谈",
                "user_note": "机位1广角无麦",
            },
            {
                "asset_id": "a_c2",
                "relative_path": "Cam2/C4010.mp4",
                "filename": "C4010.mp4",
                "camera_stem": "C4010",
                "media_type": "video",
                "size_bytes": c2.stat().st_size,
                "role": "aux",  # Intentionally stale: must auto-flip to main!
                "sync_group_id": "sg_flip",
                "usage": "audio",
                "is_audio_main": True,
                "dialect": False,
                "shot_size": "近景",
                "content_label": "长焦收声访谈",
                "user_note": "机位2长焦收声",
            },
            {
                "asset_id": "a_b1",
                "relative_path": "Cam1/C0011.mp4",
                "filename": "C0011.mp4",
                "camera_stem": "C0011",
                "media_type": "video",
                "size_bytes": b1.stat().st_size,
                "role": "main",
                "sync_group_id": "sg_no_audio",
                "usage": "broll",
                "is_audio_main": False,
                "dialect": False,
                "shot_size": "",
                "content_label": "双机空镜对轨",
                "user_note": "无收声参考组A",
            },
            {
                "asset_id": "a_b2",
                "relative_path": "Cam2/C4011.mp4",
                "filename": "C4011.mp4",
                "camera_stem": "C4011",
                "media_type": "video",
                "size_bytes": b2.stat().st_size,
                "role": "aux",
                "sync_group_id": "sg_no_audio",
                "usage": "broll",
                "is_audio_main": False,
                "dialect": False,
                "shot_size": "",
                "content_label": "双机空镜对轨",
                "user_note": "无收声参考组B",
            },
        ],
    }
    notes_path = tmp_path / "flip_notes.json"
    notes_path.write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")

    # 1. inspect succeeds with zero conflicts
    insp = _run_bridge("inspect", "--notes", str(notes_path))
    assert insp.returncode == 0, insp.stderr
    insp_data = json.loads(insp.stdout)
    assert insp_data["sync_audio_conflicts"] == []
    assert insp_data["rename_eligible"] is True

    # 2. build-index verifies main/aux auto-flip & no-audio group omitted from derived_roughcut_handoff
    bi = _run_bridge("build-index", "--notes", str(notes_path))
    assert bi.returncode == 0, bi.stderr
    idx = json.loads(Path(json.loads(bi.stdout)["material_index_path"]).read_text(encoding="utf-8"))
    handoff = idx["derived_roughcut_handoff"]
    main_ids = {a["asset_id"] for a in handoff["main_asr_assets"]}
    aux_ids = {a["asset_id"] for a in handoff["aux_sync_assets"]}
    assert main_ids & aux_ids == set()
    assert main_ids == {"a_c2"}
    assert aux_ids == {"a_c1"}
    assert len(handoff["explicit_source_pairs"]) == 1
    assert handoff["explicit_source_pairs"][0]["main_asset_id"] == "a_c2"
    assert handoff["explicit_source_pairs"][0]["auxiliary_asset_id"] == "a_c1"
    # No-audio group stays in top-level sync_groups, omitted from handoff
    top_gids = {g["group_id"]: g for g in idx["sync_groups"]}
    assert "sg_no_audio" in top_gids and top_gids["sg_no_audio"]["classification"] == "no_audio"
    assert all(p["sync_group_id"] != "sg_no_audio" for p in handoff["explicit_source_pairs"])
    assert all(a["sync_group_id"] != "sg_no_audio" for a in handoff["aux_sync_assets"])

    # 3. apply-rename renames Cam2 as -收声-主轨 and Cam1 as -副轨
    ap = _run_bridge("apply-rename", "--notes", str(notes_path), "--confirm-no-external-refs")
    assert ap.returncode == 0, ap.stderr
    ap_data = json.loads(ap.stdout)
    assert (media_root / "Cam2" / "C4010 长焦收声访谈-近景-收声-主轨.mp4").is_file()
    assert (media_root / "Cam1" / "C0010 长焦收声访谈-全景-副轨.mp4").is_file()
    # Both rename_journal.json and rename_map.json record notes_sha256
    jdoc = json.loads(Path(ap_data["rename_journal_path"]).read_text(encoding="utf-8"))
    mdoc = json.loads(Path(ap_data["rename_map_path"]).read_text(encoding="utf-8"))
    assert isinstance(jdoc.get("notes_sha256"), str) and len(jdoc["notes_sha256"]) == 64
    assert mdoc.get("notes_sha256") == jdoc["notes_sha256"]


def test_sync_audio_conflicts_journal_mismatch_legacy_recovery_and_safe_rollback(tmp_path: Path) -> None:
    mnb = _load_bridge()

    # Build a dual-audio conflict fixture & a partial-audio-side conflict fixture
    def _build_conflict_case(sub: str, *, mode: str) -> tuple[Path, Path]:
        root = tmp_path / sub
        (root / "Cam1").mkdir(parents=True)
        (root / "Cam2").mkdir(parents=True)
        f1 = root / "Cam1" / "A1.mp4"
        f2 = root / "Cam1" / "A2.mp4"
        f3 = root / "Cam2" / "B1.mp4"
        for f, b in ((f1, b"a1_data"), (f2, b"a2_data"), (f3, b"b1_data")):
            f.write_bytes(b)
        if mode == "dual":
            sides = [["a1"], ["b1"]]
            assets = [
                {"asset_id": "a1", "relative_path": "Cam1/A1.mp4", "filename": "A1.mp4", "camera_stem": "A1", "media_type": "video", "size_bytes": f1.stat().st_size, "role": "main", "sync_group_id": "sg1", "usage": "audio", "is_audio_main": True, "dialect": False, "shot_size": "", "content_label": "冲突测试", "user_note": ""},
                {"asset_id": "b1", "relative_path": "Cam2/B1.mp4", "filename": "B1.mp4", "camera_stem": "B1", "media_type": "video", "size_bytes": f3.stat().st_size, "role": "aux", "sync_group_id": "sg1", "usage": "audio", "is_audio_main": True, "dialect": False, "shot_size": "", "content_label": "冲突测试", "user_note": ""},
            ]
        else:
            sides = [["a1", "a2"], ["b1"]]
            assets = [
                {"asset_id": "a1", "relative_path": "Cam1/A1.mp4", "filename": "A1.mp4", "camera_stem": "A1", "media_type": "video", "size_bytes": f1.stat().st_size, "role": "main", "sync_group_id": "sg1", "usage": "audio", "is_audio_main": True, "dialect": False, "shot_size": "", "content_label": "半边测试", "user_note": ""},
                {"asset_id": "a2", "relative_path": "Cam1/A2.mp4", "filename": "A2.mp4", "camera_stem": "A2", "media_type": "video", "size_bytes": f2.stat().st_size, "role": "main", "sync_group_id": "sg1", "usage": "none", "is_audio_main": False, "dialect": False, "shot_size": "", "content_label": "半边测试", "user_note": ""},
                {"asset_id": "b1", "relative_path": "Cam2/B1.mp4", "filename": "B1.mp4", "camera_stem": "B1", "media_type": "video", "size_bytes": f3.stat().st_size, "role": "aux", "sync_group_id": "sg1", "usage": "none", "is_audio_main": False, "dialect": False, "shot_size": "", "content_label": "半边测试", "user_note": ""},
            ]
        notes_obj = {
            "format": "local-material-notes",
            "schema_version": 2,
            "project_id": f"proj_{sub}",
            "root": {"name": sub, "absolute_path": str(root)},
            "sync_groups": [{"group_id": "sg1", "group_no": 1, "content_label": "测试组", "camera_sides": sides}],
            "assets": assets,
        }
        np = tmp_path / f"{sub}_notes.json"
        np.write_text(json.dumps(notes_obj, ensure_ascii=False), encoding="utf-8")
        return root, np

    for mode, expected_reason in (("dual", "dual_audio_sides"), ("partial", "partial_audio_side")):
        root_c, notes_c = _build_conflict_case(f"conf_{mode}", mode=mode)
        insp = json.loads(_run_bridge("inspect", "--notes", str(notes_c)).stdout)
        assert insp["rename_eligible"] is False
        assert len(insp["sync_audio_conflicts"]) == 1
        assert insp["sync_audio_conflicts"][0]["reason"] == expected_reason

        for cmd in (
            ["build-index", "--notes", str(notes_c)],
            ["apply-rename", "--notes", str(notes_c), "--dry-run"],
            ["apply-rename", "--notes", str(notes_c), "--confirm-no-external-refs"],
        ):
            r = _run_bridge(*cmd)
            assert r.returncode == 1
            assert json.loads(r.stdout)["error_code"] == "sync_audio_conflict"
        # Disk files untouched
        assert (root_c / "Cam1" / "A1.mp4").is_file()
        assert (root_c / "Cam2" / "B1.mp4").is_file()

    # 2. Swapped notes on recover-rename (both complete & reconcile-index) fails closed BEFORE disk moves!
    media_root, notes_path = _make_sample_fixture(tmp_path / "swapped_case")
    old0 = media_root / "CamA" / "C0001.mp4"
    new0 = media_root / "CamA" / "C0001 人物访谈-近景-收声-主轨__方言.mp4"
    id0 = mnb._file_identity(old0)
    orig_notes = json.loads(notes_path.read_text(encoding="utf-8"))
    orig_sha = mnb._notes_sha256(orig_notes)
    out_dir = media_root / "素材整理结果"
    out_dir.mkdir(parents=True)
    jpath = out_dir / "rename_journal.json"
    jpath.write_text(
        json.dumps(
            {
                "format": "roughcut-rename-journal",
                "schema_version": 2,
                "root": str(media_root),
                "notes_path": str(notes_path),
                "notes_sha256": orig_sha,
                "state": "in_progress",
                "entries": [
                    {
                        "asset_id": "a_a1",
                        "old_relative_path": "CamA/C0001.mp4",
                        "new_relative_path": "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4",
                        "old_path": str(old0),
                        "new_path": str(new0),
                        "identity": id0,
                        "status": "planned",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    swapped = json.loads(notes_path.read_text(encoding="utf-8"))
    swapped["assets"][0]["user_note"] = "被替换后的不同场记"
    swapped_path = tmp_path / "swapped_notes.json"
    swapped_path.write_text(json.dumps(swapped, ensure_ascii=False), encoding="utf-8")

    # Conflicted notes on recover-rename -> sync_audio_conflict BEFORE disk moves
    conf_notes = json.loads(notes_path.read_text(encoding="utf-8"))
    conf_notes["assets"][2]["is_audio_main"] = True  # a_b1 also audio -> dual_audio_sides
    conf_notes_path = tmp_path / "conf_rec_notes.json"
    conf_notes_path.write_text(json.dumps(conf_notes, ensure_ascii=False), encoding="utf-8")
    for mode_arg in ("reconcile-index", "complete"):
        extra = ["--confirm-no-external-refs"] if mode_arg == "complete" else []
        r_cf = _run_bridge("recover-rename", "--journal", str(jpath), "--notes", str(conf_notes_path), "--mode", mode_arg, *extra)
        assert r_cf.returncode == 1
        assert json.loads(r_cf.stdout)["error_code"] == "sync_audio_conflict"
        r_sw = _run_bridge("recover-rename", "--journal", str(jpath), "--notes", str(swapped_path), "--mode", mode_arg, *extra)
        assert r_sw.returncode == 1
        assert json.loads(r_sw.stdout)["error_code"] == "journal_notes_mismatch"
        # Disk file untouched!
        assert old0.is_file() and not new0.exists()

    # 3. Legacy v2 journal (NO notes_sha256): semantic role mismatch rejected, valid notes recovers with needs_reconfirmation!
    legacy_j = json.loads(jpath.read_text(encoding="utf-8"))
    legacy_j.pop("notes_sha256")
    legacy_jpath = out_dir / "legacy_journal.json"
    legacy_jpath.write_text(json.dumps(legacy_j, ensure_ascii=False), encoding="utf-8")

    # Role mismatch on legacy journal (conflict-free flipped audio side) -> journal_notes_mismatch BEFORE moving disk files
    role_swapped = json.loads(notes_path.read_text(encoding="utf-8"))
    role_swapped["assets"][0]["is_audio_main"] = False
    role_swapped["assets"][0]["dialect"] = False
    role_swapped["assets"][1]["is_audio_main"] = False
    role_swapped["assets"][2]["is_audio_main"] = True
    role_swapped["assets"][3]["is_audio_main"] = True
    role_swapped_path = tmp_path / "role_swapped.json"
    role_swapped_path.write_text(json.dumps(role_swapped, ensure_ascii=False), encoding="utf-8")
    r_leg_bad = _run_bridge(
        "recover-rename", "--journal", str(legacy_jpath), "--notes", str(role_swapped_path), "--mode", "complete", "--confirm-no-external-refs"
    )
    assert r_leg_bad.returncode == 1
    assert json.loads(r_leg_bad.stdout)["error_code"] == "journal_notes_mismatch"
    assert old0.is_file() and not new0.exists()

    # Valid matching notes on legacy journal -> succeeds with legacy_notes_unverified & needs_reconfirmation
    r_leg_ok = _run_bridge(
        "recover-rename", "--journal", str(legacy_jpath), "--notes", str(notes_path), "--mode", "complete", "--confirm-no-external-refs"
    )
    assert r_leg_ok.returncode == 0, r_leg_ok.stderr
    leg_out = json.loads(r_leg_ok.stdout)
    assert leg_out["legacy_notes_unverified"] is True
    assert "legacy_journal_missing_notes_sha256" in leg_out["warnings"]
    leg_idx = json.loads(Path(leg_out["material_index_path"]).read_text(encoding="utf-8"))
    assert leg_idx["legacy_notes_unverified"] is True
    assert "legacy_journal_missing_notes_sha256" in leg_idx["warnings"]
    assert all(
        p["confirmation"] == "needs_reconfirmation"
        for p in leg_idx["derived_roughcut_handoff"]["explicit_source_pairs"]
    )
    assert all(
        g["confirmation"] == "needs_reconfirmation"
        for g in leg_idx["derived_roughcut_handoff"]["many_to_many_sync_groups"]
    )

    # 4. rollback-rename ALWAYS restores disk files first, and blocks contradictory handoff!
    # (a) Rollback with conflicted --notes -> disk restored + derived_roughcut_handoff cleared + index_warning
    rb_cf = _run_bridge(
        "rollback-rename",
        "--journal",
        str(legacy_jpath),
        "--notes",
        str(conf_notes_path),
        "--confirm-no-external-refs",
    )
    assert rb_cf.returncode == 0, rb_cf.stderr
    rb_cf_out = json.loads(rb_cf.stdout)
    assert old0.is_file() and not new0.exists()
    assert "index_warning" in rb_cf_out
    idx_cf = json.loads(Path(rb_cf_out["material_index_path"]).read_text(encoding="utf-8"))
    assert idx_cf["derived_roughcut_handoff"] is None
    assert idx_cf["handoff_blocked_reason"] == "sync_audio_conflict"

    # (b) Rollback WITHOUT --notes against a contradictory legacy material_index.json -> restores disk + clears handoff
    os.rename(old0, new0)
    rmap_path = out_dir / "contradict_map.json"
    rmap_path.write_text(
        json.dumps(
            {
                "format": "roughcut-rename-map",
                "schema_version": 2,
                "root": str(media_root),
                "entries": [
                    {
                        "asset_id": "a_a1",
                        "old_relative_path": "CamA/C0001.mp4",
                        "new_relative_path": "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4",
                        "old_path": str(old0),
                        "new_path": str(new0),
                        "identity": id0,
                        "status": "renamed",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # Write a contradictory material_index.json where a_a1 is in BOTH main_asr_assets and aux_sync_assets
    (out_dir / "material_index.json").write_text(
        json.dumps(
            {
                "format": "roughcut-material-index",
                "schema_version": 2,
                "assets": [{"asset_id": "a_a1", "original_relative_path": "CamA/C0001.mp4", "relative_path": "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4"}],
                "sync_groups": [],
                "derived_roughcut_handoff": {
                    "main_asr_assets": [{"asset_id": "a_a1", "relative_path": "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4"}],
                    "aux_sync_assets": [{"asset_id": "a_a1", "relative_path": "CamA/C0001 人物访谈-近景-收声-主轨__方言.mp4"}],
                    "explicit_source_pairs": [],
                    "many_to_many_sync_groups": [],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rb_no_notes = _run_bridge("rollback-rename", "--rename-map", str(rmap_path), "--confirm-no-external-refs")
    assert rb_no_notes.returncode == 0, rb_no_notes.stderr
    rb_no_out = json.loads(rb_no_notes.stdout)
    assert old0.is_file() and not new0.exists()
    assert "index_warning" in rb_no_out
    idx_bad = json.loads(Path(rb_no_out["material_index_path"]).read_text(encoding="utf-8"))
    assert idx_bad["derived_roughcut_handoff"] is None
    assert idx_bad["handoff_blocked_reason"] == "invalid_legacy_handoff"


def test_custom_tags_naming_parity_frontend_backend_and_dialect_cloud_guard(tmp_path: Path) -> None:
    """Verify material-notes.html (Node VM) & material_notes_bridge.py produce byte-for-byte identical names and guard __方言."""
    mnb = _load_bridge()
    media_root = tmp_path / "tag_parity"
    (media_root / "CamA").mkdir(parents=True)
    clip = media_root / "CamA" / "C0100.mp4"
    clip.write_bytes(b"parity_video_bytes")

    # Tricky input: illegal chars in content_label, custom shot_size, custom usage tag, and __方言 injection attempt on non-dialect clip!
    asset = {
        "asset_id": "a_parity",
        "relative_path": "CamA/C0100.mp4",
        "filename": "C0100.mp4",
        "camera_stem": "C0100",
        "media_type": "video",
        "size_bytes": clip.stat().st_size,
        "role": "unassigned",
        "sync_group_id": None,
        "usage": "audio",
        "is_audio_main": True,
        "dialect": False,
        "shot_size": "航拍/全景__方言",
        "custom_usage_tags": ["片头:候选*", "测试__方言"],
        "content_label": "采访:第一段.. ",
        "user_note": "",
    }
    notes = {
        "format": "local-material-notes",
        "schema_version": 2,
        "project_id": "proj_parity",
        "root": {"name": "tag_parity", "absolute_path": str(media_root)},
        "custom_tags": {"usage": ["片头:候选*", "测试__方言"], "shot": ["航拍/全景__方言"]},
        "sync_groups": [],
        "assets": [asset],
    }

    # Backend target filename & material_index.json custom_tags
    assets_by_id = {"a_parity": asset}
    groups_by_id, _, eff_roles, _ = mnb._reconcile_sync_groups(notes, assets_by_id)
    py_target, py_needs = mnb._compute_target_filename(asset, assets_by_id, groups_by_id, {}, effective_roles=eff_roles)
    assert py_needs is False
    assert py_target is not None
    # Exact order: shot_size -> custom_usage_tags -> 收声 -> 主轨
    assert py_target == "C0100 采访第一段-航拍全景-片头候选-测试-收声-主轨.mp4"
    # Non-dialect clip MUST NEVER trigger Core cloud ASR route!
    assert source_filename_declares_cloud(py_target) is False

    idx = mnb._build_material_index(notes, media_root, summary_map={}, active_rel_map={}, renamed_applied=False)
    assert idx["custom_tags"] == {"usage": ["片头候选", "测试"], "shot": ["航拍全景"]}
    assert idx["assets"][0]["custom_usage_tags"] == ["片头候选", "测试"]
    assert idx["assets"][0]["shot_size"] == "航拍全景"

    # Also verify non-dialect asset whose content_label alone ends with __方言 is blocked by backend secondary assertion
    sneaky_broll = dict(asset)
    sneaky_broll.update(
        {
            "asset_id": "a_sneaky",
            "usage": "archive",
            "is_audio_main": False,
            "dialect": False,
            "shot_size": "",
            "custom_usage_tags": [],
            "content_label": "普通资料__方言",
        }
    )
    with pytest.raises(mnb.BridgeError) as exc_sneaky:
        mnb._compute_target_filename(sneaky_broll, {"a_sneaky": sneaky_broll}, {}, {})
    assert exc_sneaky.value.code == "dialect_suffix_reserved"

    # Frontend material-notes.html Node VM parity check (ensureProjectDefaults preserves custom shot_size + buildPredictedName == py_target)
    node_bin = shutil.which("node")
    if node_bin:
        html_text = NOTES_HTML.read_text(encoding="utf-8")
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html_text)
        assert len(scripts) == 1
        node_probe = r"""
const fs = require('fs');
const vm = require('vm');
const scriptSrc = fs.readFileSync(process.argv[1], 'utf8');
const assetIn = JSON.parse(process.argv[2]);
const expectedTarget = process.argv[3];

function extractFn(src, name) {
  const idx = src.indexOf('function ' + name + '(');
  if (idx < 0) throw new Error('Missing function ' + name);
  let depth = 0, started = false, end = -1;
  for (let i = idx; i < src.length; i++) {
    if (src[i] === '{') { depth++; started = true; }
    else if (src[i] === '}') { depth--; if (started && depth === 0) { end = i + 1; break; } }
  }
  if (end < 0) throw new Error('Unclosed function ' + name);
  return src.slice(idx, end);
}

const fns = [
  'esc', 'sanitizeLabel', 'sanitizeTagLabel', 'extOf',
  'effectiveContentLabel', 'effectiveNoteExists', 'buildPredictedName',
  'ensureCacheCustomTags', 'mergeTagList', 'ensureSyncSides', 'reconcileSyncGroup',
  'syncDerivedTags', 'ensureProjectDefaults',
].map(n => extractFn(scriptSrc, n)).join('\n');

const sandbox = {
  BUILTIN_USAGES: ['收声','方言','空镜','资料','不用'],
  SHOTS: ['远景','全景','中景','近景','特写'],
  cache: { projects: [], last: null, custom_tags: { usage: [], shot: [] } },
  p: null,
  assetById: id => (sandbox.p ? sandbox.p.assets.find(a => a.asset_id === id) : null),
  syncGroupById: id => (sandbox.p && sandbox.p.sync_groups ? sandbox.p.sync_groups.find(g => g.group_id === id) : null),
  toast: () => {},
};
vm.createContext(sandbox);
vm.runInContext(fns, sandbox);

const proj = {
  project_id: 'proj_parity',
  root_name: 'tag_parity',
  custom_tags: { usage: [], shot: [] },
  sync_groups: [],
  assets: [JSON.parse(JSON.stringify(assetIn))],
};
sandbox.p = proj;
sandbox.ensureProjectDefaults(proj);

// Custom shot_size MUST survive reload/defaults and auto-register into proj.custom_tags.shot!
if (proj.assets[0].shot_size !== '航拍全景') {
  throw new Error('ensureProjectDefaults dropped or mis-sanitized custom shot_size: ' + proj.assets[0].shot_size);
}
if (!proj.custom_tags.shot.includes('航拍全景')) {
  throw new Error('ensureProjectDefaults must register custom shot_size into proj.custom_tags.shot');
}
if (JSON.stringify(proj.assets[0].custom_usage_tags) !== JSON.stringify(['片头候选', '测试'])) {
  throw new Error('custom_usage_tags sanitization mismatch: ' + JSON.stringify(proj.assets[0].custom_usage_tags));
}
const pred = sandbox.buildPredictedName(proj.assets[0]);
if (pred.text !== expectedTarget) {
  throw new Error('Frontend/Backend filename parity mismatch: JS=' + pred.text + ' vs PY=' + expectedTarget);
}
console.log('PARITY_OK');
"""
        tmp_js = tmp_path / "material_notes_script.js"
        tmp_js.write_text(scripts[0], encoding="utf-8")
        proc = subprocess.run(
            [node_bin, "-e", node_probe, str(tmp_js), json.dumps(asset, ensure_ascii=False), py_target],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert proc.stdout.strip() == "PARITY_OK"


def test_sync_group_append_merges_same_camera_side_and_triggers_partial_audio_conflict(tmp_path: Path) -> None:
    """Appending a clip from an existing camera merges into that camera's side instead of splitting into a 3rd side."""
    node_bin = shutil.which("node")
    assert node_bin, "node is required to test material-notes.html sync-group append behavior"

    html_text = NOTES_HTML.read_text(encoding="utf-8")
    scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html_text)
    assert len(scripts) == 1

    node_probe = r"""
const fs = require('fs');
const vm = require('vm');
const scriptSrc = fs.readFileSync(process.argv[1], 'utf8');

function extractFn(src, name) {
  const idx = src.indexOf('function ' + name + '(');
  if (idx < 0) throw new Error('Missing function ' + name);
  let depth = 0, started = false, end = -1;
  for (let i = idx; i < src.length; i++) {
    if (src[i] === '{') { depth++; started = true; }
    else if (src[i] === '}') { depth--; if (started && depth === 0) { end = i + 1; break; } }
  }
  if (end < 0) throw new Error('Unclosed function ' + name);
  return src.slice(idx, end);
}

const fns = [
  'parent', 'makeFolders', 'analyzeSelection', 'assetInColumnFolder', 'columnSlotId',
  'ensureSyncSides', 'reconcileSyncGroup', 'removeAssetFromSync', 'nextSyncNo', 'doSyncBind',
].map(n => extractFn(scriptSrc, n)).join('\n');

const toasts = [];
const els = {
  'note': { value: '', dataset: {} },
  'content-input': { value: '晨间访谈' },
};
let uuidSeq = 1;
const sandbox = {
  cmp: new Intl.Collator('zh-Hans-CN', { numeric: true, sensitivity: 'base' }),
  folders: new Map(),
  p: null,
  $: id => els[id] || { value: '', dataset: {} },
  uuid: () => String(uuidSeq++),
  assetById: id => (sandbox.p ? sandbox.p.assets.find(a => a.asset_id === id) : null),
  syncGroupById: id => (sandbox.p && sandbox.p.sync_groups ? sandbox.p.sync_groups.find(g => g.group_id === id) : null),
  toast: msg => toasts.push(msg),
  save: () => {},
  advanceColumns: () => {},
};
vm.createContext(sandbox);
vm.runInContext(fns, sandbox);

function makeProj(colFolders) {
  const proj = {
    project_id: 'proj_append',
    root_name: 'shoot_root',
    sync_groups: [],
    columns: colFolders.map((f, idx) => ({ id: 'c' + (idx + 1), folder: f, sel: [] })),
    assets: [
      { asset_id: 'a1', relative_path: 'Cam1/A001.mp4', filename: 'A001.mp4', camera_stem: 'A001', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '' },
      { asset_id: 'b1', relative_path: 'Cam2/B001.mp4', filename: 'B001.mp4', camera_stem: 'B001', role: 'unassigned', sync_group_id: null, is_audio_main: true, content_label: '', user_note: '' },
      { asset_id: 'b2', relative_path: 'Cam2/B002.mp4', filename: 'B002.mp4', camera_stem: 'B002', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '' },
      { asset_id: 'c1', relative_path: 'Cam3/C001.mp4', filename: 'C001.mp4', camera_stem: 'C001', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '' },
    ],
  };
  sandbox.p = proj;
  sandbox.makeFolders();
  return proj;
}

// Case 1: Dedicated camera folder columns (Cam1, Cam2, Cam3)
const proj1 = makeProj(['Cam1', 'Cam2', 'Cam3']);
proj1.columns[0].sel = ['a1'];
proj1.columns[1].sel = ['b1'];
sandbox.doSyncBind();
if (proj1.sync_groups.length !== 1) throw new Error('Expected 1 sync group');
const g1 = proj1.sync_groups[0];
if (JSON.stringify(g1.camera_sides) !== JSON.stringify([['a1'], ['b1']])) {
  throw new Error('Unexpected initial camera_sides: ' + JSON.stringify(g1.camera_sides));
}

// Append A1 (Cam1) + B2 (Cam2, non-audio) -> B2 MUST merge into Cam2 side ['b1', 'b2']!
proj1.columns[0].sel = ['a1'];
proj1.columns[1].sel = ['b2'];
proj1.columns[2].sel = [];
sandbox.doSyncBind();
if (JSON.stringify(g1.camera_sides) !== JSON.stringify([['a1'], ['b1', 'b2']])) {
  throw new Error('Cam2 append split into separate side instead of merging: ' + JSON.stringify(g1.camera_sides));
}
if (g1.partial_audio_side !== true) {
  throw new Error('Expected partial_audio_side === true after appending non-audio clip to audio camera side');
}

// Snapshot for backend inspect / build-index verification BEFORE adding Cam3
const exportedForBridge = JSON.parse(JSON.stringify(proj1));

// Appending a genuinely distinct 3rd camera (Cam3/C001.mp4) MUST create a 3rd side
proj1.columns[0].sel = ['a1'];
proj1.columns[1].sel = [];
proj1.columns[2].sel = ['c1'];
sandbox.doSyncBind();
if (JSON.stringify(g1.camera_sides) !== JSON.stringify([['a1'], ['b1', 'b2'], ['c1']])) {
  throw new Error('Distinct 3rd camera failed to create 3rd side: ' + JSON.stringify(g1.camera_sides));
}

// Case 2: __ALL__ columns fallback (still merges same camera column slot)
const proj2 = makeProj(['__ALL__', '__ALL__']);
proj2.columns[0].sel = ['a1'];
proj2.columns[1].sel = ['b1'];
sandbox.doSyncBind();
proj2.columns[0].sel = ['a1'];
proj2.columns[1].sel = ['b2'];
sandbox.doSyncBind();
if (JSON.stringify(proj2.sync_groups[0].camera_sides) !== JSON.stringify([['a1'], ['b1', 'b2']])) {
  throw new Error('__ALL__ fallback failed to merge same-folder camera side: ' + JSON.stringify(proj2.sync_groups[0].camera_sides));
}
if (proj2.sync_groups[0].partial_audio_side !== true) {
  throw new Error('Expected partial_audio_side === true in __ALL__ fallback');
}

// Case 3: Round 2 P1 — Switching Cam 2 from Cam2/Card1 to Cam2/Card2 and appending non-audio B2 MUST merge into Cam 2's side!
const proj3 = {
  project_id: 'proj_card_switch',
  root_name: 'shoot_root',
  sync_groups: [],
  columns: [
    { id: 'c1', folder: 'Cam1', sel: ['a1'] },
    { id: 'c2', folder: 'Cam2/Card1', sel: ['b1'] },
  ],
  assets: [
    { asset_id: 'a1', relative_path: 'Cam1/A001.mp4', filename: 'A001.mp4', camera_stem: 'A001', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '' },
    { asset_id: 'b1', relative_path: 'Cam2/Card1/B001.mp4', filename: 'B001.mp4', camera_stem: 'B001', role: 'unassigned', sync_group_id: null, is_audio_main: true, content_label: '', user_note: '' },
    { asset_id: 'b2', relative_path: 'Cam2/Card2/B002.mp4', filename: 'B002.mp4', camera_stem: 'B002', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '' },
  ],
};
sandbox.p = proj3;
sandbox.makeFolders();
sandbox.doSyncBind();
// Switch column 2 to Cam2/Card2 and append A1 + B2
proj3.columns[1].folder = 'Cam2/Card2';
proj3.columns[0].sel = ['a1'];
proj3.columns[1].sel = ['b2'];
sandbox.doSyncBind();
if (JSON.stringify(proj3.sync_groups[0].camera_sides) !== JSON.stringify([['a1'], ['b1', 'b2']])) {
  throw new Error('Card-switch append split Cam 2 into two sides: ' + JSON.stringify(proj3.sync_groups[0].camera_sides));
}
if (proj3.sync_groups[0].partial_audio_side !== true) {
  throw new Error('Expected partial_audio_side === true after Cam 2 card-switch append');
}

// Case 4: Round 2 P1 — Both columns pointing at shared root folder '' MUST still track column slot & trigger partial_audio_side!
const proj4 = {
  project_id: 'proj_shared_root',
  root_name: 'shoot_root',
  sync_groups: [],
  columns: [
    { id: 'c1', folder: '', sel: ['r1'] },
    { id: 'c2', folder: '', sel: ['r2'] },
  ],
  assets: [
    { asset_id: 'r1', relative_path: 'A001.mp4', filename: 'A001.mp4', camera_stem: 'A001', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '' },
    { asset_id: 'r2', relative_path: 'B001.mp4', filename: 'B001.mp4', camera_stem: 'B001', role: 'unassigned', sync_group_id: null, is_audio_main: true, content_label: '', user_note: '' },
    { asset_id: 'r3', relative_path: 'B002.mp4', filename: 'B002.mp4', camera_stem: 'B002', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '' },
  ],
};
sandbox.p = proj4;
sandbox.makeFolders();
sandbox.doSyncBind();
proj4.columns[0].sel = ['r1'];
proj4.columns[1].sel = ['r3'];
sandbox.doSyncBind();
if (JSON.stringify(proj4.sync_groups[0].camera_sides) !== JSON.stringify([['r1'], ['r2', 'r3']])) {
  throw new Error('Shared-root append split column 2 into two sides: ' + JSON.stringify(proj4.sync_groups[0].camera_sides));
}
if (proj4.sync_groups[0].partial_audio_side !== true) {
  throw new Error('Expected partial_audio_side === true on shared-root column 2 append');
}

// Case 5: Round 3 P1 — Export after binding Col 1 (c1) & Col 3 (c3), then re-import with rebuilt 2-column layout (c1, c2)
// where old Cam3 lands in Col 2 (c2) -> appending non-audio B2 from Cam3 MUST STILL merge into side 1 and trigger partial_audio_side!
const proj5 = {
  project_id: 'proj_reimport_c3',
  root_name: 'shoot_root',
  sync_groups: [
    {
      group_id: 'sg-reimp',
      group_no: 1,
      content_label: '重导测试',
      camera_sides: [['a1'], ['b1']],
      camera_side_cols: ['c1', 'c3'],
      main_asset_ids: ['b1'],
      aux_asset_ids: ['a1'],
      note: '',
    },
  ],
  columns: [
    { id: 'c1', folder: 'Cam1', sel: ['a1'] },
    { id: 'c2', folder: 'Cam3', sel: ['b2'] },
  ],
  assets: [
    { asset_id: 'a1', relative_path: 'Cam1/A001.mp4', filename: 'A001.mp4', camera_stem: 'A001', role: 'aux', sync_group_id: 'sg-reimp', is_audio_main: false, content_label: '重导测试', user_note: '' },
    { asset_id: 'b1', relative_path: 'Cam3/B001.mp4', filename: 'B001.mp4', camera_stem: 'B001', role: 'main', sync_group_id: 'sg-reimp', is_audio_main: true, content_label: '重导测试', user_note: '' },
    { asset_id: 'b2', relative_path: 'Cam3/B002.mp4', filename: 'B002.mp4', camera_stem: 'B002', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '' },
  ],
};
sandbox.p = proj5;
sandbox.makeFolders();
sandbox.doSyncBind();
if (JSON.stringify(proj5.sync_groups[0].camera_sides) !== JSON.stringify([['a1'], ['b1', 'b2']])) {
  throw new Error('Round 3 P1 failed: re-imported c1+c3 group split Cam3 into 3rd side: ' + JSON.stringify(proj5.sync_groups[0].camera_sides));
}
if (proj5.sync_groups[0].partial_audio_side !== true) {
  throw new Error('Round 3 P1 failed: expected partial_audio_side === true after re-imported c3 append');
}
if (JSON.stringify(proj5.sync_groups[0].camera_side_cols) !== JSON.stringify(['c1', 'c2'])) {
  throw new Error('Round 3 P1 failed: expected camera_side_cols re-pinned to [c1, c2], got ' + JSON.stringify(proj5.sync_groups[0].camera_side_cols));
}

console.log(JSON.stringify(exportedForBridge));
"""
    tmp_js = tmp_path / "material_notes_append.js"
    tmp_js.write_text(scripts[0], encoding="utf-8")
    proc = subprocess.run(
        [node_bin, "-e", node_probe, str(tmp_js)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    proj_after = json.loads(proc.stdout)

    # Feed exported project JSON into material_notes_bridge.py inspect & build-index -> MUST fail closed with sync_audio_conflict!
    media_root = tmp_path / "shoot_root"
    for rel in ("Cam1/A001.mp4", "Cam2/B001.mp4", "Cam2/B002.mp4", "Cam3/C001.mp4"):
        p_file = media_root / rel
        p_file.parent.mkdir(parents=True, exist_ok=True)
        p_file.write_bytes(b"clip_" + rel.encode("utf-8"))

    notes_payload = {
        "format": "local-material-notes",
        "schema_version": 2,
        "project_id": proj_after["project_id"],
        "root": {"name": media_root.name, "absolute_path": str(media_root)},
        "sync_groups": proj_after["sync_groups"],
        "assets": [
            {
                **a,
                "media_type": "video",
                "size_bytes": (media_root / a["relative_path"]).stat().st_size,
                "usage": "audio" if a["is_audio_main"] else "",
                "dialect": False,
                "shot_size": "",
                "custom_usage_tags": [],
            }
            for a in proj_after["assets"]
        ],
    }
    notes_path = tmp_path / "material-notes.json"
    notes_path.write_text(json.dumps(notes_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # inspect reports partial_audio_side conflict & rename_eligible=False; build-index & apply-rename fail closed (exit 1)
    res_insp = _run_bridge("inspect", "--notes", str(notes_path))
    assert res_insp.returncode == 0, res_insp.stderr
    insp = json.loads(res_insp.stdout)
    assert insp["rename_eligible"] is False
    assert any(
        c.get("reason") == "partial_audio_side" and c.get("camera_sides") == [["a1"], ["b1", "b2"]]
        for c in insp["sync_audio_conflicts"]
    )

    res_idx = _run_bridge("build-index", "--notes", str(notes_path))
    assert res_idx.returncode == 1, f"build-index must fail closed on partial_audio_side: {res_idx.stdout} {res_idx.stderr}"
    err = json.loads(res_idx.stdout)
    assert err["error_code"] == "sync_audio_conflict"
    assert any(c.get("reason") == "partial_audio_side" for c in err["details"]["sync_audio_conflicts"])


def test_material_notes_selection_navigation_and_sync_guards(tmp_path: Path) -> None:
    """Verify no auto-select item #1, strict active target, todo-hidden nav, monotonic col IDs, and fail-closed sync."""
    node_bin = shutil.which("node")
    assert node_bin, "node is required to test material-notes.html selection and sync logic"

    html_text = NOTES_HTML.read_text(encoding="utf-8")
    assert "if(!col.sel.length&&items.length)col.sel=[items[0].asset_id]" not in html_text
    assert "dataset.draft" not in html_text
    scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html_text)
    assert len(scripts) == 1

    node_probe = r"""
const fs = require('fs');
const vm = require('vm');
const scriptSrc = fs.readFileSync(process.argv[1], 'utf8');

function extractFn(src, name) {
  const idx = src.indexOf('function ' + name + '(');
  if (idx < 0) throw new Error('Missing function ' + name);
  let depth = 0, started = false, end = -1;
  for (let i = idx; i < src.length; i++) {
    if (src[i] === '{') { depth++; started = true; }
    else if (src[i] === '}') { depth--; if (started && depth === 0) { end = i + 1; break; } }
  }
  if (end < 0) throw new Error('Unclosed function ' + name);
  return src.slice(idx, end);
}

const fns = [
  'parent', 'makeFolders', 'columnSlotId', 'nextColumnId', 'assetInColumnFolder',
  'captureText', 'fileTime', 'sortTimestamp', 'compareByOrder',
  'isBatchMode', 'getActiveTargets', 'resolveNavTargets',
  'analyzeSelection', 'resolveAppendResolution',
  'ensureSyncSides', 'reconcileSyncGroup', 'removeAssetFromSync', 'nextSyncNo', 'doSyncBind',
].map(n => extractFn(scriptSrc, n)).join('\n');

const toasts = [];
const els = {
  'note': { value: '', dataset: {} },
  'content-input': { value: '无关输入框内容' },
};
let uuidSeq = 1;
const sandbox = {
  cmp: new Intl.Collator('zh-Hans-CN', { numeric: true, sensitivity: 'base' }),
  folders: new Map(),
  p: null,
  active: null,
  activeColIdx: 0,
  colVisible: [],
  $: id => els[id] || { value: '', dataset: {} },
  uuid: () => String(uuidSeq++),
  assetById: id => (sandbox.p ? sandbox.p.assets.find(a => a.asset_id === id) : null),
  syncGroupById: id => (sandbox.p && sandbox.p.sync_groups ? sandbox.p.sync_groups.find(g => g.group_id === id) : null),
  current: () => sandbox.assetById(sandbox.active),
  toast: msg => toasts.push(msg),
  save: () => {},
  advanceColumns: cols => {
    cols.forEach(ci => { if (sandbox.p.columns[ci]) sandbox.p.columns[ci].sel = []; });
  },
};
vm.createContext(sandbox);
vm.runInContext(fns, sandbox);

// 1. Multi-group mixed selection MUST fail closed without tearing down existing groups
const proj = {
  project_id: 'proj_guards',
  root_name: 'root',
  columns: [
    { id: 'c1', folder: 'CamA', sort: 'date_asc', filter: 'all', sel: ['a1'] },
    { id: 'c2', folder: 'CamB', sort: 'date_asc', filter: 'all', sel: ['b2'] },
  ],
  sync_groups: [
    { group_id: 'sg1', group_no: 1, content_label: '场次1', camera_sides: [['a1'], ['b1']], camera_side_cols: ['c1', 'c2'], main_asset_ids: ['a1'], aux_asset_ids: ['b1'], note: '' },
    { group_id: 'sg2', group_no: 2, content_label: '场次2', camera_sides: [['a2'], ['b2']], camera_side_cols: ['c1', 'c2'], main_asset_ids: ['a2'], aux_asset_ids: ['b2'], note: '' },
  ],
  assets: [
    { asset_id: 'a1', relative_path: 'CamA/A01.mp4', filename: 'A01.mp4', camera_stem: 'A01', role: 'main', sync_group_id: 'sg1', is_audio_main: true, content_label: '场次1', user_note: '', last_modified_ms: 1000 },
    { asset_id: 'a2', relative_path: 'CamA/A02.mp4', filename: 'A02.mp4', camera_stem: 'A02', role: 'main', sync_group_id: 'sg2', is_audio_main: true, content_label: '场次2', user_note: '', last_modified_ms: 2000 },
    { asset_id: 'a3', relative_path: 'CamA/A03.mp4', filename: 'A03.mp4', camera_stem: 'A03', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '', last_modified_ms: 3000 },
    { asset_id: 'b1', relative_path: 'CamB/B01.mp4', filename: 'B01.mp4', camera_stem: 'B01', role: 'aux', sync_group_id: 'sg1', is_audio_main: false, content_label: '场次1', user_note: '', last_modified_ms: 1000 },
    { asset_id: 'b2', relative_path: 'CamB/B02.mp4', filename: 'B02.mp4', camera_stem: 'B02', role: 'aux', sync_group_id: 'sg2', is_audio_main: false, content_label: '场次2', user_note: '', last_modified_ms: 2000 },
    { asset_id: 'b3', relative_path: 'CamB/B03.mp4', filename: 'B03.mp4', camera_stem: 'B03', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '', last_modified_ms: 3000 },
  ],
};
sandbox.p = proj;
sandbox.makeFolders();
sandbox.active = 'a1';
sandbox.doSyncBind();
if (proj.sync_groups.length !== 2 || proj.assets[0].sync_group_id !== 'sg1' || proj.assets[4].sync_group_id !== 'sg2') {
  throw new Error('Multi-group selection tore down existing sync groups!');
}

// 2. Append MUST NOT overwrite existing group's content_label with unrelated #content-input
proj.columns[0].sel = ['a1'];
proj.columns[1].sel = ['b3'];
sandbox.active = 'b3';
sandbox.doSyncBind();
if (proj.sync_groups[0].content_label !== '场次1') {
  throw new Error('Append overwrote existing group content_label: ' + proj.sync_groups[0].content_label);
}
if (proj.columns[0].sel.length !== 0 || proj.columns[1].sel.length !== 0) {
  throw new Error('advanceColumns must clear bound column selections without auto-selecting next');
}

// 3. Monotonic nextColumnId skips closed/historical camera_side_cols
proj.columns = [{ id: 'c1', folder: '', sort: 'date_asc', filter: 'all', sel: [] }];
const nid = sandbox.nextColumnId();
if (nid !== 'c3') throw new Error('Expected nextColumnId to be c3 (skipping historical c2), got ' + nid);

// 4. Shared root after closing c2 and reopening c3 MUST fail closed as ambiguous_shared_dir (never fabricate 3rd side)
const projShared = {
  project_id: 'proj_shared_closed',
  root_name: 'root',
  columns: [
    { id: 'c1', folder: '', sort: 'date_asc', filter: 'all', sel: ['r1'] },
    { id: 'c3', folder: '', sort: 'date_asc', filter: 'all', sel: ['r3'] },
  ],
  sync_groups: [
    { group_id: 'sg_sh', group_no: 1, content_label: '同目录', camera_sides: [['r1'], ['r2']], camera_side_cols: ['c1', 'c2'], main_asset_ids: ['r1'], aux_asset_ids: ['r2'], note: '' },
  ],
  assets: [
    { asset_id: 'r1', relative_path: 'A1.mp4', filename: 'A1.mp4', camera_stem: 'A1', role: 'main', sync_group_id: 'sg_sh', is_audio_main: true, content_label: '同目录', user_note: '', last_modified_ms: 1000 },
    { asset_id: 'r2', relative_path: 'B1.mp4', filename: 'B1.mp4', camera_stem: 'B1', role: 'aux', sync_group_id: 'sg_sh', is_audio_main: false, content_label: '同目录', user_note: '', last_modified_ms: 1500 },
    { asset_id: 'r3', relative_path: 'B2.mp4', filename: 'B2.mp4', camera_stem: 'B2', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '', last_modified_ms: 2000 },
  ],
};
sandbox.p = projShared;
sandbox.makeFolders();
const resAmb = sandbox.resolveAppendResolution(projShared.sync_groups[0], sandbox.analyzeSelection().sides);
if (resAmb.ok !== false || resAmb.reason !== 'ambiguous_shared_dir') {
  throw new Error('Expected ambiguous_shared_dir, got ' + JSON.stringify(resAmb));
}
sandbox.doSyncBind();
if (projShared.sync_groups[0].camera_sides.length !== 2 || projShared.assets[2].sync_group_id !== null) {
  throw new Error('doSyncBind fabricated 3rd side on ambiguous shared root!');
}

// 5. getActiveTargets strictly targets active when active is not in col.sel (no silent item-#1 mutation)
sandbox.p = proj;
sandbox.makeFolders();
proj.columns = [
  { id: 'c1', folder: 'CamA', sort: 'date_asc', filter: 'todo', sel: ['a1', 'a2'] },
];
sandbox.activeColIdx = 0;
sandbox.active = 'a3';
if (sandbox.isBatchMode() !== false) throw new Error('isBatchMode must be false when active is not in col.sel');
const tgts = sandbox.getActiveTargets();
if (tgts.length !== 1 || tgts[0].asset_id !== 'a3') {
  throw new Error('getActiveTargets leaked stale col.sel instead of active: ' + JSON.stringify(tgts.map(x => x.asset_id)));
}

// 6. resolveNavTargets on hidden active (e.g., organized in todo mode) resolves true neighbors, never wrapping to item #1
sandbox.colVisible = [[proj.assets[0], proj.assets[2]]]; // a1 (1000), a3 (3000); a2 (2000) hidden!
sandbox.active = 'a2';
const navMid = sandbox.resolveNavTargets();
if (!navMid.prev || navMid.prev.asset_id !== 'a1' || !navMid.next || navMid.next.asset_id !== 'a3') {
  throw new Error('Hidden middle active nav mismatch: ' + JSON.stringify(navMid));
}
// Hidden last item (3000) when only a1 (1000) visible -> prev=a1, next=null (NEVER wraps to a1 as next!)
sandbox.colVisible = [[proj.assets[0]]];
sandbox.active = 'a3';
const navEnd = sandbox.resolveNavTargets();
if (!navEnd.prev || navEnd.prev.asset_id !== 'a1' || navEnd.next !== null) {
  throw new Error('Hidden end active must not wrap to first item: ' + JSON.stringify(navEnd));
}

// 7. Unchecked 3rd column note MUST NOT leak into newly bound group of columns 1 & 2
const projNoteGuard = {
  project_id: 'proj_note_guard',
  root_name: 'root',
  columns: [
    { id: 'c1', folder: 'CamA', sort: 'date_asc', filter: 'all', sel: ['n1'] },
    { id: 'c2', folder: 'CamB', sort: 'date_asc', filter: 'all', sel: ['n2'] },
    { id: 'c3', folder: 'CamC', sort: 'date_asc', filter: 'all', sel: [] },
  ],
  sync_groups: [],
  assets: [
    { asset_id: 'n1', relative_path: 'CamA/N1.mp4', filename: 'N1.mp4', camera_stem: 'N1', role: 'unassigned', sync_group_id: null, is_audio_main: true, content_label: '', user_note: '', last_modified_ms: 1000 },
    { asset_id: 'n2', relative_path: 'CamB/N2.mp4', filename: 'N2.mp4', camera_stem: 'N2', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '', last_modified_ms: 1000 },
    { asset_id: 'n3', relative_path: 'CamC/N3.mp4', filename: 'N3.mp4', camera_stem: 'N3', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '第三栏独立备注', last_modified_ms: 1000 },
  ],
};
sandbox.p = projNoteGuard;
sandbox.makeFolders();
sandbox.active = 'n3';
els['note'].value = '第三栏独立备注';
sandbox.doSyncBind();
if (projNoteGuard.sync_groups.length !== 1 || projNoteGuard.sync_groups[0].note !== '' || projNoteGuard.assets[0].user_note !== '' || projNoteGuard.assets[1].user_note !== '') {
  throw new Error('Unchecked 3rd column note leaked into bound group: ' + JSON.stringify(projNoteGuard.sync_groups[0]));
}
els['note'].value = '';

// 8. Two columns selecting different members of the SAME existing camera side MUST fail closed without duplicating member across sides
const projSameSide = {
  project_id: 'proj_same_side',
  root_name: 'root',
  columns: [
    { id: 'c1', folder: 'CamA', sort: 'date_asc', filter: 'all', sel: ['s1'] },
    { id: 'c2', folder: 'CamA', sort: 'date_asc', filter: 'all', sel: ['s2'] },
    { id: 'c3', folder: 'CamC', sort: 'date_asc', filter: 'all', sel: ['s4'] },
  ],
  sync_groups: [
    { group_id: 'sg_ss', group_no: 1, content_label: '同边测试', camera_sides: [['s1', 's2'], ['s3']], camera_side_cols: ['c1', 'c2'], main_asset_ids: ['s1', 's2'], aux_asset_ids: ['s3'], note: '' },
  ],
  assets: [
    { asset_id: 's1', relative_path: 'CamA/S1.mp4', filename: 'S1.mp4', camera_stem: 'S1', role: 'main', sync_group_id: 'sg_ss', is_audio_main: true, content_label: '同边测试', user_note: '', last_modified_ms: 1000 },
    { asset_id: 's2', relative_path: 'CamA/S2.mp4', filename: 'S2.mp4', camera_stem: 'S2', role: 'main', sync_group_id: 'sg_ss', is_audio_main: true, content_label: '同边测试', user_note: '', last_modified_ms: 1500 },
    { asset_id: 's3', relative_path: 'CamB/S3.mp4', filename: 'S3.mp4', camera_stem: 'S3', role: 'aux', sync_group_id: 'sg_ss', is_audio_main: false, content_label: '同边测试', user_note: '', last_modified_ms: 1000 },
    { asset_id: 's4', relative_path: 'CamC/S4.mp4', filename: 'S4.mp4', camera_stem: 'S4', role: 'unassigned', sync_group_id: null, is_audio_main: false, content_label: '', user_note: '', last_modified_ms: 1000 },
  ],
};
sandbox.p = projSameSide;
sandbox.makeFolders();
const resSameSide = sandbox.resolveAppendResolution(projSameSide.sync_groups[0], sandbox.analyzeSelection().sides);
if (resSameSide.ok !== false || resSameSide.reason !== 'same_side_across_cols') {
  throw new Error('Expected same_side_across_cols conflict, got ' + JSON.stringify(resSameSide));
}
sandbox.doSyncBind();
const sideCountWithS2 = projSameSide.sync_groups[0].camera_sides.filter(side => side.includes('s2')).length;
if (sideCountWithS2 !== 1 || projSameSide.assets[3].sync_group_id !== null) {
  throw new Error('Same-side across cols duplicated s2 or mutated group: ' + JSON.stringify(projSameSide.sync_groups[0]));
}

console.log('GUARDS_OK');
"""
    tmp_js = tmp_path / "material_notes_guards.js"
    tmp_js.write_text(scripts[0], encoding="utf-8")
    proc = subprocess.run(
        [node_bin, "-e", node_probe, str(tmp_js)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "GUARDS_OK"


