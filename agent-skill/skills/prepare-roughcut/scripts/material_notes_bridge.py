#!/usr/bin/env python3
"""Deterministic bridge for Roughcut's offline material-notes workbench.

Supports:
  - inspect: Read-only validation of local-material-notes v1/v2 JSON, path containment,
    disk existence/size checks, sibling/XML-subdir sidecars, and external Roughcut
    project linked-source reference scanning.
  - build-index: Zero-rename publication of material_index.json.
  - apply-rename: Transactional, kernel-atomic no-clobber reversible video renaming
    with write-ahead rename_journal.json, rename_map.json, and synchronized
    material_index.json.
  - recover-rename: Crash recovery from rename_journal.json supporting
    --mode complete (finish remaining renames + deduplicate hardlink dual-paths)
    and --mode reconcile-index (zero-move disk reconciliation).
  - rollback-rename: Identity-verified, no-clobber reversal of renamed files with
    external-reference checks and synchronized re-publication of material_index.json.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EDGE_HASH_BYTES = 65536
RENAME_EXCL_DARWIN = 0x00000004
AT_FDCWD_LINUX = -100
RENAME_NOREPLACE_LINUX = 1
ILLEGAL_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
SIDECAR_SUBDIR_NAMES = {"xml", "metadata", "sidecar", "sidecars"}
DEFAULT_OUTPUT_SUBDIR = "素材整理结果"


class BridgeError(Exception):
    """Structured fail-closed error with stable error_code."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class NoAtomicNoClobberError(BridgeError):
    """Raised when the host OS/filesystem has no kernel atomic no-clobber rename primitive."""

    def __init__(self, message: str = "Host OS or filesystem lacks an atomic no-clobber rename primitive") -> None:
        super().__init__("no_atomic_noclobber_primitive", message)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _file_identity(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    hasher = hashlib.sha256()
    hasher.update(f"edge-v1:{size}:".encode("utf-8"))
    with path.open("rb") as handle:
        head = handle.read(min(size, EDGE_HASH_BYTES))
        hasher.update(head)
        if size > EDGE_HASH_BYTES:
            handle.seek(max(0, size - EDGE_HASH_BYTES))
            tail = handle.read(min(size, EDGE_HASH_BYTES))
            hasher.update(tail)
    return {"size_bytes": size, "sha256_edge": hasher.hexdigest()}


def _identity_matches(path: Path, expected: dict[str, Any]) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    actual = _file_identity(path)
    return (
        actual["size_bytes"] == expected.get("size_bytes")
        and actual["sha256_edge"] == expected.get("sha256_edge")
    )


def _stat_identity_key(path_value: str | Path) -> str | None:
    try:
        st = os.stat(path_value)
    except OSError:
        return None
    if st.st_ino:
        return f"stat:{st.st_dev}:{st.st_ino}"
    return None


def _normalize_match_key(path_value: str | Path) -> set[str]:
    text = str(path_value)
    keys: set[str] = set()
    stat_key = _stat_identity_key(text)
    if stat_key is not None:
        keys.add(stat_key)
    case_insensitive_os = sys.platform in ("darwin", "win32")
    for fn in (os.path.abspath, os.path.realpath):
        try:
            norm = os.path.normcase(fn(text))
            keys.add(norm)
            if case_insensitive_os:
                keys.add(norm.casefold())
        except OSError:
            pass
    return keys


def _tx_lock_dir() -> Path:
    override = os.environ.get("ROUGHCUT_TX_LOCK_DIR")
    if override and override.strip():
        return Path(override).expanduser().resolve()
    return Path.home() / ".roughcut" / "material-tx-locks"


def _canonical_lock_key(path: Path) -> str:
    """Return an OS inode-anchored canonical key immune to case-insensitive & symlink aliases."""
    direct = _stat_identity_key(path)
    if direct is not None:
        return direct
    resolved = Path(os.path.realpath(str(path)))
    tail_parts: list[str] = []
    cur = resolved
    while True:
        anc_key = _stat_identity_key(cur)
        if anc_key is not None:
            if not tail_parts:
                return anc_key
            tail = "/".join(reversed(tail_parts))
            if sys.platform in ("darwin", "win32"):
                tail = tail.casefold()
            return f"{anc_key}/{tail}"
        if cur == cur.parent:
            break
        tail_parts.append(cur.name)
        cur = cur.parent
    raw = os.path.normcase(str(resolved))
    return raw.casefold() if sys.platform in ("darwin", "win32") else raw


@contextlib.contextmanager
def _tx_lock(*_targets: Path) -> Iterator[None]:
    """Acquire a single global exclusive non-blocking transaction mutex for this user.

    Using one fixed lock file (`tx_global.lock`) guarantees total mutual exclusion across all
    concurrent `apply-rename`, `recover-rename`, and `rollback-rename` processes—even across
    overlapping parent/child media roots, case-insensitive path aliases, different metadata
    directories, or first-time output directory creation—while making deadlock impossible.
    """
    lock_dir = _tx_lock_dir()
    if lock_dir.is_symlink():
        raise BridgeError("symlink_refused", f"Transaction lock directory must not be a symlink: {lock_dir}")
    lock_dir.mkdir(parents=True, exist_ok=True)

    lock_path = lock_dir / "tx_global.lock"
    if lock_path.is_symlink():
        raise BridgeError("symlink_refused", f"Transaction lock file must not be a symlink: {lock_path}")
    handle = lock_path.open("a+b")
    locked = False
    try:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                fd = handle.fileno()
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise BridgeError(
                "transaction_lock_busy",
                "Another material rename/recovery/rollback transaction is already running",
            ) from exc
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt

                    fd = handle.fileno()
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            handle.close()


def _verify_dual_hardlink_safe_to_unlink(old_path: Path, new_path: Path, identity: dict[str, Any]) -> None:
    """Re-verify inside lock that old & new are two distinct directory entries of the same hardlinked file."""
    if old_path.name.casefold() == new_path.name.casefold():
        raise BridgeError(
            "case_only_unlink_refused",
            f"Refusing to unlink case-equivalent path: {old_path.name!r} vs {new_path.name!r}",
        )
    if not (old_path.exists() and new_path.exists()):
        raise BridgeError("recovery_conflict", "Dual hardlink no longer has both paths present")
    if not os.path.samefile(old_path, new_path):
        raise BridgeError("recovery_conflict", "Paths are no longer hardlinks to the same file")
    st = os.stat(old_path)
    if st.st_nlink < 2:
        raise BridgeError(
            "single_link_unlink_refused",
            f"Refusing to unlink sole remaining link (st_nlink={st.st_nlink}): {old_path}",
        )
    if not _identity_matches(old_path, identity):
        raise BridgeError("recovery_conflict", f"File identity mismatch before unlink: {old_path}")


def _rename_no_clobber(src: Path, dst: Path) -> None:
    """Atomically rename src -> dst without ever clobbering an existing destination.

    Never uses os.replace and never falls back to lexists + os.rename on POSIX.
    """
    if str(src) == str(dst):
        return
    if src.parent == dst.parent and src.name.casefold() == dst.name.casefold():
        raise BridgeError(
            "case_only_rename_refused",
            f"Refusing case-only rename that can alias a single directory entry: {src.name!r} -> {dst.name!r}",
        )
    if src.is_symlink():
        raise BridgeError("symlink_refused", f"Refusing to rename symlink: {src}")

    if os.name == "nt":
        # Windows MoveFileW raises FileExistsError if dst already exists.
        os.rename(src, dst)
        return

    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        renamex_np = getattr(libc, "renamex_np", None)
        if renamex_np is None:
            raise NoAtomicNoClobberError("macOS libc.renamex_np symbol unavailable")
        renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        renamex_np.restype = ctypes.c_int
        rc = renamex_np(os.fsencode(src), os.fsencode(dst), RENAME_EXCL_DARWIN)
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), str(dst))
        if err in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
            raise NoAtomicNoClobberError(f"renamex_np(RENAME_EXCL) unsupported on target filesystem: {os.strerror(err)}")
        raise OSError(err, os.strerror(err), str(src), None, str(dst))

    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is not None:
            renameat2.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            renameat2.restype = ctypes.c_int
            rc = renameat2(
                AT_FDCWD_LINUX,
                os.fsencode(src),
                AT_FDCWD_LINUX,
                os.fsencode(dst),
                RENAME_NOREPLACE_LINUX,
            )
            if rc == 0:
                return
            err = ctypes.get_errno()
            if err == errno.EEXIST:
                raise FileExistsError(err, os.strerror(err), str(dst))
            if err not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
                raise OSError(err, os.strerror(err), str(src), None, str(dst))
        # Linux fallback only via atomic os.link + os.unlink (no lexists race).
        try:
            os.link(src, dst)
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EXDEV, errno.ENOSYS, errno.EMLINK):
                raise NoAtomicNoClobberError(f"Atomic hardlink fallback unsupported: {exc}") from exc
            raise
        os.unlink(src)
        return

    raise NoAtomicNoClobberError(f"Unsupported platform for atomic no-clobber rename: {sys.platform}")


