from __future__ import annotations

import importlib.util
import json
import os
import re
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

    # Valid copied-mode project does NOT falsely block renaming
    copied_only_projects = tmp_path / "copied_only_projects"
    (copied_only_projects / "CopiedProj").mkdir(parents=True)
    (copied_only_projects / "CopiedProj" / "project.json").write_text(
        json.dumps(
            {
                "project_id": "p_copied",
                "sources": [{"source_id": "s1", "import_mode": "copied", "locator": {"relative_path": "sources/a.mp4"}}],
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