def _validate_relative_path(rel_path: str) -> list[str]:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise BridgeError("invalid_relative_path", "Asset relative_path must be a non-empty string")
    normalized = rel_path.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise BridgeError("path_escape", f"Absolute path not allowed in relative_path: {rel_path!r}")
    parts = [seg for seg in normalized.split("/") if seg not in ("", ".")]
    if not parts or any(seg == ".." for seg in parts):
        raise BridgeError("path_escape", f"Parent traversal not allowed in relative_path: {rel_path!r}")
    return parts


def _resolve_within_root(root: Path, rel_path: str, *, require_existing: bool = False) -> Path:
    root_resolved = root.resolve()
    parts = _validate_relative_path(rel_path)
    cursor = root_resolved
    for seg in parts:
        cursor = cursor / seg
        if cursor.is_symlink():
            raise BridgeError("symlink_refused", f"Symlink component refused inside media root: {cursor}")
    if require_existing and not cursor.exists():
        raise BridgeError("missing_media_file", f"Expected file does not exist: {cursor}")
    resolved = cursor.resolve() if cursor.exists() else cursor.parent.resolve() / cursor.name
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise BridgeError("path_escape", f"Path escapes media root: {rel_path!r}") from exc
    return cursor


def _default_known_project_roots() -> list[Path]:
    home = Path.home()
    candidates = [
        home / "Movies" / "Roughcut Projects",
        home / "Videos" / "Roughcut Projects",
        home / ".roughcut" / "projects",
    ]
    return [p for p in candidates if p.is_dir()]


def _scan_external_project_references(
    target_paths: list[Path],
    extra_known_roots: list[Path] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Read-only scan of known Roughcut project.json files for linked references.

    Returns (matched_references, unreadable_manifests). Callers that move media on disk
    must fail closed when EITHER list is non-empty.
    """
    target_key_to_path: dict[str, str] = {}
    for target in target_paths:
        for key in _normalize_match_key(target):
            target_key_to_path[key] = str(target)
    unreadable: list[dict[str, str]] = []
    scan_roots: list[Path] = []
    seen_roots: set[str] = set()

    # Explicitly passed --known-projects-root paths MUST exist and be accessible (fail closed if offline/missing).
    for root in list(extra_known_roots or []):
        try:
            if not root.exists():
                unreadable.append(
                    {"path": str(root), "error": "Explicit known-projects-root path does not exist or is inaccessible"}
                )
                continue
            if not (root.is_dir() or (root.is_file() and root.name == "project.json")):
                unreadable.append(
                    {"path": str(root), "error": "Explicit known-projects-root must be a directory or project.json file"}
                )
                continue
        except OSError as exc:
            unreadable.append({"path": str(root), "error": str(exc)})
            continue
        rkey = os.path.normcase(os.path.realpath(str(root)))
        if rkey not in seen_roots:
            seen_roots.add(rkey)
            scan_roots.append(root)

    for root in _default_known_project_roots():
        try:
            if not root.exists():
                continue
        except OSError as exc:
            unreadable.append({"path": str(root), "error": str(exc)})
            continue
        rkey = os.path.normcase(os.path.realpath(str(root)))
        if rkey not in seen_roots:
            seen_roots.add(rkey)
            scan_roots.append(root)

    if not target_key_to_path:
        return [], unreadable

    project_files: list[Path] = []
    seen_pfiles: set[str] = set()
    for root in scan_roots:
        candidates: list[Path] = []
        try:
            if root.is_file() and root.name == "project.json":
                candidates.append(root)
            elif root.is_dir():
                direct = root / "project.json"
                if direct.is_file():
                    candidates.append(direct)
                for child in sorted(root.iterdir()):
                    try:
                        if child.is_dir():
                            pj = child / "project.json"
                            if pj.exists() or pj.is_symlink():
                                candidates.append(pj)
                    except OSError as exc:
                        unreadable.append({"path": str(child), "error": str(exc)})
        except OSError as exc:
            unreadable.append({"path": str(root), "error": str(exc)})
            continue
        for pfile in candidates:
            pkey = os.path.normcase(os.path.realpath(str(pfile)))
            if pkey not in seen_pfiles:
                seen_pfiles.add(pkey)
                project_files.append(pfile)

    hits: list[dict[str, Any]] = []
    for pfile in project_files:
        try:
            data = json.loads(pfile.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            unreadable.append({"path": str(pfile), "error": str(exc)})
            continue
        if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
            unreadable.append({"path": str(pfile), "error": "Invalid project.json schema (missing object or sources list)"})
            continue
        sources = data["sources"]
        project_id = data.get("project_id")
        for idx, src in enumerate(sources):
            if not isinstance(src, dict):
                unreadable.append({"path": str(pfile), "error": f"sources[{idx}] is not an object"})
                continue
            locator = src.get("locator")
            if not isinstance(locator, dict):
                unreadable.append({"path": str(pfile), "error": f"sources[{idx}] is missing a valid locator object"})
                continue
            import_mode = src.get("import_mode")
            if import_mode == "copied":
                rel_path = locator.get("relative_path")
                if not isinstance(rel_path, str) or not rel_path.strip():
                    unreadable.append(
                        {"path": str(pfile), "error": f"sources[{idx}] (copied) is missing locator.relative_path"}
                    )
                continue
            if import_mode != "linked":
                unreadable.append(
                    {"path": str(pfile), "error": f"sources[{idx}] has missing or unsupported import_mode: {import_mode!r}"}
                )
                continue
            abs_path = locator.get("absolute_path")
            if not isinstance(abs_path, str) or not abs_path.strip():
                unreadable.append(
                    {"path": str(pfile), "error": f"sources[{idx}] (linked) is missing valid locator.absolute_path"}
                )
                continue
            matched_target: str | None = None
            for key in _normalize_match_key(abs_path):
                if key in target_key_to_path:
                    matched_target = target_key_to_path[key]
                    break
            if matched_target is not None:
                hits.append(
                    {
                        "project_json": str(pfile),
                        "project_id": project_id,
                        "source_id": src.get("source_id"),
                        "import_mode": import_mode,
                        "linked_path": abs_path,
                        "matched_target": matched_target,
                    }
                )
    return hits, unreadable


def _load_notes(notes_path: Path, root_override: str | None = None) -> tuple[dict[str, Any], Path]:
    if not notes_path.is_file():
        raise BridgeError("notes_not_found", f"Notes JSON not found: {notes_path}")
    try:
        data = json.loads(notes_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BridgeError("invalid_notes_json", f"Failed to parse notes JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise BridgeError("invalid_notes_schema", "Notes JSON root must be an object")
    if data.get("format") != "local-material-notes":
        raise BridgeError("invalid_notes_schema", f"Unsupported format: {data.get('format')!r}")
    if data.get("schema_version") not in (1, 2):
        raise BridgeError("invalid_notes_schema", f"Unsupported schema_version: {data.get('schema_version')!r}")
    if not isinstance(data.get("assets"), list):
        raise BridgeError("invalid_notes_schema", "Notes JSON must contain an 'assets' list")

    root_info = data.get("root") or {}
    raw_root = root_override or (root_info.get("absolute_path") if isinstance(root_info, dict) else None)
    if not isinstance(raw_root, str) or not raw_root.strip():
        raise BridgeError(
            "missing_root_path",
            "Media root absolute_path is missing in notes JSON; pass --root <directory>",
        )
    root = Path(raw_root).expanduser()
    if not root.is_dir():
        raise BridgeError("root_not_found", f"Media root directory does not exist: {root}")
    if root.is_symlink():
        raise BridgeError("symlink_refused", f"Media root must not be a symlink: {root}")
    return data, root.resolve()


def _detect_roughcut_project_markers(root: Path) -> list[str]:
    markers: list[str] = []
    if (root / "project.json").is_file():
        markers.append("project.json")
    for sub in ("content-drafts", "transcripts", "workflow", "proposals"):
        if (root / sub).is_dir():
            markers.append(f"{sub}/")
    return markers


def _load_summary_map(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    if not path.is_file():
        raise BridgeError("summary_map_not_found", f"Summary map JSON not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BridgeError("invalid_summary_map", f"Failed to parse summary map JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise BridgeError("invalid_summary_map", "Summary map JSON must be an object mapping asset_id/relative_path -> short label")
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str) and v.strip():
            cleaned[k] = v.strip()
    return cleaned


def _sanitize_label(text: str) -> str:
    cleaned = ILLEGAL_FILENAME_CHARS.sub("", text).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def _sync_group_map(notes: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for grp in notes.get("sync_groups") or []:
        if isinstance(grp, dict) and isinstance(grp.get("group_id"), str):
            result[grp["group_id"]] = grp
    return result


def _effective_content_label(
    asset: dict[str, Any],
    assets_by_id: dict[str, dict[str, Any]],
    groups_by_id: dict[str, dict[str, Any]],
    summary_map: dict[str, str],
) -> str:
    aid = str(asset.get("asset_id") or "")
    rel = str(asset.get("relative_path") or "")
    if aid in summary_map:
        return _sanitize_label(summary_map[aid])
    if rel in summary_map:
        return _sanitize_label(summary_map[rel])
    for key in ("content_label", "effective_content_label"):
        val = asset.get(key)
        if isinstance(val, str) and val.strip():
            return _sanitize_label(val)
    sg_id = asset.get("sync_group_id")
    sg = groups_by_id.get(sg_id) if isinstance(sg_id, str) else None
    if sg:
        glabel = sg.get("content_label")
        if isinstance(glabel, str) and glabel.strip():
            return _sanitize_label(glabel)
        for mid in sg.get("main_asset_ids") or []:
            main_asset = assets_by_id.get(mid)
            if main_asset:
                mlabel = main_asset.get("content_label")
                if isinstance(mlabel, str) and mlabel.strip():
                    return _sanitize_label(mlabel)
                if mid in summary_map:
                    return _sanitize_label(summary_map[mid])
    return ""


def _compute_target_filename(
    asset: dict[str, Any],
    assets_by_id: dict[str, dict[str, Any]],
    groups_by_id: dict[str, dict[str, Any]],
    summary_map: dict[str, str],
) -> tuple[str | None, bool]:
    """Return (target_filename_or_None_if_unchanged, needs_summary)."""
    filename = str(asset.get("filename") or Path(str(asset.get("relative_path", ""))).name)
    media_type = str(asset.get("media_type") or "")
    usage = str(asset.get("usage") or "none")

    # Only rename video files; keep reject, non-video, and unlabelled archive untouched.
    if media_type and media_type != "video":
        return None, False
    if usage == "reject":
        return None, False

    content = _effective_content_label(asset, assets_by_id, groups_by_id, summary_map)
    if usage == "archive" and not content:
        return None, False

    ext = Path(filename).suffix
    stem = _sanitize_label(str(asset.get("camera_stem") or Path(filename).stem))
    sg_id = asset.get("sync_group_id")
    sg = groups_by_id.get(sg_id) if isinstance(sg_id, str) else None
    role = str(asset.get("role") or "unassigned")
    is_audio_main = bool(asset.get("is_audio_main"))
    dialect = bool(asset.get("dialect"))
    shot_size = _sanitize_label(str(asset.get("shot_size") or ""))
    has_note = bool(str(asset.get("user_note") or "").strip())

    parts: list[str] = []
    if shot_size:
        parts.append(shot_size)
    if is_audio_main:
        parts.append("收声")
    if sg:
        parts.append("主轨" if role == "main" else "副轨")
    elif is_audio_main:
        parts.append("主轨")
    elif usage == "broll":
        if not content or not content.endswith("空镜"):
            parts.append("空镜")

    dialect_suffix = "__方言" if dialect else ""

    if not content and not parts and not dialect_suffix and not has_note:
        return None, False

    seq = ""
    if sg and role == "main":
        main_ids = sg.get("main_asset_ids") or []
        if len(main_ids) > 1 and asset.get("asset_id") in main_ids:
            seq = str(main_ids.index(asset.get("asset_id")) + 1)

    suffix = f"-{'-'.join(parts)}" if parts else ""
    if content:
        candidate = f"{stem} {content}{seq}{suffix}{dialect_suffix}{ext}"
        candidate = candidate.strip()
        return (None if candidate == filename else candidate), False

    if has_note:
        return None, True

    candidate = f"{stem}{' ' + '-'.join(parts) if parts else ''}{dialect_suffix}{ext}".strip()
    return (None if candidate == filename else candidate), False


def _discover_sidecars(root: Path, asset_path: Path, camera_stem: str) -> list[str]:
    """Find sidecar XML/metadata files in same dir or sibling xml/metadata/sidecar subdirs."""
    found: list[str] = []
    parent_dir = asset_path.parent
    stem_lower = camera_stem.lower()
    root_resolved = root.resolve()

    def _scan_dir(directory: Path) -> None:
        if not directory.is_dir() or directory.is_symlink():
            return
        for child in sorted(directory.iterdir()):
            if not child.is_file() or child.is_symlink():
                continue
            if child.suffix.lower() not in {".xml", ".lrf", ".srt", ".txt"}:
                continue
            cname = child.stem.lower()
            if cname == stem_lower or cname.startswith(stem_lower + "m") or cname.startswith(stem_lower + "_"):
                found.append(child.resolve().relative_to(root_resolved).as_posix())

    _scan_dir(parent_dir)
    for child in sorted(parent_dir.iterdir()):
        if child.is_dir() and not child.is_symlink() and child.name.lower() in SIDECAR_SUBDIR_NAMES:
            _scan_dir(child)
    return sorted(set(found))


def _resolve_out_dir(root: Path, out_dir_arg: str | None) -> Path:
    raw = Path(out_dir_arg).expanduser() if out_dir_arg else (root / DEFAULT_OUTPUT_SUBDIR)
    if raw.is_symlink():
        raise BridgeError("symlink_refused", f"Output directory must not be a symlink: {raw}")
    for ancestor in raw.parents:
        if ancestor == root or ancestor == root.resolve():
            break
        if ancestor.is_symlink() and str(ancestor).startswith(str(root)):
            raise BridgeError("symlink_refused", f"Output directory ancestor must not be a symlink: {ancestor}")
    return raw.resolve()


def _build_material_index(
    notes: dict[str, Any],
    root: Path,
    *,
    summary_map: dict[str, str],
    active_rel_map: dict[str, str],
    renamed_applied: bool,
) -> dict[str, Any]:
    """Construct canonical material_index.json reflecting current disk relative paths."""
    raw_assets = notes.get("assets") or []
    assets_by_id = {str(a.get("asset_id")): a for a in raw_assets if isinstance(a, dict) and a.get("asset_id")}
    groups_by_id = _sync_group_map(notes)

    indexed_assets: list[dict[str, Any]] = []
    old_to_new_rel: dict[str, str] = {}
    asset_id_to_rel: dict[str, str] = {}
    asset_id_to_filename: dict[str, str] = {}

    for asset in raw_assets:
        if not isinstance(asset, dict):
            continue
        aid = str(asset.get("asset_id") or "")
        orig_rel = str(asset.get("relative_path") or "").replace("\\", "/")
        cur_rel = active_rel_map.get(orig_rel, orig_rel)
        old_to_new_rel[orig_rel] = cur_rel
        cur_path = _resolve_within_root(root, cur_rel)
        cur_name = cur_path.name
        asset_id_to_rel[aid] = cur_rel
        asset_id_to_filename[aid] = cur_name
        eff_label = _effective_content_label(asset, assets_by_id, groups_by_id, summary_map)
        target_name, needs_summary = _compute_target_filename(asset, assets_by_id, groups_by_id, summary_map)
        sidecars = _discover_sidecars(root, cur_path, str(asset.get("camera_stem") or cur_path.stem)) if cur_path.exists() else list(asset.get("sidecar_relative_paths") or [])

        indexed_assets.append(
            {
                "asset_id": aid,
                "original_relative_path": orig_rel,
                "relative_path": cur_rel,
                "absolute_path": str(cur_path),
                "filename": cur_name,
                "camera_stem": asset.get("camera_stem"),
                "media_type": asset.get("media_type"),
                "size_bytes": asset.get("size_bytes"),
                "duration_seconds": asset.get("duration_seconds"),
                "role": asset.get("role", "unassigned"),
                "sync_group_id": asset.get("sync_group_id"),
                "usage": asset.get("usage", "none"),
                "is_audio_main": bool(asset.get("is_audio_main")),
                "dialect": bool(asset.get("dialect")),
                "asr_route_hint": "asr:cloud" if bool(asset.get("dialect")) else "default",
                "shot_size": asset.get("shot_size", ""),
                "content_label": eff_label,
                "suggested_filename": target_name,
                "needs_agent_content_summary": needs_summary,
                "user_note": asset.get("user_note", ""),
                "sidecar_relative_paths": sidecars,
                "renamed": cur_rel != orig_rel,
                "exists_on_disk": cur_path.is_file(),
            }
        )

    sync_groups_out: list[dict[str, Any]] = []
    main_asr_assets: list[dict[str, Any]] = []
    aux_sync_assets: list[dict[str, Any]] = []
    explicit_source_pairs: list[dict[str, Any]] = []
    many_to_many_sync_groups: list[dict[str, Any]] = []

    indexed_by_id = {a["asset_id"]: a for a in indexed_assets}

    for grp in notes.get("sync_groups") or []:
        if not isinstance(grp, dict):
            continue
        gid = grp.get("group_id")
        gno = grp.get("group_no")
        glabel = grp.get("content_label") or ""
        main_ids = [mid for mid in (grp.get("main_asset_ids") or []) if mid in indexed_by_id]
        aux_ids = [xid for xid in (grp.get("aux_asset_ids") or []) if xid in indexed_by_id]
        main_rels = [indexed_by_id[mid]["relative_path"] for mid in main_ids]
        aux_rels = [indexed_by_id[xid]["relative_path"] for xid in aux_ids]
        main_abs = [indexed_by_id[mid]["absolute_path"] for mid in main_ids]
        aux_abs = [indexed_by_id[xid]["absolute_path"] for xid in aux_ids]

        sync_groups_out.append(
            {
                "group_id": gid,
                "group_no": gno,
                "content_label": glabel,
                "note": grp.get("note", ""),
                "main_asset_ids": main_ids,
                "aux_asset_ids": aux_ids,
                "main_relative_paths": main_rels,
                "aux_relative_paths": aux_rels,
                "main_absolute_paths": main_abs,
                "aux_absolute_paths": aux_abs,
            }
        )

        for xid in aux_ids:
            ax = indexed_by_id[xid]
            aux_sync_assets.append(
                {
                    "asset_id": xid,
                    "relative_path": ax["relative_path"],
                    "absolute_path": ax["absolute_path"],
                    "filename": ax["filename"],
                    "sync_group_id": gid,
                    "group_no": gno,
                    "content_label": ax["content_label"] or glabel,
                }
            )

        if main_ids and aux_ids:
            if len(main_ids) == 1 or len(aux_ids) == 1:
                for mid in main_ids:
                    m = indexed_by_id[mid]
                    for xid in aux_ids:
                        ax = indexed_by_id[xid]
                        explicit_source_pairs.append(
                            {
                                "main_asset_id": mid,
                                "main_relative_path": m["relative_path"],
                                "main_absolute_path": m["absolute_path"],
                                "auxiliary_asset_id": xid,
                                "auxiliary_relative_path": ax["relative_path"],
                                "auxiliary_absolute_path": ax["absolute_path"],
                                "sync_group_id": gid,
                                "group_no": gno,
                                "content_label": glabel or m["content_label"],
                                "confirmation": "user_explicit",
                            }
                        )
            else:
                many_to_many_sync_groups.append(
                    {
                        "sync_group_id": gid,
                        "group_no": gno,
                        "content_label": glabel,
                        "main_asset_ids": main_ids,
                        "auxiliary_asset_ids": aux_ids,
                        "main_relative_paths": main_rels,
                        "auxiliary_relative_paths": aux_rels,
                        "main_absolute_paths": main_abs,
                        "auxiliary_absolute_paths": aux_abs,
                        "needs_user_pair_confirmation": True,
                    }
                )

    for a in indexed_assets:
        if a["is_audio_main"]:
            sg = groups_by_id.get(str(a["sync_group_id"])) if a["sync_group_id"] else None
            main_asr_assets.append(
                {
                    "asset_id": a["asset_id"],
                    "relative_path": a["relative_path"],
                    "absolute_path": a["absolute_path"],
                    "filename": a["filename"],
                    "dialect": a["dialect"],
                    "asr_route_hint": a["asr_route_hint"],
                    "sync_group_id": a["sync_group_id"],
                    "group_no": sg.get("group_no") if sg else None,
                    "content_label": a["content_label"],
                }
            )

    return {
        "format": "roughcut-material-index",
        "schema_version": 2,
        "generated_at": _utc_now(),
        "project_id": notes.get("project_id"),
        "root": {
            "name": (notes.get("root") or {}).get("name") or root.name,
            "absolute_path": str(root),
        },
        "renamed_applied": renamed_applied,
        "post_import_warning": "素材整理完成后，进入 Roughcut 粗剪起请勿再手动重命名或移动硬盘中的原素材文件，以免导致工程、对轨或 NLE 导出断链。",
        "summary": {
            "asset_count": len(indexed_assets),
            "main_asr_count": len(main_asr_assets),
            "dialect_count": sum(1 for a in main_asr_assets if a["dialect"]),
            "aux_sync_count": len(aux_sync_assets),
            "explicit_pair_count": len(explicit_source_pairs),
            "many_to_many_group_count": len(many_to_many_sync_groups),
            "broll_count": sum(1 for a in indexed_assets if a["usage"] == "broll"),
            "archive_count": sum(1 for a in indexed_assets if a["usage"] == "archive"),
            "reject_count": sum(1 for a in indexed_assets if a["usage"] == "reject"),
            "renamed_count": sum(1 for a in indexed_assets if a["renamed"]),
        },
        "sync_groups": sync_groups_out,
        "derived_roughcut_handoff": {
            "main_asr_assets": main_asr_assets,
            "aux_sync_assets": aux_sync_assets,
            "explicit_source_pairs": explicit_source_pairs,
            "many_to_many_sync_groups": many_to_many_sync_groups,
        },
        "assets": indexed_assets,
    }


def _republish_existing_index_after_rollback(
    out_dir: Path,
    restored_rel_map: dict[str, str],
    root: Path,
) -> Path | None:
    """Update an existing material_index.json in-place when rollback runs without --notes."""
    idx_path = out_dir / "material_index.json"
    if not idx_path.is_file():
        return None
    data = json.loads(idx_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None

    def _map_rel(rel: str) -> str:
        return restored_rel_map.get(rel, rel)

    def _abs(rel: str) -> str:
        return str(_resolve_within_root(root, rel))

    for a in data.get("assets") or []:
        if not isinstance(a, dict):
            continue
        cur = str(a.get("relative_path") or "")
        nxt = _map_rel(cur)
        a["relative_path"] = nxt
        a["absolute_path"] = _abs(nxt)
        a["filename"] = Path(nxt).name
        a["renamed"] = nxt != str(a.get("original_relative_path") or nxt)
        a["exists_on_disk"] = _resolve_within_root(root, nxt).is_file()

    for grp in data.get("sync_groups") or []:
        if not isinstance(grp, dict):
            continue
        if isinstance(grp.get("main_relative_paths"), list):
            grp["main_relative_paths"] = [_map_rel(r) for r in grp["main_relative_paths"]]
            grp["main_absolute_paths"] = [_abs(r) for r in grp["main_relative_paths"]]
        if isinstance(grp.get("aux_relative_paths"), list):
            grp["aux_relative_paths"] = [_map_rel(r) for r in grp["aux_relative_paths"]]
            grp["aux_absolute_paths"] = [_abs(r) for r in grp["aux_relative_paths"]]

    handoff = data.get("derived_roughcut_handoff") or {}
    if isinstance(handoff, dict):
        for item in handoff.get("main_asr_assets") or []:
            if isinstance(item, dict) and isinstance(item.get("relative_path"), str):
                nxt = _map_rel(item["relative_path"])
                item["relative_path"] = nxt
                item["absolute_path"] = _abs(nxt)
                item["filename"] = Path(nxt).name
        for item in handoff.get("aux_sync_assets") or []:
            if isinstance(item, dict) and isinstance(item.get("relative_path"), str):
                nxt = _map_rel(item["relative_path"])
                item["relative_path"] = nxt
                item["absolute_path"] = _abs(nxt)
                item["filename"] = Path(nxt).name
        for pair in handoff.get("explicit_source_pairs") or []:
            if isinstance(pair, dict):
                if isinstance(pair.get("main_relative_path"), str):
                    m = _map_rel(pair["main_relative_path"])
                    pair["main_relative_path"] = m
                    pair["main_absolute_path"] = _abs(m)
                if isinstance(pair.get("auxiliary_relative_path"), str):
                    ax = _map_rel(pair["auxiliary_relative_path"])
                    pair["auxiliary_relative_path"] = ax
                    pair["auxiliary_absolute_path"] = _abs(ax)
        for grp in handoff.get("many_to_many_sync_groups") or []:
            if isinstance(grp, dict):
                if isinstance(grp.get("main_relative_paths"), list):
                    grp["main_relative_paths"] = [_map_rel(r) for r in grp["main_relative_paths"]]
                    grp["main_absolute_paths"] = [_abs(r) for r in grp["main_relative_paths"]]
                if isinstance(grp.get("auxiliary_relative_paths"), list):
                    grp["auxiliary_relative_paths"] = [_map_rel(r) for r in grp["auxiliary_relative_paths"]]
                    grp["auxiliary_absolute_paths"] = [_abs(r) for r in grp["auxiliary_relative_paths"]]

    renamed_count = sum(1 for a in (data.get("assets") or []) if isinstance(a, dict) and a.get("renamed"))
    data["renamed_applied"] = renamed_count > 0
    data["generated_at"] = _utc_now()
    if isinstance(data.get("summary"), dict):
        data["summary"]["renamed_count"] = renamed_count
    _atomic_write_json(idx_path, data)
    return idx_path


def _plan_renames(
    notes: dict[str, Any],
    root: Path,
    summary_map: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute validated rename plan, pending-summary list, and missing/mismatch warnings."""
    raw_assets = notes.get("assets") or []
    assets_by_id = {str(a.get("asset_id")): a for a in raw_assets if isinstance(a, dict) and a.get("asset_id")}
    groups_by_id = _sync_group_map(notes)

    plan: list[dict[str, Any]] = []
    needs_summary: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []

    planned_sources: set[str] = set()
    planned_targets_casefold: dict[str, str] = {}

    for asset in raw_assets:
        if not isinstance(asset, dict):
            continue
        aid = str(asset.get("asset_id") or "")
        orig_rel = str(asset.get("relative_path") or "").replace("\\", "/")
        src_path = _resolve_within_root(root, orig_rel)
        if not src_path.is_file():
            issues.append({"asset_id": aid, "relative_path": orig_rel, "issue": "missing_on_disk"})
            continue
        expected_size = asset.get("size_bytes")
        actual_size = src_path.stat().st_size
        if isinstance(expected_size, int) and expected_size >= 0 and actual_size != expected_size:
            issues.append(
                {
                    "asset_id": aid,
                    "relative_path": orig_rel,
                    "issue": "size_mismatch",
                    "expected_size": expected_size,
                    "actual_size": actual_size,
                }
            )
            continue

        target_name, pending = _compute_target_filename(asset, assets_by_id, groups_by_id, summary_map)
        if pending:
            needs_summary.append(
                {
                    "asset_id": aid,
                    "relative_path": orig_rel,
                    "filename": src_path.name,
                    "user_note": asset.get("user_note", ""),
                }
            )
            continue
        if not target_name:
            continue

        # Enforce dialect __方言 invariant.
        if bool(asset.get("dialect")) and not Path(target_name).stem.endswith("__方言"):
            raise BridgeError(
                "dialect_suffix_invalid",
                f"Dialect asset target must end with '__方言': {target_name}",
            )

        if src_path.name.casefold() == target_name.casefold():
            raise BridgeError(
                "case_only_rename_refused",
                f"Refusing case-only rename on potentially case-insensitive filesystem: {src_path.name!r} -> {target_name!r}",
            )

        dst_path = src_path.parent / target_name
        dst_rel = dst_path.resolve().relative_to(root.resolve()).as_posix() if dst_path.exists() else (src_path.parent.resolve() / target_name).relative_to(root.resolve()).as_posix()
        # Same parent directory enforced by construction.
        if dst_path.parent != src_path.parent:
            raise BridgeError("cross_directory_rename_refused", f"Target leaves parent directory: {target_name}")
        if dst_path.is_symlink():
            raise BridgeError("symlink_refused", f"Target path is a symlink: {dst_path}")

        src_key = os.path.normcase(str(src_path))
        dst_cf = f"{str(dst_path.parent).casefold()}/{target_name.casefold()}"
        if dst_cf in planned_targets_casefold:
            raise BridgeError(
                "target_collision",
                f"Case-insensitive filename collision for target {dst_rel!r}",
                {"existing_source": planned_targets_casefold[dst_cf], "conflicting_source": orig_rel},
            )
        planned_targets_casefold[dst_cf] = orig_rel
        planned_sources.add(src_key)

        plan.append(
            {
                "asset_id": aid,
                "old_relative_path": orig_rel,
                "new_relative_path": dst_rel,
                "old_path": str(src_path),
                "new_path": str(dst_path),
                "old_filename": src_path.name,
                "new_filename": target_name,
                "dialect": bool(asset.get("dialect")),
                "identity": _file_identity(src_path),
                "status": "planned",
            }
        )

    # Check collisions against existing files on disk (including casefold siblings)
    for item in plan:
        dst_path = Path(item["new_path"])
        src_path = Path(item["old_path"])
        parent_dir = dst_path.parent
        target_cf = dst_path.name.casefold()
        for sibling in parent_dir.iterdir():
            sib_key = os.path.normcase(str(sibling))
            if sibling.name.casefold() == target_cf and sib_key != os.path.normcase(str(src_path)):
                if sib_key in planned_sources:
                    raise BridgeError(
                        "target_collision",
                        f"Cyclic or overlapping rename target already exists on disk: {item['new_relative_path']}",
                    )
                raise BridgeError(
                    "target_exists",
                    f"Target filename already exists on disk (no-clobber): {item['new_relative_path']}",
                )
        if dst_path.exists() and os.path.normcase(str(dst_path)) != os.path.normcase(str(src_path)):
            raise BridgeError(
                "target_exists",
                f"Target filename already exists on disk (no-clobber): {item['new_relative_path']}",
            )

    return plan, needs_summary, issues


def cmd_inspect(args: argparse.Namespace) -> dict[str, Any]:
    notes, root = _load_notes(Path(args.notes), args.root)
    summary_map = _load_summary_map(Path(args.summary_map)) if args.summary_map else {}
    known_roots = [Path(p).expanduser() for p in (args.known_projects_root or [])]

    raw_assets = notes.get("assets") or []
    disk_paths: list[Path] = []
    missing: list[str] = []
    size_mismatches: list[dict[str, Any]] = []
    sidecar_summary: dict[str, list[str]] = {}

    for asset in raw_assets:
        if not isinstance(asset, dict):
            continue
        rel = str(asset.get("relative_path") or "").replace("\\", "/")
        path = _resolve_within_root(root, rel)
        disk_paths.append(path)
        if not path.is_file():
            missing.append(rel)
            continue
        expected_size = asset.get("size_bytes")
        actual_size = path.stat().st_size
        if isinstance(expected_size, int) and expected_size >= 0 and actual_size != expected_size:
            size_mismatches.append(
                {"relative_path": rel, "expected_size": expected_size, "actual_size": actual_size}
            )
        sidecars = _discover_sidecars(root, path, str(asset.get("camera_stem") or path.stem))
        if sidecars:
            sidecar_summary[rel] = sidecars

    plan, needs_summary, _ = _plan_renames(notes, root, summary_map)
    project_markers = _detect_roughcut_project_markers(root)
    external_refs, unreadable_projects = _scan_external_project_references(disk_paths, known_roots)

    index_preview = _build_material_index(
        notes, root, summary_map=summary_map, active_rel_map={}, renamed_applied=False
    )

    return {
        "ok": True,
        "command": "inspect",
        "root": str(root),
        "schema_version": notes.get("schema_version"),
        "project_markers_in_root": project_markers,
        "external_project_references": external_refs,
        "unreadable_project_manifests": unreadable_projects,
        "rename_eligible": not project_markers and not external_refs and not unreadable_projects,
        "summary": index_preview["summary"],
        "missing_files": missing,
        "size_mismatches": size_mismatches,
        "sidecars_detected": sidecar_summary,
        "needs_agent_content_summary": needs_summary,
        "planned_rename_count": len(plan),
        "many_to_many_sync_groups": index_preview["derived_roughcut_handoff"]["many_to_many_sync_groups"],
    }


def cmd_build_index(args: argparse.Namespace) -> dict[str, Any]:
    notes, root = _load_notes(Path(args.notes), args.root)
    summary_map = _load_summary_map(Path(args.summary_map)) if args.summary_map else {}
    out_dir = _resolve_out_dir(root, args.out_dir)

    index_payload = _build_material_index(
        notes, root, summary_map=summary_map, active_rel_map={}, renamed_applied=False
    )
    index_path = out_dir / "material_index.json"
    _atomic_write_json(index_path, index_payload)
    return {
        "ok": True,
        "command": "build-index",
        "root": str(root),
        "material_index_path": str(index_path),
        "renamed_applied": False,
        "summary": index_payload["summary"],
        "post_import_warning": index_payload["post_import_warning"],
    }


def _publish_rename_map(out_dir: Path, root: Path, journal: dict[str, Any]) -> Path:
    entries = []
    for entry in journal.get("entries") or []:
        entries.append(
            {
                "asset_id": entry["asset_id"],
                "old_relative_path": entry["old_relative_path"],
                "new_relative_path": entry["new_relative_path"],
                "old_path": entry["old_path"],
                "new_path": entry["new_path"],
                "identity": entry["identity"],
                "status": entry["status"],
            }
        )
    payload = {
        "format": "roughcut-rename-map",
        "schema_version": 2,
        "updated_at": _utc_now(),
        "root": str(root),
        "entries": entries,
    }
    map_path = out_dir / "rename_map.json"
    _atomic_write_json(map_path, payload)
    return map_path


def cmd_apply_rename(args: argparse.Namespace) -> dict[str, Any]:
    notes, root = _load_notes(Path(args.notes), args.root)
    summary_map = _load_summary_map(Path(args.summary_map)) if args.summary_map else {}
    out_dir = _resolve_out_dir(root, args.out_dir)
    known_roots = [Path(p).expanduser() for p in (args.known_projects_root or [])]

    project_markers = _detect_roughcut_project_markers(root)
    if project_markers:
        raise BridgeError(
            "root_is_roughcut_project",
            f"Refusing to rename files inside a Roughcut project directory ({', '.join(project_markers)})",
            {"markers": project_markers},
        )

    if args.dry_run:
        plan, needs_summary, issues = _plan_renames(notes, root, summary_map)
        target_paths = [Path(e["old_path"]) for e in plan] + [Path(e["new_path"]) for e in plan]
        external_refs, unreadable_projects = _scan_external_project_references(target_paths, known_roots)
        return {
            "ok": True,
            "command": "apply-rename",
            "dry_run": True,
            "root": str(root),
            "external_project_references": external_refs,
            "unreadable_project_manifests": unreadable_projects,
            "rename_allowed": not external_refs and not unreadable_projects,
            "planned_renames": [
                {
                    "asset_id": e["asset_id"],
                    "old_relative_path": e["old_relative_path"],
                    "new_relative_path": e["new_relative_path"],
                    "dialect": e["dialect"],
                }
                for e in plan
            ],
            "needs_agent_content_summary": needs_summary,
            "issues": issues,
        }

    if not args.confirm_no_external_refs:
        raise BridgeError(
            "external_refs_unconfirmed",
            "Refusing to rename media without explicit --confirm-no-external-refs confirmation",
        )

    with _tx_lock(root, out_dir):
        journal_path = out_dir / "rename_journal.json"
        if journal_path.exists():
            try:
                existing_journal = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BridgeError(
                    "unrecovered_journal_exists",
                    f"Existing rename_journal.json is unreadable ({exc}); refusing to overwrite",
                ) from exc
            if not isinstance(existing_journal, dict):
                raise BridgeError(
                    "unrecovered_journal_exists",
                    "Existing rename_journal.json is malformed; refusing to overwrite",
                    {"journal_path": str(journal_path)},
                )
            existing_state = existing_journal.get("state")
            if existing_state == "completed":
                active_entries = [
                    e
                    for e in (existing_journal.get("entries") or [])
                    if isinstance(e, dict)
                    and e.get("status") == "renamed"
                    and Path(str(e.get("new_path", ""))).exists()
                ]
                if active_entries:
                    raise BridgeError(
                        "existing_rename_journal_active",
                        "An active completed rename_journal.json exists with renamed files still on disk; "
                        "rollback or archive the previous journal before overwriting",
                        {"journal_path": str(journal_path), "active_count": len(active_entries)},
                    )
            elif existing_state not in ("rolled_back", "aborted_no_changes"):
                raise BridgeError(
                    "unrecovered_journal_exists",
                    f"An existing rename_journal.json (state={existing_state!r}) requires recovery or rollback before starting a new rename",
                    {"journal_path": str(journal_path), "state": existing_state},
                )

        # Plan & scan external project references inside lock so disk state & collisions are authoritative.
        plan, needs_summary, issues = _plan_renames(notes, root, summary_map)
        target_paths = [Path(e["old_path"]) for e in plan] + [Path(e["new_path"]) for e in plan]
        external_refs, unreadable_projects = _scan_external_project_references(target_paths, known_roots)
        if unreadable_projects:
            raise BridgeError(
                "external_project_scan_failed",
                f"Refusing to rename: {len(unreadable_projects)} known project manifest(s) could not be read or validated",
                {"unreadable_project_manifests": unreadable_projects},
            )
        if external_refs:
            raise BridgeError(
                "external_project_reference_detected",
                f"Refusing to rename: {len(external_refs)} file(s) are linked by existing Roughcut project(s)",
                {"external_project_references": external_refs},
            )
        journal: dict[str, Any] = {
            "format": "roughcut-rename-journal",
            "schema_version": 2,
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
            "root": str(root),
            "notes_path": str(Path(args.notes).resolve()),
            "summary_map": summary_map,
            "state": "in_progress",
            "entries": plan,
        }
        # Write-Ahead Journal BEFORE executing the first rename.
        _atomic_write_json(journal_path, journal)

        renamed_so_far = 0
        try:
            for entry in journal["entries"]:
                src_path = Path(entry["old_path"])
                dst_path = Path(entry["new_path"])
                _rename_no_clobber(src_path, dst_path)
                entry["status"] = "renamed"
                entry["renamed_at"] = _utc_now()
                renamed_so_far += 1
                journal["updated_at"] = _utc_now()
                _atomic_write_json(journal_path, journal)
        except Exception:
            if renamed_so_far == 0 and all(
                Path(e["old_path"]).exists() and not Path(e["new_path"]).exists()
                for e in journal["entries"]
            ):
                journal["state"] = "aborted_no_changes"
                journal["updated_at"] = _utc_now()
                _atomic_write_json(journal_path, journal)
            raise

        journal["state"] = "completed"
        journal["updated_at"] = _utc_now()
        _atomic_write_json(journal_path, journal)

        active_rel_map = {
            e["old_relative_path"]: e["new_relative_path"]
            for e in journal["entries"]
            if e["status"] == "renamed"
        }
        rename_map_path = _publish_rename_map(out_dir, root, journal)
        index_payload = _build_material_index(
            notes, root, summary_map=summary_map, active_rel_map=active_rel_map, renamed_applied=bool(active_rel_map)
        )
        index_path = out_dir / "material_index.json"
        _atomic_write_json(index_path, index_payload)

    return {
        "ok": True,
        "command": "apply-rename",
        "dry_run": False,
        "root": str(root),
        "renamed_count": len(active_rel_map),
        "rename_journal_path": str(journal_path),
        "rename_map_path": str(rename_map_path),
        "material_index_path": str(index_path),
        "needs_agent_content_summary": needs_summary,
        "issues": issues,
        "post_import_warning": index_payload["post_import_warning"],
    }


def _classify_journal_entry(entry: dict[str, Any], root: Path) -> str:
    old_path = _resolve_within_root(root, entry["old_relative_path"])
    new_path = _resolve_within_root(root, entry["new_relative_path"])
    if old_path.name.casefold() == new_path.name.casefold():
        return "conflict"
    identity = entry["identity"]
    old_exists = old_path.exists()
    new_exists = new_path.exists()

    if old_exists and not new_exists:
        if _identity_matches(old_path, identity):
            return "only_old"
        return "conflict"
    if new_exists and not old_exists:
        if _identity_matches(new_path, identity):
            return "only_new"
        return "conflict"
    if old_exists and new_exists:
        try:
            same = os.path.samefile(old_path, new_path)
            nlink = os.stat(old_path).st_nlink
        except OSError:
            same = False
            nlink = 0
        if same and nlink >= 2 and _identity_matches(old_path, identity):
            return "dual_samefile"
        return "conflict"
    return "missing_both"


def _verify_locked_doc_root(
    pre_doc_root: Any,
    post_doc_root: Any,
    args_root: str | None,
    expected_root: Path,
    label: str,
) -> None:
    def _norm_opt_root(val: Any) -> str | None:
        if isinstance(val, str) and val.strip():
            return _canonical_lock_key(Path(val).expanduser().resolve())
        return None

    pre_norm = _norm_opt_root(pre_doc_root)
    post_norm = _norm_opt_root(post_doc_root)
    if pre_norm != post_norm:
        raise BridgeError(
            "journal_root_changed",
            f"{label} media root changed before transaction lock was acquired; re-run explicitly",
        )
    locked_raw_root = args_root or post_doc_root
    if not isinstance(locked_raw_root, str) or not locked_raw_root.strip():
        raise BridgeError("missing_root_path", f"Media root missing from locked {label}")
    locked_root = Path(locked_raw_root).expanduser().resolve()
    if _canonical_lock_key(locked_root) != _canonical_lock_key(expected_root):
        raise BridgeError(
            "journal_root_changed",
            f"{label} resolved media root no longer matches locked root; re-run explicitly",
        )


def cmd_recover_rename(args: argparse.Namespace) -> dict[str, Any]:
    journal_path = Path(args.journal).expanduser().resolve()
    if not journal_path.is_file():
        raise BridgeError("journal_not_found", f"Journal not found: {journal_path}")
    raw_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    if not isinstance(raw_journal, dict) or raw_journal.get("format") != "roughcut-rename-journal":
        raise BridgeError("invalid_journal", "Invalid rename_journal.json format")

    notes, root = _load_notes(Path(args.notes), args.root or raw_journal.get("root"))
    out_dir = _resolve_out_dir(root, args.out_dir or str(journal_path.parent))
    known_roots = [Path(p).expanduser() for p in (args.known_projects_root or [])]

    with _tx_lock(root, journal_path.parent, out_dir):
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BridgeError("invalid_journal", f"Failed to re-read rename_journal.json inside lock: {exc}") from exc
        if not isinstance(journal, dict) or journal.get("format") != "roughcut-rename-journal":
            raise BridgeError("invalid_journal", "Invalid rename_journal.json format after lock acquisition")
        _verify_locked_doc_root(raw_journal.get("root"), journal.get("root"), args.root, root, "rename_journal.json")
        saved_summary_map = journal.get("summary_map") if isinstance(journal.get("summary_map"), dict) else {}
        entries = journal.get("entries") or []

        states: list[tuple[dict[str, Any], str]] = []
        for entry in entries:
            state = _classify_journal_entry(entry, root)
            if state in ("conflict", "missing_both"):
                raise BridgeError(
                    "recovery_conflict",
                    f"Cannot safely recover entry {entry['old_relative_path']} -> {entry['new_relative_path']} (disk state: {state})",
                    {"entry": entry, "disk_state": state},
                )
            states.append((entry, state))

        if args.mode == "reconcile-index":
            dual_entries = [e["old_relative_path"] for e, st in states if st == "dual_samefile"]
            if dual_entries:
                raise BridgeError(
                    "hardlink_dual_path_present",
                    "Hardlink-interrupted dual-path entries detected; reconcile-index refuses to delete links. "
                    "Run recover-rename --mode complete or rollback-rename explicitly.",
                    {"dual_path_entries": dual_entries},
                )
            active_rel_map: dict[str, str] = {}
            for entry, st in states:
                if st == "only_new":
                    entry["status"] = "renamed"
                    active_rel_map[entry["old_relative_path"]] = entry["new_relative_path"]
                else:
                    entry["status"] = "planned"
            journal["state"] = "reconciled"
            journal["updated_at"] = _utc_now()
            _atomic_write_json(journal_path, journal)
            rename_map_path = _publish_rename_map(out_dir, root, journal)
            index_payload = _build_material_index(
                notes, root, summary_map=saved_summary_map, active_rel_map=active_rel_map, renamed_applied=bool(active_rel_map)
            )
            index_path = out_dir / "material_index.json"
            _atomic_write_json(index_path, index_payload)
            return {
                "ok": True,
                "command": "recover-rename",
                "mode": "reconcile-index",
                "root": str(root),
                "renamed_count": len(active_rel_map),
                "pending_count": sum(1 for _, st in states if st == "only_old"),
                "rename_map_path": str(rename_map_path),
                "material_index_path": str(index_path),
            }

        # --mode complete moves media on disk -> must enforce external ref scan + confirmation.
        if not args.confirm_no_external_refs:
            raise BridgeError(
                "external_refs_unconfirmed",
                "Refusing to run recover-rename --mode complete without --confirm-no-external-refs",
            )
        moving_paths: list[Path] = []
        for entry, st in states:
            if st in ("only_old", "dual_samefile"):
                moving_paths.append(_resolve_within_root(root, entry["old_relative_path"]))
                moving_paths.append(_resolve_within_root(root, entry["new_relative_path"]))
        external_refs, unreadable_projects = _scan_external_project_references(moving_paths, known_roots)
        if unreadable_projects:
            raise BridgeError(
                "external_project_scan_failed",
                f"Refusing to complete recovery: {len(unreadable_projects)} known project manifest(s) could not be read",
                {"unreadable_project_manifests": unreadable_projects},
            )
        if external_refs:
            raise BridgeError(
                "external_project_reference_detected",
                f"Refusing to complete recovery: {len(external_refs)} file(s) are linked by existing Roughcut project(s)",
                {"external_project_references": external_refs},
            )

        deduplicated = 0
        completed_now = 0
        for entry, st in states:
            old_path = _resolve_within_root(root, entry["old_relative_path"])
            new_path = _resolve_within_root(root, entry["new_relative_path"])
            if st == "only_new":
                entry["status"] = "renamed"
            elif st == "dual_samefile":
                _verify_dual_hardlink_safe_to_unlink(old_path, new_path, entry["identity"])
                os.unlink(old_path)
                entry["status"] = "renamed"
                entry["recovered_at"] = _utc_now()
                deduplicated += 1
            elif st == "only_old":
                _rename_no_clobber(old_path, new_path)
                entry["status"] = "renamed"
                entry["renamed_at"] = _utc_now()
                completed_now += 1
            journal["updated_at"] = _utc_now()
            _atomic_write_json(journal_path, journal)

        journal["state"] = "completed"
        journal["updated_at"] = _utc_now()
        _atomic_write_json(journal_path, journal)

        active_rel_map = {
            e["old_relative_path"]: e["new_relative_path"]
            for e in entries
            if e["status"] == "renamed"
        }
        rename_map_path = _publish_rename_map(out_dir, root, journal)
        index_payload = _build_material_index(
            notes, root, summary_map=saved_summary_map, active_rel_map=active_rel_map, renamed_applied=bool(active_rel_map)
        )
        index_path = out_dir / "material_index.json"
        _atomic_write_json(index_path, index_payload)
        return {
            "ok": True,
            "command": "recover-rename",
            "mode": "complete",
            "root": str(root),
            "renamed_count": len(active_rel_map),
            "completed_now": completed_now,
            "deduplicated_hardlinks": deduplicated,
            "rename_map_path": str(rename_map_path),
            "material_index_path": str(index_path),
        }


def cmd_rollback_rename(args: argparse.Namespace) -> dict[str, Any]:
    if not args.journal and not args.rename_map:
        raise BridgeError("missing_rollback_source", "Specify --journal or --rename-map for rollback-rename")

    source_path = Path(args.journal or args.rename_map).expanduser().resolve()
    if not source_path.is_file():
        raise BridgeError("rollback_source_not_found", f"Rollback file not found: {source_path}")
    raw_doc = json.loads(source_path.read_text(encoding="utf-8"))
    if not isinstance(raw_doc, dict) or raw_doc.get("format") not in ("roughcut-rename-journal", "roughcut-rename-map"):
        raise BridgeError("invalid_rollback_source", "Rollback source must be rename_journal.json or rename_map.json")

    raw_root = args.root or raw_doc.get("root")
    if not isinstance(raw_root, str) or not raw_root.strip():
        raise BridgeError("missing_root_path", "Media root missing from rollback source; pass --root")
    root = Path(raw_root).expanduser().resolve()
    out_dir = _resolve_out_dir(root, args.out_dir or str(source_path.parent))
    known_roots = [Path(p).expanduser() for p in (args.known_projects_root or [])]

    def _classify_for_rollback(doc_obj: dict[str, Any]) -> tuple[list[tuple[dict[str, Any], str]], list[dict[str, Any]], list[dict[str, str]]]:
        entries_local = doc_obj.get("entries") or []
        classified_local: list[tuple[dict[str, Any], str]] = []
        for entry in reversed(entries_local):
            st = _classify_journal_entry(entry, root)
            if st in ("conflict", "missing_both"):
                raise BridgeError(
                    "rollback_conflict",
                    f"Cannot safely rollback {entry['new_relative_path']} -> {entry['old_relative_path']} (disk state: {st})",
                    {"entry": entry, "disk_state": st},
                )
            classified_local.append((entry, st))
        moving: list[Path] = []
        for entry, st in classified_local:
            if st in ("only_new", "dual_samefile"):
                moving.append(_resolve_within_root(root, entry["new_relative_path"]))
                moving.append(_resolve_within_root(root, entry["old_relative_path"]))
        ext_refs, unread = _scan_external_project_references(moving, known_roots)
        return classified_local, ext_refs, unread

    if args.dry_run:
        classified, external_refs, unreadable_projects = _classify_for_rollback(raw_doc)
        return {
            "ok": True,
            "command": "rollback-rename",
            "dry_run": True,
            "root": str(root),
            "external_project_references": external_refs,
            "unreadable_project_manifests": unreadable_projects,
            "rollback_allowed": not external_refs and not unreadable_projects,
            "planned_rollbacks": [
                {
                    "asset_id": e["asset_id"],
                    "from": e["new_relative_path"],
                    "to": e["old_relative_path"],
                    "disk_state": st,
                }
                for e, st in classified
                if st in ("only_new", "dual_samefile")
            ],
        }

    if not args.confirm_no_external_refs:
        raise BridgeError(
            "external_refs_unconfirmed",
            "Refusing to run rollback-rename without explicit --confirm-no-external-refs confirmation",
        )

    with _tx_lock(root, source_path.parent, out_dir):
        try:
            doc = json.loads(source_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BridgeError("invalid_rollback_source", f"Failed to re-read rollback source inside lock: {exc}") from exc
        if not isinstance(doc, dict) or doc.get("format") not in ("roughcut-rename-journal", "roughcut-rename-map"):
            raise BridgeError("invalid_rollback_source", "Rollback source changed format before lock acquisition")
        _verify_locked_doc_root(raw_doc.get("root"), doc.get("root"), args.root, root, "Rollback source")
        entries = doc.get("entries") or []
        classified, external_refs, unreadable_projects = _classify_for_rollback(doc)
        if unreadable_projects:
            raise BridgeError(
                "external_project_scan_failed",
                f"Refusing to rollback: {len(unreadable_projects)} known project manifest(s) could not be read",
                {"unreadable_project_manifests": unreadable_projects},
            )
        if external_refs:
            raise BridgeError(
                "external_project_reference_detected",
                f"Refusing to rollback: {len(external_refs)} file(s) are linked by existing Roughcut project(s)",
                {"external_project_references": external_refs},
            )

        rolled_back = 0
        deduplicated = 0
        restored_rel_map: dict[str, str] = {}

        for entry, st in classified:
            old_path = _resolve_within_root(root, entry["old_relative_path"])
            new_path = _resolve_within_root(root, entry["new_relative_path"])
            if st == "dual_samefile":
                _verify_dual_hardlink_safe_to_unlink(old_path, new_path, entry["identity"])
                os.unlink(new_path)
                entry["status"] = "rolled_back"
                entry["rolled_back_at"] = _utc_now()
                deduplicated += 1
                rolled_back += 1
                restored_rel_map[entry["new_relative_path"]] = entry["old_relative_path"]
            elif st == "only_new":
                _rename_no_clobber(new_path, old_path)
                entry["status"] = "rolled_back"
                entry["rolled_back_at"] = _utc_now()
                rolled_back += 1
                restored_rel_map[entry["new_relative_path"]] = entry["old_relative_path"]
            elif st == "only_old":
                entry["status"] = "rolled_back"
                restored_rel_map[entry["new_relative_path"]] = entry["old_relative_path"]

        doc["updated_at"] = _utc_now()
        if doc.get("format") == "roughcut-rename-journal":
            doc["state"] = "rolled_back"
            _atomic_write_json(source_path, doc)
            rename_map_path = _publish_rename_map(out_dir, root, doc)
        else:
            _atomic_write_json(source_path, doc)
            rename_map_path = source_path
            journal_sibling = out_dir / "rename_journal.json"
            if journal_sibling.is_file():
                try:
                    jdoc = json.loads(journal_sibling.read_text(encoding="utf-8"))
                    if isinstance(jdoc, dict) and jdoc.get("format") == "roughcut-rename-journal":
                        for je in jdoc.get("entries") or []:
                            if je.get("new_relative_path") in restored_rel_map:
                                je["status"] = "rolled_back"
                        jdoc["state"] = "rolled_back"
                        jdoc["updated_at"] = _utc_now()
                        _atomic_write_json(journal_sibling, jdoc)
                except (OSError, json.JSONDecodeError):
                    pass

        # Re-publish material_index.json matching exact current disk reality.
        notes_arg = args.notes or (doc.get("notes_path") if isinstance(doc.get("notes_path"), str) else None)
        index_path: Path | None = None
        if notes_arg and Path(notes_arg).is_file():
            notes, _ = _load_notes(Path(notes_arg), str(root))
            saved_summary_map = doc.get("summary_map") if isinstance(doc.get("summary_map"), dict) else {}
            active_rel_map = {
                e["old_relative_path"]: e["new_relative_path"]
                for e in entries
                if e.get("status") == "renamed"
            }
            index_payload = _build_material_index(
                notes, root, summary_map=saved_summary_map, active_rel_map=active_rel_map, renamed_applied=bool(active_rel_map)
            )
            index_path = out_dir / "material_index.json"
            _atomic_write_json(index_path, index_payload)
        else:
            index_path = _republish_existing_index_after_rollback(out_dir, restored_rel_map, root)

    return {
        "ok": True,
        "command": "rollback-rename",
        "dry_run": False,
        "root": str(root),
        "rolled_back_count": rolled_back,
        "deduplicated_hardlinks": deduplicated,
        "rename_map_path": str(rename_map_path),
        "material_index_path": str(index_path) if index_path else None,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Roughcut material-notes bridge CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="Read-only inspection of material notes JSON and disk state")
    p_inspect.add_argument("--notes", required=True, help="Path to local-material-notes JSON")
    p_inspect.add_argument("--root", help="Optional override for media root absolute path")
    p_inspect.add_argument("--summary-map", help="Optional JSON mapping asset_id/relative_path to short label")
    p_inspect.add_argument("--known-projects-root", action="append", default=[], help="Extra Roughcut projects dir to scan")

    p_build = sub.add_parser("build-index", help="Publish material_index.json without renaming media files")
    p_build.add_argument("--notes", required=True, help="Path to local-material-notes JSON")
    p_build.add_argument("--root", help="Optional override for media root absolute path")
    p_build.add_argument("--out-dir", help="Output directory (default: <root>/素材整理结果)")
    p_build.add_argument("--summary-map", help="Optional JSON mapping asset_id/relative_path to short label")

    p_apply = sub.add_parser("apply-rename", help="Transactional no-clobber video rename + material_index.json")
    p_apply.add_argument("--notes", required=True, help="Path to local-material-notes JSON")
    p_apply.add_argument("--root", help="Optional override for media root absolute path")
    p_apply.add_argument("--out-dir", help="Output directory (default: <root>/素材整理结果)")
    p_apply.add_argument("--summary-map", help="Optional JSON mapping asset_id/relative_path to short label")
    p_apply.add_argument("--known-projects-root", action="append", default=[], help="Extra Roughcut projects dir to scan")
    p_apply.add_argument("--dry-run", action="store_true", help="Preview renames without modifying disk")
    p_apply.add_argument(
        "--confirm-no-external-refs",
        action="store_true",
        help="Explicit user confirmation that files are not referenced by existing Roughcut/NLE projects",
    )

    p_recover = sub.add_parser("recover-rename", help="Recover an interrupted rename from rename_journal.json")
    p_recover.add_argument("--journal", required=True, help="Path to rename_journal.json")
    p_recover.add_argument("--notes", required=True, help="Path to local-material-notes JSON")
    p_recover.add_argument("--root", help="Optional override for media root absolute path")
    p_recover.add_argument("--out-dir", help="Output directory")
    p_recover.add_argument("--mode", choices=("complete", "reconcile-index"), required=True)
    p_recover.add_argument("--known-projects-root", action="append", default=[], help="Extra Roughcut projects dir to scan")
    p_recover.add_argument(
        "--confirm-no-external-refs",
        action="store_true",
        help="Required for --mode complete: explicit user confirmation of no external references",
    )

    p_rollback = sub.add_parser("rollback-rename", help="Identity-verified rollback of renamed videos")
    p_rollback.add_argument("--journal", help="Path to rename_journal.json")
    p_rollback.add_argument("--rename-map", help="Path to rename_map.json")
    p_rollback.add_argument("--notes", help="Optional path to local-material-notes JSON for index re-publication")
    p_rollback.add_argument("--root", help="Optional override for media root absolute path")
    p_rollback.add_argument("--out-dir", help="Output directory")
    p_rollback.add_argument("--known-projects-root", action="append", default=[], help="Extra Roughcut projects dir to scan")
    p_rollback.add_argument("--dry-run", action="store_true", help="Preview rollback without modifying disk")
    p_rollback.add_argument(
        "--confirm-no-external-refs",
        action="store_true",
        help="Required for non-dry-run rollback: explicit user confirmation of no external references",
    )

    return parser


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="strict")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "inspect": cmd_inspect,
        "build-index": cmd_build_index,
        "apply-rename": cmd_apply_rename,
        "recover-rename": cmd_recover_rename,
        "rollback-rename": cmd_rollback_rename,
    }
    try:
        result = handlers[args.command](args)
    except BridgeError as exc:
        print(
            json.dumps(
                {"ok": False, "error_code": exc.code, "message": exc.message, "details": exc.details},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    except FileExistsError as exc:
        print(
            json.dumps(
                {"ok": False, "error_code": "target_exists", "message": str(exc), "details": {}},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
