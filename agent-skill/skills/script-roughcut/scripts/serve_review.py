#!/usr/bin/env python3
"""Detached/foreground atomic-autosave HTTP server for script-roughcut review pages.

Subcommands:
  - start  : Validate HTML + state, write immutable per-package HTML snapshot, hot-swap
             or start a detached background daemon, verify /api/health, rollback to
             previous immutable snapshot on failure.
  - status : Verify live daemon identity (pid + server_id) via loopback /api/health.
             Redacts LAN tokens by default unless --show-authorized-urls is explicitly passed.
  - stop   : Verify live daemon identity (pid + server_id) via loopback /api/health
             before terminating (never kills an unrelated reused PID).
  - serve  : Foreground server (also invoked when legacy --html is passed without subcommand).

Security & Concurrency:
  - Default (local): binds 127.0.0.1 only (no firewall prompt).
  - Optional (--lan): binds dual-stack [::] (fallback 0.0.0.0) with 32-byte URL-safe
    access_token (passed via 0o600 config file, never argv), log redaction (token=REDACTED),
    per-session HttpOnly SameSite=Strict cookie isolation, strict same-origin & LAN Host check,
    and redacted unauthenticated /api/health.
  - Server-side monotonic state_revision + per-entry baseRev merge (zero Date.now() dependency).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime
import hashlib
import hmac
import html as html_lib
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit, urlunsplit

MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_BACKUPS = 100
DEFAULT_PREFERRED_PORT = 8765
DATA_EMBED_RE = re.compile(r"const\s+DATA\s*=\s*(\{[^\n]*\});\s*\n")
QUERY_PARAM_RE = re.compile(r"([?&])([^=&\s]+)=([^&\s]+)")
SAFE_QUERY_PARAM_RE = re.compile(r"([?&])([^=&\s\"'<>]+)=([^&\s\"'<>#;)]+)")
HEAD_CLOSE_RE = re.compile(r"</head>", re.IGNORECASE)
STAMP_SPLIT_RE = re.compile(r"\s*[–—-]\s*")
SUBCOMMANDS = {"start", "status", "stop", "serve", "_daemon"}

ROUGHCUT_RUNTIME_JSON = Path.home() / ".roughcut" / "runtime.json"
AUDIO_MAX_FILE_BYTES = 16 * 1024 * 1024  # 16 MiB per clip
AUDIO_SESSION_CACHE_LIMIT_BYTES = 64 * 1024 * 1024  # 64 MiB per session LRU
AUDIO_FFMPEG_TIMEOUT_SECONDS = 15.0
AUDIO_MAX_CLIP_SECONDS = 180.0
AUDIO_PAD_SECONDS = 2.0
TICKS_PER_SECOND = 120_000


class StatePackageMismatchError(ValueError):
    """Raised when an existing state file on disk belongs to a different package_id."""


class SessionLockBusyError(RuntimeError):
    """Raised when another start/stop process holds the per-session lock."""


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="strict")
            except Exception:
                pass


def redact_token_text(text: str, access_token: Optional[str] = None) -> str:
    def _mask_query_param(match: re.Match[str]) -> str:
        sep, raw_key, _raw_val = match.group(1), match.group(2), match.group(3)
        if unquote(raw_key).lower() == "token":
            return f"{sep}{raw_key}=REDACTED"
        return match.group(0)

    redacted = QUERY_PARAM_RE.sub(_mask_query_param, text)
    if access_token:
        redacted = redacted.replace(access_token, "REDACTED")
        encoded_tok = quote(access_token, safe="")
        if encoded_tok and encoded_tok != access_token:
            redacted = redacted.replace(encoded_tok, "REDACTED")
    return redacted


def _normalize_session_name(raw: Optional[str]) -> str:
    text = str(raw or "").strip()
    return text or "default"


def _stable_id_slug(
    text: str,
    fallback: str = "default",
    *,
    max_prefix: int = 32,
    cookie_safe: bool = False,
) -> str:
    normalized = str(text or "").strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    if cookie_safe:
        cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", normalized).strip("_")
    else:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", normalized).strip("._-")
    prefix = cleaned[:max_prefix] or fallback
    return f"{prefix}_{digest}"


def _safe_slug(text: str, fallback: str = "default") -> str:
    return _stable_id_slug(text, fallback=fallback)


def _safe_cookie_name(session_key: Optional[str], package_id: str) -> str:
    if session_key and session_key.strip():
        suffix = _stable_id_slug(session_key.strip(), fallback="default", max_prefix=28, cookie_safe=True)
    else:
        suffix = "pkg_" + hashlib.sha256(package_id.encode("utf-8")).hexdigest()[:12]
    return f"roughcut_review_session_{suffix}"


def _is_roughcut_project_dir(directory: Path) -> bool:
    if (directory / ".roughcut-project.lock").exists():
        return True
    if (directory / "project.json").is_file():
        markers = ("transcripts", "edits", "workflow", "drafts", "content-drafts", "proposals")
        if any((directory / m).exists() for m in markers):
            return True
    return False


def _assert_not_inside_roughcut_project(path: Path, label: str) -> None:
    resolved = path.expanduser().resolve()
    home_resolved = Path.home().resolve()
    cur = resolved if resolved.is_dir() else resolved.parent
    while True:
        if _is_roughcut_project_dir(cur):
            raise ValueError(
                f"Refusing to place {label} inside Roughcut project directory ({cur}). "
                "Store review service state and registry outside Roughcut projects."
            )
        if cur == cur.parent or cur == home_resolved:
            break
        cur = cur.parent


def _assert_write_path_isolated(
    path: Path,
    label: str,
    *,
    project_dir: Optional[Path] = None,
    media_dirs: Sequence[Path] = (),
) -> None:
    """Enforce bidirectional isolation: review state/backups/registry/cache/ready-json must neither live inside nor contain Roughcut projects or mapped media dirs."""
    _assert_not_inside_roughcut_project(path, label)
    resolved = path.expanduser().resolve()
    if project_dir is not None:
        proj_res = project_dir.expanduser().resolve()
        if resolved == proj_res or proj_res in resolved.parents or resolved in proj_res.parents:
            raise ValueError(
                f"Refusing to place {label} overlapping Roughcut project directory ({proj_res}). "
                "Store review service state, cache, and registry outside Roughcut projects."
            )
    for mdir in media_dirs:
        m_res = mdir.expanduser().resolve()
        if resolved == m_res or m_res in resolved.parents or resolved in m_res.parents:
            raise ValueError(
                f"Refusing to place {label} overlapping mapped source media directory ({m_res}). "
                "Store review service state, cache, and registry outside source media folders."
            )


def _atomic_write_bytes(path: Path, data: bytes, *, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        if mode is not None and os.name != "nt":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(path))
        if mode is not None and os.name != "nt":
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _atomic_write_json(path: Path, payload: Dict[str, Any], *, mode: Optional[int] = None) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw, mode=mode)


def _safe_inline_json(obj: Any) -> str:
    """Serialize RFC 8259-compliant JSON safely for embedding inside HTML <script>."""
    raw = json.dumps(obj, ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\u0021--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _parse_embedded_data_json(raw_json: str) -> Dict[str, Any]:
    """Parse embedded const DATA = {...}; JSON, tolerating legacy <\\/ and <\\!-- escapes."""
    unescaped = raw_json.replace("<\\/", "</").replace("<\\!--", "<!--")
    data = json.loads(unescaped)
    if not isinstance(data, dict):
        raise ValueError("Embedded DATA payload must be a JSON object.")
    return data


INLINE_URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]]+", re.IGNORECASE)
REL_URL_QUERY_RE = re.compile(r"(?:[A-Za-z0-9_./:-]*)(?:\?|&#0*63;|&#x0*3f;)[^\s\"'<>()\[\]]+", re.IGNORECASE)
ENTITY_QUERY_PARAM_RE = re.compile(
    r"(\?|&#0*63;|&#x0*3f;|&amp;|&#0*38;|&#x0*26;|&)([\t\r\n]*[^=&#?\"' <>]+)=([^&#\"'\s<>]*)",
    re.IGNORECASE,
)
HTML_ATTR_RE = re.compile(r"""([A-Za-z_][A-Za-z0-9_:-]*\s*=\s*)(?:"([^"]*)"|'([^']*)')""")
URL_CTRL_RE = re.compile(r"[\t\r\n]+")
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
SINGLE_BYTE_RANGE_RE = re.compile(r"^bytes=([0-9]{0,20})-([0-9]{0,20})$", re.IGNORECASE)
AUDIO_CACHE_CLIP_RE = re.compile(r"^rcclip_[A-Za-z0-9._-]+_[0-9a-f]{12}\.(?:m4a|wav)$")
AUDIO_CACHE_TMP_RE = re.compile(r"^\.rcclip_[A-Za-z0-9._-]+_[0-9a-f]{12}_[0-9a-f]{8}(?:_wav)?\.tmp$")


def _cleanup_owned_audio_cache(audio_cache_root: Path, session_cache_dir: Path) -> None:
    """Safely remove ONLY service-generated audio clip/tmp files and empty subdirs; NEVER calls rmtree."""
    if (
        audio_cache_root.is_symlink()
        or session_cache_dir.is_symlink()
        or not session_cache_dir.is_dir()
    ):
        return
    for dirpath, dirnames, filenames in os.walk(session_cache_dir, topdown=False, followlinks=False):
        cur_dir = Path(dirpath)
        if cur_dir.is_symlink():
            continue
        for fname in filenames:
            if not (AUDIO_CACHE_CLIP_RE.fullmatch(fname) or AUDIO_CACHE_TMP_RE.fullmatch(fname)):
                continue
            p = cur_dir / fname
            if p.is_symlink() or not p.is_file():
                continue
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            # rmdir() only removes a directory if it is completely empty (never touches non-owned files/dirs).
            cur_dir.rmdir()
        except OSError:
            pass


def _assert_audio_cache_safe(
    audio_cache_root: Path,
    session_cache_dir: Path,
    pkg_cache_dir: Optional[Path] = None,
    *,
    project_dir: Optional[Path] = None,
    media_dirs: Sequence[Path] = (),
) -> None:
    """Verify audio_cache directories are non-symlinks and strictly isolated from Roughcut projects and source media."""
    targets: List[Path] = [audio_cache_root, session_cache_dir]
    if pkg_cache_dir is not None:
        targets.append(pkg_cache_dir)
    for target in targets:
        if target.is_symlink():
            raise ValueError(f"Refusing to use symlinked audio cache directory: {target}")
        _assert_write_path_isolated(target, "audio_cache_dir", project_dir=project_dir, media_dirs=media_dirs)


def _sanitize_original_file(raw: Any) -> Optional[str]:
    """Sanitize original_file so no absolute path prefix or parent traversal leaks into downloaded HTML."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.lower().startswith("file://"):
        try:
            text = unquote(urlsplit(text).path)
        except Exception:
            pass
    is_abs_or_unsafe = (
        text.startswith(("/", "\\", "~"))
        or bool(WIN_DRIVE_RE.match(text))
        or ".." in text.replace("\\", "/").split("/")
    )
    norm = text.replace("\\", "/")
    norm = WIN_DRIVE_RE.sub("", norm)
    parts = [seg.strip() for seg in norm.split("/") if seg.strip() and seg.strip() not in (".", "..")]
    if not parts:
        return None
    if is_abs_or_unsafe:
        return "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1]
    return "/".join(parts[-2:]) if len(parts) > 2 else "/".join(parts)


def _unescape_html_twice(text: str) -> str:
    decoded = text
    for _ in range(2):
        nxt = html_lib.unescape(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    return decoded


def _whatwg_normalize_url(text: str) -> str:
    """Normalize HTML entities and strip ASCII tabs/newlines per WHATWG URL §4.3."""
    decoded = _unescape_html_twice(text)
    return URL_CTRL_RE.sub("", decoded).strip(" \x00\x01\x02\x03\x04\x05\x06\x07\x08\x0b\x0c\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f")


def _strip_token_from_url(url_str: str) -> str:
    text = str(url_str or "").strip()
    if not text:
        return ""
    uses_amp_entity = "&amp;" in text.lower()
    decoded = _whatwg_normalize_url(text)
    parsed = urlsplit(decoded)
    if not parsed.query:
        return text
    kept: List[str] = []
    removed = False
    for pair in parsed.query.split("&"):
        if not pair:
            continue
        raw_key = pair.split("=", 1)[0]
        if unquote(URL_CTRL_RE.sub("", raw_key)).strip().lower() == "token":
            removed = True
            continue
        kept.append(pair)
    if not removed:
        return text
    joiner = "&amp;" if uses_amp_entity else "&"
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, joiner.join(kept), parsed.fragment))


def _scrub_string_tokens(text: str, access_token: Optional[str] = None) -> str:
    val = text
    whatwg = _whatwg_normalize_url(val)
    if ("?" in whatwg or "&" in whatwg) and "token" in unquote(whatwg).lower():
        if " " not in whatwg and (re.match(r"^https?://", whatwg, re.IGNORECASE) or whatwg.startswith(("/", "?"))):
            stripped = _strip_token_from_url(val)
            if stripped != val:
                val = stripped
        val = INLINE_URL_RE.sub(lambda m: _strip_token_from_url(m.group(0)), val)
        whatwg_after = _whatwg_normalize_url(val)
        if ("?" in whatwg_after or "&" in whatwg_after) and "token" in unquote(whatwg_after).lower():
            val = REL_URL_QUERY_RE.sub(lambda m: _strip_token_from_url(m.group(0)), val)
            whatwg_after = _whatwg_normalize_url(val)
        if ("?" in whatwg_after or "&" in whatwg_after) and "token" in unquote(whatwg_after).lower():
            def _mask_rel_token(m: re.Match[str]) -> str:
                if unquote(_whatwg_normalize_url(m.group(2))).strip().lower() == "token":
                    return f"{m.group(1)}token=REDACTED"
                return m.group(0)
            val = ENTITY_QUERY_PARAM_RE.sub(_mask_rel_token, val)
    if access_token:
        val = val.replace(access_token, "REDACTED")
        enc_tok = quote(access_token, safe="")
        if enc_tok and enc_tok != access_token:
            val = val.replace(enc_tok, "REDACTED")
        html_tok = html_lib.escape(access_token, quote=True)
        if html_tok and html_tok != access_token:
            val = val.replace(html_tok, "REDACTED")
    return val


def _scrub_data_obj(obj: Any, access_token: Optional[str] = None) -> Any:
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl == "access_token" or kl.startswith("authorized_"):
                continue
            clean_k = _scrub_string_tokens(k, access_token=access_token) if isinstance(k, str) else k
            out[clean_k] = _scrub_data_obj(v, access_token=access_token)
        return out
    if isinstance(obj, list):
        return [_scrub_data_obj(item, access_token=access_token) for item in obj]
    if isinstance(obj, str):
        return _scrub_string_tokens(obj, access_token=access_token)
    return obj


def _sanitize_outside_data(segment: str, access_token: Optional[str] = None) -> str:
    def _scrub_attr(m: re.Match[str]) -> str:
        prefix = m.group(1)
        if m.group(2) is not None:
            quote_ch, raw_val = '"', m.group(2)
        else:
            quote_ch, raw_val = "'", m.group(3) or ""
        unesc = _unescape_html_twice(raw_val)
        whatwg = _whatwg_normalize_url(raw_val)
        needs_scrub = (
            ("?" in whatwg or "&" in whatwg) and "token" in unquote(whatwg).lower()
        ) or (bool(access_token) and (access_token in unesc or access_token in whatwg))
        if not needs_scrub:
            return m.group(0)
        if " " not in whatwg and (re.match(r"^https?://", whatwg, re.IGNORECASE) or whatwg.startswith(("/", "?"))):
            scrubbed_val = _strip_token_from_url(whatwg)
        else:
            scrubbed_val = _scrub_string_tokens(whatwg, access_token=access_token)
        scrubbed_val = _scrub_string_tokens(scrubbed_val, access_token=access_token)
        escaped = html_lib.escape(scrubbed_val, quote=False)
        if quote_ch == '"':
            escaped = escaped.replace('"', "&quot;")
        else:
            escaped = escaped.replace("'", "&#x27;")
        return f"{prefix}{quote_ch}{escaped}{quote_ch}"

    cleaned = HTML_ATTR_RE.sub(_scrub_attr, segment)
    cleaned = _scrub_string_tokens(cleaned, access_token=access_token)
    return cleaned


def _sanitize_html_for_download(html_bytes: bytes, access_token: Optional[str] = None) -> bytes:
    """Structurally scrub tokens, authorized URLs, and absolute original_file paths from embedded DATA."""
    text = html_bytes.decode("utf-8")
    m = DATA_EMBED_RE.search(text)
    if not m:
        return _sanitize_outside_data(text, access_token=access_token).encode("utf-8")
    prefix = _sanitize_outside_data(text[: m.start()], access_token=access_token)
    suffix = _sanitize_outside_data(text[m.end() :], access_token=access_token)
    data_obj = _parse_embedded_data_json(m.group(1))
    scrubbed_obj = _scrub_data_obj(data_obj, access_token=access_token)
    if isinstance(scrubbed_obj, dict) and isinstance(scrubbed_obj.get("entries"), list):
        for entry in scrubbed_obj["entries"]:
            if isinstance(entry, dict) and "original_file" in entry:
                sanitized_orig = _sanitize_original_file(entry.get("original_file"))
                if sanitized_orig is not None:
                    entry["original_file"] = sanitized_orig
                else:
                    entry.pop("original_file", None)
    if isinstance(scrubbed_obj, dict) and isinstance(scrubbed_obj.get("sources"), list):
        for src in scrubbed_obj["sources"]:
            if not isinstance(src, dict):
                continue
            for fk in ("original_file", "filename"):
                if fk in src:
                    sanitized_src = _sanitize_original_file(src.get(fk))
                    if sanitized_src is not None:
                        src[fk] = sanitized_src
                    else:
                        src.pop(fk, None)
    safe_json = _safe_inline_json(scrubbed_obj)
    return (prefix + f"const DATA = {safe_json};\n" + suffix).encode("utf-8")


def _inject_snapshot_meta(raw_html_bytes: bytes, snapshot_sha12: str) -> bytes:
    """Inject immutable <meta name='roughcut-snapshot-sha'> before </head> (or prepend if absent)."""
    text = raw_html_bytes.decode("utf-8")
    meta_tag = f'<meta name="roughcut-snapshot-sha" content="{snapshot_sha12}">'
    if HEAD_CLOSE_RE.search(text):
        injected = HEAD_CLOSE_RE.sub(lambda m: f"  {meta_tag}\n{m.group(0)}", text, count=1)
    else:
        injected = f"{meta_tag}\n{text}"
    return injected.encode("utf-8")


def _extract_embedded_data_from_bytes(html_bytes: bytes, source_label: str = "<html_bytes>") -> Dict[str, Any]:
    text = html_bytes.decode("utf-8")
    m = DATA_EMBED_RE.search(text)
    if not m:
        raise ValueError(f"Could not locate embedded 'const DATA = ...;' payload in {source_label}")
    data = _parse_embedded_data_json(m.group(1))
    if not data.get("package_id"):
        raise ValueError(f"Embedded DATA in {source_label} lacks required 'package_id'.")
    return data


def extract_metadata_from_bytes(html_bytes: bytes, source_label: str = "<html_bytes>") -> Dict[str, Any]:
    data = _extract_embedded_data_from_bytes(html_bytes, source_label)
    return {
        "package_id": str(data["package_id"]),
        "draft_id": data.get("draft_id"),
        "draft_schema_version": data.get("draft_schema_version"),
        "draft_content_hash": data.get("draft_content_hash"),
        "content_draft_ref": data.get("content_draft_ref"),
        "run_id": data.get("run_id"),
        "version_label": data.get("version_label"),
        "draft_anchor_id": data.get("draft_anchor_id"),
        "title": str(data.get("title") or Path(source_label).stem),
        "version": str(data.get("version") or ""),
        "mode": str(data.get("mode") or "review"),
    }


def extract_metadata_from_html(html_path: Path) -> Dict[str, Any]:
    return extract_metadata_from_bytes(html_path.read_bytes(), str(html_path))


def _validate_transcripts_coupling(
    review_meta: Dict[str, Any],
    transcripts_bytes: bytes,
    source_label: str = "<transcripts_html>",
) -> Dict[str, Any]:
    """Verify companion transcripts HTML matches the served review package and draft version."""
    tdata = _extract_embedded_data_from_bytes(transcripts_bytes, source_label)
    if tdata.get("page_kind") != "transcripts" or not isinstance(tdata.get("sources"), list) or not isinstance(tdata.get("paragraphs"), list):
        raise ValueError(f"Companion HTML {source_label} is not a valid transcripts page (missing page_kind='transcripts'/sources/paragraphs).")
    t_pkg = str(tdata["package_id"])
    r_pkg = str(review_meta["package_id"])
    if t_pkg != r_pkg:
        raise ValueError(
            f"Transcripts HTML package_id ({t_pkg!r}) does not match review HTML package_id ({r_pkg!r})."
        )
    r_hash = str(review_meta.get("draft_content_hash") or "").strip().lower()
    t_hash = str(tdata.get("draft_content_hash") or "").strip().lower()
    if (r_hash or t_hash) and r_hash != t_hash:
        raise ValueError(
            f"Transcripts HTML draft_content_hash ({t_hash[:12] or 'missing'}) does not match review HTML ({r_hash[:12] or 'missing'})."
        )
    r_did = str(review_meta.get("draft_id") or "").strip()
    t_did = str(tdata.get("draft_id") or "").strip()
    if (r_did or t_did) and r_did != t_did:
        raise ValueError(
            f"Transcripts HTML draft_id ({t_did!r}) does not match review HTML ({r_did!r})."
        )
    return {
        "package_id": t_pkg,
        "draft_id": t_did or None,
        "draft_content_hash": t_hash or None,
        "view_hash": str(tdata.get("view_hash") or "").strip() or None,
        "title": str(tdata.get("title") or Path(source_label).stem),
    }


def _build_transcript_audio_index(
    tdata: Dict[str, Any],
    source_catalog: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Build server-side per-source segment allowlist strictly from frozen transcripts HTML DATA."""
    by_sid = source_catalog.get("by_source_id") or {}
    by_dname = source_catalog.get("by_display_name") or {}
    by_bname = source_catalog.get("by_basename") or {}
    sources_meta: Dict[str, Dict[str, Any]] = {}
    for s in tdata.get("sources") or []:
        if isinstance(s, dict) and s.get("source_id"):
            sources_meta[str(s["source_id"]).strip()] = s

    index: Dict[str, Dict[str, Any]] = {}
    for sid, sm in sources_meta.items():
        matched: Optional[Dict[str, Any]] = None
        if sid in by_sid:
            matched = by_sid[sid]
        if matched is None:
            dname = str(sm.get("display_name") or "").strip()
            if dname:
                cands = by_dname.get(dname) or []
                if len(cands) == 1:
                    matched = cands[0]
        if matched is None:
            orig_file = str(sm.get("original_file") or sm.get("filename") or "").strip()
            if orig_file:
                bname = Path(orig_file.replace("\\", "/")).name
                cands = by_bname.get(bname) or []
                if len(cands) == 1:
                    matched = cands[0]
        if matched is None:
            continue
        index[sid] = {
            "media_path": matched["media_path"],
            "is_copied": bool(matched.get("is_copied")),
            "project_root": matched.get("project_root"),
            "seg_by_id": {},
            "seg_count": 0,
        }

    for p in tdata.get("paragraphs") or []:
        if not isinstance(p, dict):
            continue
        sid = str(p.get("source_id") or "").strip()
        bucket = index.get(sid)
        if bucket is None:
            continue
        seg_by_id = bucket["seg_by_id"]
        for seg in p.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            seg_id = str(seg.get("segment_id") or "").strip()
            if not seg_id or seg_id in seg_by_id:
                continue
            try:
                if seg.get("start_sec") is not None and seg.get("end_sec") is not None:
                    s_sec = float(seg["start_sec"])
                    e_sec = float(seg["end_sec"])
                elif seg.get("start_ticks") is not None and seg.get("end_ticks") is not None:
                    s_sec = float(seg["start_ticks"]) / 120_000.0
                    e_sec = float(seg["end_ticks"]) / 120_000.0
                else:
                    continue
            except (TypeError, ValueError):
                continue
            if s_sec < 0 or e_sec < s_sec:
                continue
            seg_by_id[seg_id] = {
                "idx": bucket["seg_count"],
                "start_sec": round(s_sec, 3),
                "end_sec": round(e_sec, 3),
            }
            bucket["seg_count"] += 1

    # Drop sources that ended up with zero valid segments
    return {sid: rec for sid, rec in index.items() if rec["seg_by_id"]}


def _discover_ffmpeg(explicit: Optional[str] = None) -> Optional[str]:
    """Locate ffmpeg: explicit --ffmpeg -> ROUGHCUT_FFMPEG -> ~/.roughcut/runtime.json -> PATH."""
    if explicit is not None:
        raw = str(explicit).strip()
        if not raw:
            return None
        p = Path(raw).expanduser()
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
        return None

    env_val = os.environ.get("ROUGHCUT_FFMPEG")
    if env_val:
        p = Path(env_val).expanduser()
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)

    if ROUGHCUT_RUNTIME_JSON.is_file():
        try:
            rt = json.loads(ROUGHCUT_RUNTIME_JSON.read_text(encoding="utf-8"))
            cmd = (rt.get("ffmpeg") or {}).get("command")
            if cmd and Path(cmd).is_file() and os.access(cmd, os.X_OK):
                return str(cmd)
        except Exception:
            pass

    return shutil.which("ffmpeg")


def _parse_tc_seconds(raw: str) -> Optional[float]:
    text = str(raw or "").strip()
    if not text:
        return None
    parts = text.split(":")
    try:
        if len(parts) == 2:
            sec = int(parts[0]) * 60 + float(parts[1])
        elif len(parts) == 3:
            sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        else:
            return None
    except ValueError:
        return None
    return sec if sec >= 0 else None


def _ticks_pair_raw(obj: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    raw_s = obj.get("start_ticks") if obj.get("start_ticks") is not None else obj.get("startTicks")
    raw_e = obj.get("end_ticks") if obj.get("end_ticks") is not None else obj.get("endTicks")
    if (
        raw_s is None
        or raw_e is None
        or isinstance(raw_s, bool)
        or isinstance(raw_e, bool)
        or not isinstance(raw_s, int)
        or not isinstance(raw_e, int)
    ):
        return None
    if raw_s < 0 or raw_e <= raw_s:
        return None
    return raw_s, raw_e


def _ticks_pair_seconds(obj: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    raw_pair = _ticks_pair_raw(obj)
    if raw_pair is None:
        return None
    return round(raw_pair[0] / float(TICKS_PER_SECOND), 3), round(raw_pair[1] / float(TICKS_PER_SECOND), 3)


def _single_continuous_cover_ticks(
    tick_pairs: List[Tuple[int, int]],
    raw_cr: Any,
) -> bool:
    if not isinstance(raw_cr, list) or len(raw_cr) != 1 or len(tick_pairs) < 2:
        return False
    cr = raw_cr[0]
    if not isinstance(cr, dict):
        return False
    fr = cr.get("first_ref")
    rc = cr.get("ref_count")
    if (
        isinstance(fr, bool)
        or not isinstance(fr, int)
        or isinstance(rc, bool)
        or not isinstance(rc, int)
        or fr != 0
        or rc != len(tick_pairs)
    ):
        return False
    cr_ticks = _ticks_pair_raw(cr)
    return cr_ticks == (tick_pairs[0][0], tick_pairs[-1][1])


def _tick_pairs_zero_gap(tick_pairs: List[Tuple[int, int]]) -> bool:
    if not tick_pairs:
        return False
    if len(tick_pairs) == 1:
        return True
    running_end = tick_pairs[0][1]
    for st, et in tick_pairs[1:]:
        if st < tick_pairs[0][0] or st > running_end:
            return False
        if et > running_end:
            running_end = et
    return True


def _entry_core_seconds(entry: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    if entry.get("nonContiguousAudio") is True:
        return None

    # 0. Inspect refs[] first to enforce Core playback_groups() contiguity fail-closed
    raw_refs = entry.get("refs")
    refs_bounds: Optional[Tuple[float, float]] = None
    if isinstance(raw_refs, list) and raw_refs:
        ref_tick_pairs: List[Tuple[int, int]] = []
        ref_sids: set[str] = set()
        valid_refs = True
        prev_s = -1
        for r in raw_refs:
            if not isinstance(r, dict):
                valid_refs = False
                break
            rp = _ticks_pair_raw(r)
            if rp is None or rp[0] < prev_s:
                valid_refs = False
                break
            prev_s = rp[0]
            ref_tick_pairs.append(rp)
            rsid = str(r.get("source_id") or "").strip()
            if rsid:
                ref_sids.add(rsid)
        if not valid_refs:
            # Out-of-order or malformed multi-ref entry: fail closed instead of falling through to coarse stamp/startSeconds
            return None
        if ref_tick_pairs:
            raw_cr = entry.get("continuous_ranges")
            has_cr = isinstance(raw_cr, list) and len(raw_cr) > 0
            single_group = (
                len(ref_sids) <= 1
                and (
                    len(ref_tick_pairs) == 1
                    or _single_continuous_cover_ticks(ref_tick_pairs, raw_cr)
                    or (not has_cr and _tick_pairs_zero_gap(ref_tick_pairs))
                )
            )
            if not single_group:
                # Multi-group refs[] card: NEVER collapse unmerged cut gaps into one continuous slice
                return None
            max_end = max(rp[1] for rp in ref_tick_pairs)
            if max_end > ref_tick_pairs[0][0]:
                refs_bounds = (
                    round(ref_tick_pairs[0][0] / float(TICKS_PER_SECOND), 3),
                    round(max_end / float(TICKS_PER_SECOND), 3),
                )

    # 1. Authoritative block/word-level Core ticks take highest precedence on single-group cards
    direct_ticks = _ticks_pair_seconds(entry)
    if direct_ticks is not None:
        return direct_ticks

    # 2. Single-group contiguous refs[] ticks
    if refs_bounds is not None:
        return refs_bounds

    # 3. Tick-bearing audioSegments (only when zero-gap contiguous or covered by one continuous_ranges)
    raw_asegs = entry.get("audioSegments")
    if isinstance(raw_asegs, list) and raw_asegs:
        seg_tick_pairs: List[Tuple[int, int]] = []
        valid_segs = True
        prev_s = -1
        for seg in raw_asegs:
            if not isinstance(seg, dict):
                valid_segs = False
                break
            sp = _ticks_pair_raw(seg)
            if sp is None or sp[0] < prev_s:
                valid_segs = False
                break
            prev_s = sp[0]
            seg_tick_pairs.append(sp)
        if valid_segs and seg_tick_pairs:
            raw_cr = entry.get("continuous_ranges")
            has_cr = isinstance(raw_cr, list) and len(raw_cr) > 0
            single_seg_group = (
                len(seg_tick_pairs) == 1
                or _single_continuous_cover_ticks(seg_tick_pairs, raw_cr)
                or (not has_cr and _tick_pairs_zero_gap(seg_tick_pairs))
            )
            if not single_seg_group:
                return None
            max_end = max(sp[1] for sp in seg_tick_pairs)
            if max_end > seg_tick_pairs[0][0]:
                return (
                    round(seg_tick_pairs[0][0] / float(TICKS_PER_SECOND), 3),
                    round(max_end / float(TICKS_PER_SECOND), 3),
                )

    # 4. Explicit startSeconds / endSeconds
    if entry.get("startSeconds") is not None and entry.get("endSeconds") is not None:
        try:
            s = float(entry["startSeconds"])
            e = float(entry["endSeconds"])
            if s >= 0 and e > s:
                return round(s, 3), round(e, 3)
        except (TypeError, ValueError):
            pass

    # 5. Coarse stamp fallback
    stamp = str(entry.get("stamp") or "").strip()
    if stamp:
        parts = STAMP_SPLIT_RE.split(stamp)
        if len(parts) == 2:
            s = _parse_tc_seconds(parts[0])
            e = _parse_tc_seconds(parts[1])
            if s is not None and e is not None and e > s:
                return round(s, 3), round(e, 3)
    return None


def _load_media_sources(
    project_dir: Optional[Path] = None,
    media_map_path: Optional[Path] = None,
) -> Tuple[Dict[str, Any], List[Path]]:
    """Read-only load of media sources from Roughcut project.json and/or --media-map JSON."""
    by_source_id: Dict[str, Dict[str, Any]] = {}
    by_display_name: Dict[str, List[Dict[str, Any]]] = {}
    by_basename: Dict[str, List[Dict[str, Any]]] = {}
    media_dirs: List[Path] = []
    seen_dirs: set[str] = set()

    def _register_dir(p: Path) -> None:
        try:
            parent_res = p.expanduser().resolve().parent
        except OSError:
            return
        k = os.path.normcase(str(parent_res))
        if k not in seen_dirs:
            seen_dirs.add(k)
            media_dirs.append(parent_res)

    def _record(rec: Dict[str, Any], *, source_id: Optional[str] = None, display_name: Optional[str] = None) -> None:
        if source_id:
            by_source_id[source_id] = rec
        if display_name:
            by_display_name.setdefault(display_name, []).append(rec)
        bname = rec["media_path"].name
        if bname:
            by_basename.setdefault(bname, []).append(rec)
        _register_dir(rec["media_path"])

    if project_dir is not None:
        proj_root = project_dir.expanduser().resolve()
        pj_path = proj_root / "project.json"
        if not pj_path.is_file():
            raise ValueError(f"Roughcut project.json not found in --project directory: {proj_root}")
        pj = json.loads(pj_path.read_text(encoding="utf-8"))
        if not isinstance(pj, dict) or not isinstance(pj.get("sources"), list):
            raise ValueError(f"Invalid project.json schema in {pj_path}")
        for src in pj["sources"]:
            if not isinstance(src, dict):
                continue
            loc = src.get("locator")
            if not isinstance(loc, dict):
                continue
            mode = src.get("import_mode")
            sid = str(src.get("source_id") or "").strip() or None
            dname = str(src.get("display_name") or "").strip() or None
            if mode == "linked":
                raw_abs = loc.get("absolute_path")
                if not isinstance(raw_abs, str) or not raw_abs.strip():
                    continue
                mpath = Path(raw_abs).expanduser().resolve()
                _record(
                    {"media_path": mpath, "is_copied": False, "project_root": None},
                    source_id=sid,
                    display_name=dname,
                )
            elif mode == "copied":
                raw_rel = loc.get("project_relative_path") or loc.get("relative_path")
                if not isinstance(raw_rel, str) or not raw_rel.strip():
                    continue
                cand = (proj_root / raw_rel).resolve()
                try:
                    cand.relative_to(proj_root)
                except ValueError:
                    continue
                _record(
                    {"media_path": cand, "is_copied": True, "project_root": proj_root},
                    source_id=sid,
                    display_name=dname,
                )

    if media_map_path is not None:
        mp_file = media_map_path.expanduser().resolve()
        if not mp_file.is_file():
            raise ValueError(f"Media map JSON not found: {mp_file}")
        raw_map = json.loads(mp_file.read_text(encoding="utf-8"))
        if not isinstance(raw_map, dict):
            raise ValueError(f"Media map must be a JSON object mapping key -> media path: {mp_file}")
        for key, val in raw_map.items():
            if not isinstance(key, str) or not key.strip() or not isinstance(val, str) or not val.strip():
                continue
            k = key.strip()
            mpath = Path(val).expanduser().resolve()
            rec = {"media_path": mpath, "is_copied": False, "project_root": None}
            # Explicit media-map overrides both source_id and unique display_name
            by_source_id[k] = rec
            by_display_name[k] = [rec]
            if mpath.name:
                by_basename.setdefault(mpath.name, []).append(rec)
            _register_dir(mpath)

    return (
        {
            "by_source_id": by_source_id,
            "by_display_name": by_display_name,
            "by_basename": by_basename,
        },
        media_dirs,
    )


def _build_audio_allowlist(data: Dict[str, Any], source_catalog: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    by_sid = source_catalog.get("by_source_id") or {}
    by_dname = source_catalog.get("by_display_name") or {}
    by_bname = source_catalog.get("by_basename") or {}
    allowlist: Dict[str, Dict[str, Any]] = {}
    for entry in data.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        eid = str(entry.get("id") or "").strip()
        if not eid:
            continue
        if entry.get("type") not in ("同期声", "解说"):
            continue
        if entry.get("nonContiguousAudio") is True:
            continue
        bounds = _entry_core_seconds(entry)
        if bounds is None:
            continue
        core_start, core_end = bounds

        matched: Optional[Dict[str, Any]] = None
        sid = str(entry.get("source_id") or "").strip()
        if sid and sid in by_sid:
            matched = by_sid[sid]
        if matched is None:
            src_name = str(entry.get("source") or "").strip()
            if src_name:
                cands = by_dname.get(src_name) or []
                if len(cands) == 1:
                    matched = cands[0]
        if matched is None:
            orig_file = str(entry.get("original_file") or "").strip()
            if orig_file:
                bname = Path(orig_file.replace("\\", "/")).name
                cands = by_bname.get(bname) or []
                if len(cands) == 1:
                    matched = cands[0]
        if matched is None:
            continue

        clip_start = max(0.0, core_start - AUDIO_PAD_SECONDS)
        raw_end = core_end + AUDIO_PAD_SECONDS
        clip_end = min(raw_end, clip_start + AUDIO_MAX_CLIP_SECONDS)
        allowlist[eid] = {
            "media_path": matched["media_path"],
            "is_copied": bool(matched.get("is_copied")),
            "project_root": matched.get("project_root"),
            "clip_start": round(clip_start, 3),
            "clip_end": round(clip_end, 3),
            "core_start": round(core_start, 3),
            "core_end": round(core_end, 3),
            "truncated": round(clip_end, 3) < round(core_end, 3),
        }
    return allowlist


def _parse_single_byte_range(range_header: Optional[str], total_size: int) -> Tuple[str, Optional[Tuple[int, int]]]:
    """Parse RFC 9110 §14.1.2 single byte range. Returns (status, (first, last)|None).

    Status is one of: 'none' (serve full 200), 'ok' (serve 206), 'unsatisfiable' (serve 416).
    """
    if not range_header:
        return "none", None
    raw = range_header.strip()
    if not raw:
        return "none", None
    if "," in raw:
        # Multi-range falls back to full 200 per RFC 9110 / spec.
        return "none", None
    m = SINGLE_BYTE_RANGE_RE.fullmatch(raw)
    if not m or total_size <= 0:
        return "unsatisfiable", None
    start_s, end_s = m.group(1), m.group(2)

    try:
        if start_s == "" and end_s != "":
            # bytes=-suffix
            suffix = int(end_s)
            if suffix <= 0:
                return "unsatisfiable", None
            first = max(0, total_size - suffix)
            return "ok", (first, total_size - 1)

        if start_s != "" and end_s == "":
            # bytes=start-
            first = int(start_s)
            if first >= total_size:
                return "unsatisfiable", None
            return "ok", (first, total_size - 1)

        if start_s != "" and end_s != "":
            # bytes=start-end (clamp end to total_size - 1 when start < total_size)
            first = int(start_s)
            last = int(end_s)
            if last < first or first >= total_size:
                return "unsatisfiable", None
            return "ok", (first, min(last, total_size - 1))
    except ValueError:
        return "unsatisfiable", None

    return "unsatisfiable", None


class AudioClipManager:
    """Read-only FFmpeg audio clip transcoder with Semaphore(2), per-key lock, LRU cache & clean shutdown."""

    def __init__(
        self,
        *,
        allowlist: Dict[str, Dict[str, Any]],
        ffmpeg_path: Optional[str],
        cache_dir: Path,
        session_cache_dir: Path,
        snapshot_sha12: str,
        package_id: str,
        transcript_audio_index: Optional[Dict[str, Dict[str, Any]]] = None,
        transcripts_sha12: str = "",
    ) -> None:
        self.allowlist = allowlist
        self.transcript_audio_index = transcript_audio_index or {}
        self.transcripts_sha12 = transcripts_sha12
        self.ffmpeg_path = ffmpeg_path
        self.cache_dir = cache_dir
        self.session_cache_dir = session_cache_dir
        self.snapshot_sha12 = snapshot_sha12
        self.package_id = package_id
        self._sem = threading.Semaphore(2)
        self._key_locks_guard = threading.Lock()
        self._key_locks: Dict[str, threading.Lock] = {}
        self._procs_guard = threading.Lock()
        self._active_procs: set[subprocess.Popen[Any]] = set()
        self._shutting_down = False

    @property
    def audio_enabled(self) -> bool:
        return bool(self.allowlist and self.ffmpeg_path)

    @property
    def transcript_audio_enabled(self) -> bool:
        return bool(self.transcript_audio_index and self.ffmpeg_path)

    def _get_key_lock(self, cache_key: str) -> threading.Lock:
        with self._key_locks_guard:
            lk = self._key_locks.get(cache_key)
            if lk is None:
                lk = threading.Lock()
                self._key_locks[cache_key] = lk
            return lk

    def _terminate_proc(self, proc: subprocess.Popen[Any]) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                proc.terminate()
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            try:
                if os.name == "nt":
                    proc.kill()
                else:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _run_ffmpeg_cmd(self, cmd: List[str]) -> bool:
        with self._procs_guard:
            if self._shutting_down:
                return False
            popen_kwargs: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.PIPE,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            self._active_procs.add(proc)
        try:
            proc.communicate(timeout=AUDIO_FFMPEG_TIMEOUT_SECONDS)
            return proc.returncode == 0
        except subprocess.TimeoutExpired:
            self._terminate_proc(proc)
            return False
        except Exception:
            self._terminate_proc(proc)
            return False
        finally:
            with self._procs_guard:
                self._active_procs.discard(proc)

    def _evict_lru_cache(self, keep_path: Path) -> None:
        if self.session_cache_dir.is_symlink() or not self.session_cache_dir.is_dir():
            return
        files: List[Tuple[float, int, Path]] = []
        total = 0
        for dirpath, dirnames, filenames in os.walk(self.session_cache_dir, followlinks=False):
            cur_dir = Path(dirpath)
            # Never descend into symlinked subdirectories.
            dirnames[:] = [d for d in dirnames if not (cur_dir / d).is_symlink()]
            for fname in filenames:
                if not AUDIO_CACHE_CLIP_RE.fullmatch(fname):
                    continue
                p = cur_dir / fname
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    st = p.lstat()
                    files.append((st.st_mtime, st.st_size, p))
                    total += st.st_size
                except OSError:
                    continue
        if total <= AUDIO_SESSION_CACHE_LIMIT_BYTES:
            return
        files.sort(key=lambda item: item[0])
        keep_resolved = keep_path.resolve()
        for _mtime, sz, p in files:
            if total <= AUDIO_SESSION_CACHE_LIMIT_BYTES:
                break
            try:
                if p.is_symlink() or not AUDIO_CACHE_CLIP_RE.fullmatch(p.name):
                    continue
                if p.resolve() == keep_resolved:
                    continue
                p.unlink(missing_ok=True)
                total -= sz
            except OSError:
                pass

    def get_clip(
        self, entry_id: str
    ) -> Tuple[Optional[Path], str, Dict[str, Any], Optional[Tuple[int, str]]]:
        info = self.allowlist.get(entry_id)
        if info is None:
            return None, "", {}, (int(HTTPStatus.NOT_FOUND), "Audio entry not in allowlist")
        padded_info = dict(info)
        padded_info["audio_mode"] = "padded"
        return self._get_clip_for_info(
            cache_id=entry_id,
            sha_namespace=self.snapshot_sha12,
            info=padded_info,
        )

    def get_exact_clip(
        self, entry_id: str
    ) -> Tuple[Optional[Path], str, Dict[str, Any], Optional[Tuple[int, str]]]:
        """Slice strictly [core_start, core_end] with zero leading/trailing buffer so post-cut words can never bleed."""
        info = self.allowlist.get(entry_id)
        if info is None:
            return None, "", {}, (int(HTTPStatus.NOT_FOUND), "Audio entry not in allowlist")
        core_start = float(info.get("core_start", info["clip_start"]))
        core_end = float(info.get("core_end", info["clip_end"]))
        exact_end = min(core_end, core_start + AUDIO_MAX_CLIP_SECONDS)
        exact_info = dict(info)
        exact_info["clip_start"] = round(core_start, 3)
        exact_info["clip_end"] = round(exact_end, 3)
        exact_info["core_start"] = round(core_start, 3)
        exact_info["core_end"] = round(core_end, 3)
        exact_info["truncated"] = round(exact_end, 3) < round(core_end, 3)
        exact_info["audio_mode"] = "exact"
        return self._get_clip_for_info(
            cache_id=f"{entry_id}__exact",
            sha_namespace=f"exact:{self.snapshot_sha12}",
            info=exact_info,
        )

    def get_transcript_clip(
        self, source_id: str, seg_from: str, seg_to: str
    ) -> Tuple[Optional[Path], str, Dict[str, Any], Optional[Tuple[int, str]]]:
        src_rec = self.transcript_audio_index.get(source_id)
        if src_rec is None:
            return None, "", {}, (int(HTTPStatus.NOT_FOUND), "Transcript source not in audio allowlist")
        seg_by_id = src_rec["seg_by_id"]
        s_from = seg_by_id.get(seg_from)
        s_to = seg_by_id.get(seg_to)
        if s_from is None or s_to is None:
            return None, "", {}, (int(HTTPStatus.NOT_FOUND), "Transcript segment not in allowlist")
        if int(s_from["idx"]) > int(s_to["idx"]):
            return None, "", {}, (int(HTTPStatus.BAD_REQUEST), "seg_from must not come after seg_to")
        core_start = float(s_from["start_sec"])
        core_end = float(s_to["end_sec"])
        if core_end <= core_start:
            return None, "", {}, (int(HTTPStatus.BAD_REQUEST), "Transcript segment range has non-positive duration")
        clip_start = max(0.0, core_start - AUDIO_PAD_SECONDS)
        raw_end = core_end + AUDIO_PAD_SECONDS
        clip_end = min(raw_end, clip_start + AUDIO_MAX_CLIP_SECONDS)
        info: Dict[str, Any] = {
            "media_path": src_rec["media_path"],
            "is_copied": bool(src_rec.get("is_copied")),
            "project_root": src_rec.get("project_root"),
            "clip_start": round(clip_start, 3),
            "clip_end": round(clip_end, 3),
            "core_start": round(core_start, 3),
            "core_end": round(core_end, 3),
            # Only flag truncation when actual spoken content (core_end) is cut off, not trailing pad!
            "truncated": round(clip_end, 3) < round(core_end, 3),
        }
        return self._get_clip_for_info(
            cache_id=f"tr_{source_id}_{seg_from}_{seg_to}",
            sha_namespace=f"tr:{self.transcripts_sha12}",
            info=info,
        )

    def _get_clip_for_info(
        self,
        *,
        cache_id: str,
        sha_namespace: str,
        info: Dict[str, Any],
    ) -> Tuple[Optional[Path], str, Dict[str, Any], Optional[Tuple[int, str]]]:
        if not self.ffmpeg_path:
            return None, "", {}, (int(HTTPStatus.SERVICE_UNAVAILABLE), "FFmpeg is not available")
        if (
            self.session_cache_dir.parent.is_symlink()
            or self.session_cache_dir.is_symlink()
            or self.cache_dir.is_symlink()
        ):
            return None, "", {}, (int(HTTPStatus.INTERNAL_SERVER_ERROR), "Refusing symlinked audio cache directory")

        media_path: Path = info["media_path"]
        try:
            resolved_media = media_path.resolve()
            if not resolved_media.exists() or not resolved_media.is_file():
                return None, "", {}, (int(HTTPStatus.NOT_FOUND), "Source media file not found")
            if info.get("is_copied") and info.get("project_root") is not None:
                resolved_media.relative_to(Path(info["project_root"]).resolve())
            st = resolved_media.stat()
        except Exception:
            return None, "", {}, (int(HTTPStatus.NOT_FOUND), "Source media file inaccessible")

        clip_start = float(info["clip_start"])
        clip_end = float(info["clip_end"])
        dur = round(clip_end - clip_start, 3)
        if dur <= 0:
            return None, "", {}, (int(HTTPStatus.BAD_REQUEST), "Audio clip has non-positive duration")

        key_material = (
            f"{sha_namespace}|{cache_id}|{resolved_media}|{st.st_size}|{st.st_mtime_ns}|"
            f"{clip_start:.3f}|{clip_end:.3f}"
        )
        key_hash = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12]
        entry_slug = _stable_id_slug(cache_id, fallback="entry", max_prefix=20)
        m4a_path = self.cache_dir / f"rcclip_{entry_slug}_{key_hash}.m4a"
        wav_path = self.cache_dir / f"rcclip_{entry_slug}_{key_hash}.wav"
        if m4a_path.is_symlink() or wav_path.is_symlink():
            return None, "", {}, (int(HTTPStatus.INTERNAL_SERVER_ERROR), "Refusing symlinked audio cache clip")

        # Ultra-short clips (<100ms) use sample-exact WAV directly to avoid AAC's 1024-sample (~42.7ms) frame floor
        prefer_wav_exact = dur < 0.1
        cache_candidates = (
            ((wav_path, "audio/wav"),)
            if prefer_wav_exact
            else ((m4a_path, "audio/mp4"), (wav_path, "audio/wav"))
        )

        key_lock = self._get_key_lock(key_hash)
        with key_lock:
            for existing, ctype in cache_candidates:
                if existing.is_file() and existing.stat().st_size > 0:
                    try:
                        os.utime(existing, None)
                    except OSError:
                        pass
                    return existing, ctype, info, None

            with self._sem:
                # Re-check after acquiring semaphore
                for existing, ctype in cache_candidates:
                    if existing.is_file() and existing.stat().st_size > 0:
                        return existing, ctype, info, None

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                nonce = secrets.token_hex(4)
                ok = False
                chosen_tmp: Optional[Path] = None
                chosen_dst: Optional[Path] = None
                chosen_ctype = "audio/mp4"
                if not prefer_wav_exact:
                    tmp_m4a = self.cache_dir / f".rcclip_{entry_slug}_{key_hash}_{nonce}.tmp"
                    cmd_aac = [
                        self.ffmpeg_path,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-protocol_whitelist",
                        "file",
                        "-ss",
                        f"{clip_start:.3f}",
                        "-i",
                        str(resolved_media),
                        "-t",
                        f"{dur:.3f}",
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "24000",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "64k",
                        "-movflags",
                        "+faststart",
                        "-f",
                        "mp4",
                        str(tmp_m4a),
                    ]
                    chosen_tmp = tmp_m4a
                    chosen_dst = m4a_path
                    chosen_ctype = "audio/mp4"
                    ok = self._run_ffmpeg_cmd(cmd_aac)
                    if not ok or not tmp_m4a.is_file() or tmp_m4a.stat().st_size == 0:
                        ok = False
                        try:
                            tmp_m4a.unlink(missing_ok=True)
                        except OSError:
                            pass
                if not ok:
                    tmp_wav = self.cache_dir / f".rcclip_{entry_slug}_{key_hash}_{nonce}_wav.tmp"
                    cmd_wav = [
                        self.ffmpeg_path,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-protocol_whitelist",
                        "file",
                        "-ss",
                        f"{clip_start:.3f}",
                        "-i",
                        str(resolved_media),
                        "-t",
                        f"{dur:.3f}",
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "24000",
                        "-c:a",
                        "pcm_s16le",
                        "-f",
                        "wav",
                        str(tmp_wav),
                    ]
                    chosen_tmp = tmp_wav
                    chosen_dst = wav_path
                    chosen_ctype = "audio/wav"
                    ok = self._run_ffmpeg_cmd(cmd_wav)
                    if not ok or not tmp_wav.is_file() or tmp_wav.stat().st_size == 0:
                        try:
                            tmp_wav.unlink(missing_ok=True)
                        except OSError:
                            pass
                        return None, "", {}, (int(HTTPStatus.INTERNAL_SERVER_ERROR), "Failed to extract audio clip")
                assert chosen_tmp is not None and chosen_dst is not None

                if chosen_tmp.stat().st_size > AUDIO_MAX_FILE_BYTES:
                    try:
                        chosen_tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return None, "", {}, (int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE), "Audio clip exceeds 16 MiB cap")

                if os.name != "nt":
                    try:
                        os.chmod(chosen_tmp, 0o600)
                    except OSError:
                        pass
                os.replace(str(chosen_tmp), str(chosen_dst))
                self._evict_lru_cache(chosen_dst)
                return chosen_dst, chosen_ctype, info, None

    def shutdown(self) -> None:
        with self._procs_guard:
            self._shutting_down = True
            procs = list(self._active_procs)
        for proc in procs:
            self._terminate_proc(proc)
        if not self.cache_dir.is_symlink() and self.cache_dir.is_dir():
            for tmp in self.cache_dir.iterdir():
                if tmp.is_symlink() or not tmp.is_file():
                    continue
                if not AUDIO_CACHE_TMP_RE.fullmatch(tmp.name):
                    continue
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


def _is_usable_lan_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str.strip())
    except ValueError:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
        return False
    if addr in ipaddress.IPv4Network("198.18.0.0/15"):
        return False
    if addr in ipaddress.IPv4Network("100.64.0.0/10"):
        return False
    return addr.is_private


def detect_lan_ipv4() -> Optional[str]:
    if sys.platform == "darwin" and shutil.which("ipconfig"):
        for iface in ("en0", "en1", "en2", "en3", "en4", "en5"):
            res = subprocess.run(
                ["ipconfig", "getifaddr", iface],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                cand = res.stdout.strip()
                if _is_usable_lan_ipv4(cand):
                    return cand

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        cand = sock.getsockname()[0]
        if _is_usable_lan_ipv4(cand):
            return cand
    except OSError:
        pass
    finally:
        sock.close()

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            cand = str(info[4][0])
            if _is_usable_lan_ipv4(cand):
                return cand
    except OSError:
        pass
    return None


def _compute_mdns_hostname() -> Optional[str]:
    hostname = socket.gethostname().strip()
    if not hostname:
        return None
    return hostname if hostname.endswith(".local") else f"{hostname}.local"


def _is_allowed_lan_hostname(host_only: str) -> bool:
    h = host_only.strip().lower().strip("[]")
    if not h:
        return False
    if h == "localhost" or h.endswith(".local"):
        return True
    try:
        ip_obj = ipaddress.ip_address(h)
        return bool(ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_link_local)
    except ValueError:
        return False


def _extract_host_and_port(host_header: str) -> Tuple[str, Optional[int]]:
    h = host_header.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        if end < 0:
            return "", None
        host_part = h[1:end]
        rest = h[end + 1 :]
        if rest.startswith(":"):
            try:
                return host_part, int(rest[1:])
            except ValueError:
                return host_part, None
        return host_part, None
    if ":" in h:
        host_part, port_str = h.rsplit(":", 1)
        try:
            return host_part, int(port_str)
        except ValueError:
            return h, None
    return h, None


def _is_same_origin(
    origin_header: Optional[str],
    referer_header: Optional[str],
    host_header: Optional[str],
    expected_port: int,
    local_only: bool,
) -> bool:
    if not host_header:
        return False
    req_host = host_header.strip().lower()
    host_only, req_port = _extract_host_and_port(req_host)
    if req_port != expected_port:
        return False
    if local_only:
        if host_only not in {"127.0.0.1", "localhost", "::1"}:
            return False
    else:
        if not _is_allowed_lan_hostname(host_only):
            return False

    source_url = origin_header or referer_header
    if not source_url:
        return False
    parsed = urlparse(source_url)
    if parsed.scheme not in ("http", "https"):
        return False
    return (parsed.netloc or "").lower() == req_host


class ReviewStateStore:
    """Monotonic server-revision live state store (clock-independent multi-device merge)."""

    def __init__(self, state_path: Path, backup_dir: Path, meta: Dict[str, Any]) -> None:
        self.state_path = state_path
        self.backup_dir = backup_dir
        self.meta = meta
        self._lock = threading.Lock()

    def _default_state(self) -> Dict[str, Any]:
        return {
            "format": "roughcut-annotated-review-live-state-v2",
            "state_revision": 0,
            "mode": self.meta["mode"],
            "package_id": self.meta["package_id"],
            "draft_id": self.meta.get("draft_id"),
            "draft_schema_version": self.meta.get("draft_schema_version"),
            "draft_content_hash": self.meta.get("draft_content_hash"),
            "title": self.meta["title"],
            "version": self.meta["version"],
            "updated_at": None,
            "comments": [],
            "drafts": {},
            "deletedIds": [],
            "draftClearedRev": {},
        }

    @staticmethod
    def _normalize_comment_range_fields(
        op: Dict[str, Any],
        fallback_entry_id: str = "",
    ) -> Tuple[str, str, List[str], str]:
        entry_id = str(op.get("entryId") or fallback_entry_id or "").strip()
        end_entry_id = str(op.get("endEntryId") or "").strip() or entry_id
        raw_eids = op.get("entryIds")
        entry_ids: List[str] = []
        if isinstance(raw_eids, list):
            seen: set[str] = set()
            for item in raw_eids:
                s = str(item or "").strip()
                if s and s not in seen:
                    seen.add(s)
                    entry_ids.append(s)
        if not entry_ids and entry_id:
            entry_ids = [entry_id]
            if end_entry_id and end_entry_id != entry_id:
                entry_ids.append(end_entry_id)
        range_label = str(op.get("rangeLabel") or "")
        return entry_id, end_entry_id, entry_ids, range_label

    @staticmethod
    def _normalize_quote_range(raw: Any) -> Optional[Dict[str, int]]:
        if not isinstance(raw, dict):
            return None
        s = raw.get("start")
        e = raw.get("end")
        if (
            isinstance(s, bool)
            or not isinstance(s, int)
            or isinstance(e, bool)
            or not isinstance(e, int)
            or s < 0
            or e <= s
        ):
            return None
        out: Dict[str, int] = {"start": s, "end": e}
        occ = raw.get("occurrence")
        if not isinstance(occ, bool) and isinstance(occ, int) and occ >= 0:
            out["occurrence"] = occ
        return out

    def _normalize_loaded_state(self, data: Dict[str, Any]) -> Dict[str, Any]:
        file_pkg = data.get("package_id")
        if file_pkg is not None and str(file_pkg) != self.meta["package_id"]:
            raise StatePackageMismatchError(
                f"Existing state file package_id ({file_pkg!r}) does not match "
                f"served HTML package_id ({self.meta['package_id']!r})."
            )
        state = self._default_state()
        state.update(data)
        state["format"] = "roughcut-annotated-review-live-state-v2"
        state["package_id"] = self.meta["package_id"]

        rev = state.get("state_revision")
        if not isinstance(rev, int) or isinstance(rev, bool) or rev < 0:
            has_content = bool(state.get("comments") or state.get("drafts") or state.get("deletedIds"))
            rev = 1 if has_content else 0
        state["state_revision"] = rev

        comments = state.get("comments")
        if not isinstance(comments, list):
            comments = []
        norm_comments: List[Dict[str, Any]] = []
        for c in comments:
            if isinstance(c, dict) and c.get("id"):
                cc = dict(c)
                entry_id, end_entry_id, entry_ids, range_label = self._normalize_comment_range_fields(cc)
                cc["entryId"] = entry_id
                cc["endEntryId"] = end_entry_id
                cc["entryIds"] = entry_ids
                cc["rangeLabel"] = range_label
                cc["status"] = str(cc.get("status") or "")
                qr = self._normalize_quote_range(cc.get("quoteRange")) if str(cc.get("quote") or "") else None
                if qr is not None:
                    cc["quoteRange"] = qr
                else:
                    cc.pop("quoteRange", None)
                if not isinstance(cc.get("rev"), int) or isinstance(cc.get("rev"), bool):
                    cc["rev"] = max(1, rev) if rev > 0 else 1
                norm_comments.append(cc)
        state["comments"] = norm_comments

        raw_drafts = state.get("drafts")
        if not isinstance(raw_drafts, dict):
            raw_drafts = {}
        norm_drafts: Dict[str, Dict[str, Any]] = {}
        for k, v in raw_drafts.items():
            if isinstance(k, str) and isinstance(v, dict) and str(v.get("text", "")).strip():
                dv = {
                    "text": str(v.get("text", "")),
                    "status": str(v.get("status", "")),
                    "quote": str(v.get("quote", "")),
                    "rev": v["rev"] if isinstance(v.get("rev"), int) and not isinstance(v.get("rev"), bool) else max(1, rev),
                }
                norm_drafts[k] = dv
        state["drafts"] = norm_drafts

        raw_del = state.get("deletedIds")
        state["deletedIds"] = sorted({str(x) for x in raw_del}) if isinstance(raw_del, list) else []

        raw_cleared = state.get("draftClearedRev")
        norm_cleared: Dict[str, int] = {}
        if isinstance(raw_cleared, dict):
            for k, v in raw_cleared.items():
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    norm_cleared[k] = v
        state["draftClearedRev"] = norm_cleared
        return state

    def read(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._read_unlocked())

    def _read_unlocked(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return self._default_state()
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return self._default_state()
        if not isinstance(data, dict):
            return self._default_state()
        return self._normalize_loaded_state(data)

    def _maybe_backup(self, prev_state: Dict[str, Any], new_state: Dict[str, Any]) -> None:
        changed = (
            (prev_state.get("comments") or []) != (new_state.get("comments") or [])
            or (prev_state.get("drafts") or {}) != (new_state.get("drafts") or {})
            or (prev_state.get("deletedIds") or []) != (new_state.get("deletedIds") or [])
            or (prev_state.get("draftClearedRev") or {}) != (new_state.get("draftClearedRev") or {})
        )
        if not changed or not self.state_path.exists():
            return
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        shutil.copy2(self.state_path, self.backup_dir / f"state_before_{ts}.json")
        backups = sorted(self.backup_dir.glob("state_before_*.json"))
        for old in backups[:-MAX_BACKUPS]:
            try:
                old.unlink()
            except OSError:
                pass

    def _persist_unlocked(self, prev: Dict[str, Any], merged: Dict[str, Any]) -> None:
        self._maybe_backup(prev, merged)
        _atomic_write_json(self.state_path, merged)

    def apply_client_ops(self, incoming: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Apply clock-independent server-revision merge for v2 client_ops (or v1 fallback)."""
        with self._lock:
            prev = self._read_unlocked()
            prev_rev = int(prev["state_revision"])
            next_rev = prev_rev + 1

            deleted_set = set(prev["deletedIds"])
            comments_by_id: Dict[str, Dict[str, Any]] = {
                str(c["id"]): copy.deepcopy(c) for c in prev["comments"] if isinstance(c, dict) and c.get("id")
            }
            drafts_map: Dict[str, Dict[str, Any]] = copy.deepcopy(prev["drafts"])
            cleared_map: Dict[str, int] = dict(prev["draftClearedRev"])

            conflicts: List[Dict[str, Any]] = []
            changed = False

            client_ops = incoming.get("client_ops")
            if not isinstance(client_ops, dict):
                # Backward-compatible v1 full snapshot import: convert safely without clock ordering.
                client_ops = self._convert_v1_payload_to_ops(incoming, prev_rev, prev)

            # 1. Deletions (tombstones always win)
            del_ids = client_ops.get("deleteCommentIds") or []
            if not isinstance(del_ids, list):
                raise ValueError("client_ops.deleteCommentIds must be a list")
            for raw_id in del_ids:
                cid = str(raw_id or "").strip()
                if not cid:
                    continue
                if cid not in deleted_set:
                    deleted_set.add(cid)
                    changed = True
                if cid in comments_by_id:
                    del comments_by_id[cid]
                    changed = True

            # 2. Upsert comments
            upserts = client_ops.get("upsertComments") or []
            if not isinstance(upserts, list):
                raise ValueError("client_ops.upsertComments must be a list")
            for op in upserts:
                if not isinstance(op, dict):
                    continue
                cid = str(op.get("id") or "").strip()
                if not cid or cid in deleted_set:
                    continue
                base_rev = int(op.get("baseRev", 0))
                if cid not in comments_by_id:
                    entry_id, end_entry_id, entry_ids, range_label = self._normalize_comment_range_fields(op)
                    new_comment = {
                        "id": cid,
                        "entryId": entry_id,
                        "endEntryId": end_entry_id,
                        "entryIds": entry_ids,
                        "rangeLabel": range_label,
                        "quote": str(op.get("quote") or ""),
                        "status": str(op.get("status") or ""),
                        "text": str(op.get("text") or ""),
                        "created": str(op.get("created") or ""),
                        "createdTs": op.get("createdTs"),
                        "updated": op.get("updated"),
                        "updatedTs": op.get("updatedTs"),
                        "rev": next_rev,
                    }
                    new_qr = self._normalize_quote_range(op.get("quoteRange")) if new_comment["quote"] else None
                    if new_qr is not None:
                        new_comment["quoteRange"] = new_qr
                    comments_by_id[cid] = new_comment
                    changed = True
                else:
                    existing = comments_by_id[cid]
                    ex_rev = int(existing.get("rev", 0))
                    if base_rev < ex_rev:
                        conflicts.append(
                            {
                                "kind": "comment",
                                "commentId": cid,
                                "baseRev": base_rev,
                                "server_rev": ex_rev,
                                "server_value": copy.deepcopy(existing),
                            }
                        )
                    else:
                        updated = dict(existing)
                        updated["status"] = str(op.get("status", existing.get("status", "")))
                        updated["text"] = str(op.get("text", existing.get("text", "")))
                        updated["quote"] = str(op.get("quote", existing.get("quote", "")))
                        if not updated["quote"]:
                            updated.pop("quoteRange", None)
                        elif "quoteRange" in op:
                            norm_qr = self._normalize_quote_range(op.get("quoteRange"))
                            if norm_qr is not None:
                                updated["quoteRange"] = norm_qr
                            else:
                                updated.pop("quoteRange", None)
                        elif updated["quote"] != existing.get("quote"):
                            updated.pop("quoteRange", None)
                        if any(k in op for k in ("entryId", "endEntryId", "entryIds", "rangeLabel")):
                            merged_range_src = {
                                "entryId": op.get("entryId", existing.get("entryId", "")),
                                "endEntryId": op.get("endEntryId", existing.get("endEntryId", "")),
                                "entryIds": op.get("entryIds", existing.get("entryIds")),
                                "rangeLabel": op.get("rangeLabel", existing.get("rangeLabel", "")),
                            }
                            entry_id, end_entry_id, entry_ids, range_label = self._normalize_comment_range_fields(
                                merged_range_src, fallback_entry_id=str(existing.get("entryId") or "")
                            )
                            updated["entryId"] = entry_id
                            updated["endEntryId"] = end_entry_id
                            updated["entryIds"] = entry_ids
                            updated["rangeLabel"] = range_label
                        if op.get("updated") is not None:
                            updated["updated"] = op.get("updated")
                        if op.get("updatedTs") is not None:
                            updated["updatedTs"] = op.get("updatedTs")
                        if (
                            updated["status"] != existing.get("status")
                            or updated["text"] != existing.get("text")
                            or updated["quote"] != existing.get("quote")
                            or updated.get("quoteRange") != existing.get("quoteRange")
                            or updated.get("entryId") != existing.get("entryId")
                            or updated.get("endEntryId") != existing.get("endEntryId")
                            or updated.get("entryIds") != existing.get("entryIds")
                            or updated.get("rangeLabel") != existing.get("rangeLabel")
                        ):
                            updated["rev"] = next_rev
                            comments_by_id[cid] = updated
                            changed = True

            # Precompute server entry rev from authoritative prev state before applying this batch.
            def _prev_draft_rev(entry_id: str) -> int:
                d_rev = int(prev["drafts"][entry_id].get("rev", 0)) if entry_id in prev["drafts"] else 0
                c_rev = int(prev["draftClearedRev"].get(entry_id, 0))
                return max(d_rev, c_rev)

            # 2b. Atomic legacy draft -> comment conversion (single lock & revision, zero partial state)
            raw_converts = client_ops.get("convertDrafts") or []
            if not isinstance(raw_converts, list):
                raise ValueError("client_ops.convertDrafts must be a list")
            for op in raw_converts:
                if not isinstance(op, dict):
                    raise ValueError("client_ops.convertDrafts items must be objects")
                ek = str(op.get("entryId") or "").strip()
                if not ek:
                    raise ValueError("client_ops.convertDrafts item requires non-empty 'entryId'")
                base_rev = int(op.get("baseRev", 0))
                s_rev = _prev_draft_rev(ek)
                if base_rev < s_rev:
                    conflicts.append(
                        {
                            "kind": "draft",
                            "action": "convert",
                            "entryId": ek,
                            "baseRev": base_rev,
                            "server_rev": s_rev,
                            "server_value": copy.deepcopy(drafts_map.get(ek)),
                        }
                    )
                    continue
                if ek not in drafts_map:
                    # Idempotent no-op when draft was already cleared at or before baseRev
                    continue
                cid = str(op.get("commentId") or "").strip()
                text_val = str(op.get("text") or "")
                if not cid:
                    raise ValueError(f"client_ops.convertDrafts for {ek!r} requires non-empty 'commentId'")
                if cid in deleted_set or cid in comments_by_id:
                    raise ValueError(
                        f"client_ops.convertDrafts for {ek!r} requires a fresh unused 'commentId' (got {cid!r})"
                    )
                if not text_val.strip():
                    raise ValueError(f"client_ops.convertDrafts for {ek!r} requires non-empty 'text'")
                entry_id, end_entry_id, entry_ids, range_label = self._normalize_comment_range_fields(
                    op, fallback_entry_id=ek
                )
                comments_by_id[cid] = {
                    "id": cid,
                    "entryId": entry_id,
                    "endEntryId": end_entry_id,
                    "entryIds": entry_ids,
                    "rangeLabel": range_label,
                    "quote": str(op.get("quote") or ""),
                    "status": str(op.get("status") or ""),
                    "text": text_val,
                    "created": str(op.get("created") or ""),
                    "createdTs": op.get("createdTs"),
                    "updated": op.get("updated"),
                    "updatedTs": op.get("updatedTs"),
                    "rev": next_rev,
                }
                del drafts_map[ek]
                cleared_map[ek] = next_rev
                changed = True

            # 3. Clear drafts
            raw_clears = client_ops.get("clearDrafts") or []
            clear_ops: List[Dict[str, Any]] = []
            if isinstance(raw_clears, dict):
                for ek, val in raw_clears.items():
                    if isinstance(val, dict):
                        clear_ops.append({"entryId": ek, "baseRev": val.get("baseRev", 0)})
                    else:
                        clear_ops.append({"entryId": ek, "baseRev": int(val or 0)})
            elif isinstance(raw_clears, list):
                for item in raw_clears:
                    if isinstance(item, dict) and item.get("entryId"):
                        clear_ops.append(item)
            else:
                raise ValueError("client_ops.clearDrafts must be a list or object")

            for op in clear_ops:
                ek = str(op.get("entryId") or "").strip()
                if not ek:
                    continue
                base_rev = int(op.get("baseRev", 0))
                s_rev = _prev_draft_rev(ek)
                if base_rev < s_rev:
                    conflicts.append(
                        {
                            "kind": "draft",
                            "action": "clear",
                            "entryId": ek,
                            "baseRev": base_rev,
                            "server_rev": s_rev,
                            "server_value": copy.deepcopy(drafts_map.get(ek)),
                        }
                    )
                else:
                    if ek in drafts_map:
                        del drafts_map[ek]
                        cleared_map[ek] = next_rev
                        changed = True
                    elif s_rev == 0 and ek not in cleared_map:
                        # No-op clear on never-existed draft does not need to bump revision.
                        pass

            # 4. Upsert drafts
            raw_upsert_drafts = client_ops.get("upsertDrafts") or []
            upsert_draft_ops: List[Dict[str, Any]] = []
            if isinstance(raw_upsert_drafts, dict):
                for ek, val in raw_upsert_drafts.items():
                    if isinstance(val, dict):
                        item = dict(val)
                        item["entryId"] = ek
                        upsert_draft_ops.append(item)
            elif isinstance(raw_upsert_drafts, list):
                for item in raw_upsert_drafts:
                    if isinstance(item, dict) and item.get("entryId"):
                        upsert_draft_ops.append(item)
            else:
                raise ValueError("client_ops.upsertDrafts must be a list or object")

            for op in upsert_draft_ops:
                ek = str(op.get("entryId") or "").strip()
                if not ek:
                    continue
                base_rev = int(op.get("baseRev", 0))
                s_rev = _prev_draft_rev(ek)
                text_val = str(op.get("text", ""))
                if base_rev < s_rev:
                    conflicts.append(
                        {
                            "kind": "draft",
                            "action": "upsert",
                            "entryId": ek,
                            "baseRev": base_rev,
                            "server_rev": s_rev,
                            "server_value": copy.deepcopy(drafts_map.get(ek)),
                        }
                    )
                else:
                    if text_val.strip():
                        new_draft = {
                            "text": text_val,
                            "status": str(op.get("status") or ""),
                            "quote": str(op.get("quote") or ""),
                            "rev": next_rev,
                        }
                        existing_d = prev["drafts"].get(ek)
                        if (
                            existing_d is None
                            or existing_d.get("text") != new_draft["text"]
                            or existing_d.get("status") != new_draft["status"]
                            or existing_d.get("quote") != new_draft["quote"]
                        ):
                            drafts_map[ek] = new_draft
                            changed = True
                    else:
                        if ek in drafts_map:
                            del drafts_map[ek]
                            cleared_map[ek] = next_rev
                            changed = True

            now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            ordered_comments = sorted(
                comments_by_id.values(),
                key=lambda c: (c.get("createdTs") or 0, c.get("rev") or 0, str(c.get("id") or "")),
            )
            merged = dict(prev)
            merged["format"] = "roughcut-annotated-review-live-state-v2"
            merged["mode"] = incoming.get("mode") or prev.get("mode") or self.meta["mode"]
            merged["package_id"] = self.meta["package_id"]
            merged["draft_id"] = incoming.get("draft_id") or self.meta.get("draft_id")
            merged["draft_schema_version"] = self.meta.get("draft_schema_version")
            merged["draft_content_hash"] = self.meta.get("draft_content_hash")
            merged["title"] = incoming.get("title") or self.meta["title"]
            merged["version"] = incoming.get("version") or self.meta["version"]
            merged["comments"] = ordered_comments
            merged["drafts"] = drafts_map
            merged["deletedIds"] = sorted(deleted_set)
            merged["draftClearedRev"] = cleared_map

            if changed:
                merged["state_revision"] = next_rev
                merged["updated_at"] = now_iso
                self._persist_unlocked(prev, merged)

            return copy.deepcopy(merged), conflicts

    def _convert_v1_payload_to_ops(
        self,
        incoming: Dict[str, Any],
        prev_rev: int,
        prev: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Best-effort additive conversion for legacy v1 full-state payloads."""
        comments = incoming.get("comments", [])
        drafts = incoming.get("drafts", {})
        deleted_ids = incoming.get("deletedIds", [])
        if not isinstance(comments, list) or not isinstance(drafts, dict) or not isinstance(deleted_ids, list):
            raise ValueError("Invalid comments/drafts/deletedIds schema")
        base_rev = int(incoming.get("base_revision", prev_rev))
        upsert_comments = []
        for c in comments:
            if isinstance(c, dict) and c.get("id"):
                cc = dict(c)
                cc.setdefault("baseRev", base_rev)
                upsert_comments.append(cc)
        upsert_drafts = []
        for ek, dv in drafts.items():
            if isinstance(ek, str) and isinstance(dv, dict) and str(dv.get("text", "")).strip():
                item = dict(dv)
                item["entryId"] = ek
                item.setdefault("baseRev", base_rev)
                upsert_drafts.append(item)
        return {
            "deleteCommentIds": deleted_ids,
            "upsertComments": upsert_comments,
            "upsertDrafts": upsert_drafts,
            "clearDrafts": [],
        }


def make_handler(
    snapshot_path: Path,
    store: ReviewStateStore,
    mode_flag: str,
    bind_info: Dict[str, Any],
    *,
    server_id: str,
    cookie_name: str,
    access_token: Optional[str],
    download_name: str,
    log_stream: Any = None,
    raw_snapshot_bytes: Optional[bytes] = None,
    served_html_bytes: Optional[bytes] = None,
    snapshot_sha12: Optional[str] = None,
    audio_manager: Optional[AudioClipManager] = None,
    transcripts_snapshot_path: Optional[Path] = None,
    raw_transcripts_bytes: Optional[bytes] = None,
    served_transcripts_bytes: Optional[bytes] = None,
    transcripts_sha12: Optional[str] = None,
    transcripts_download_name: Optional[str] = None,
):
    expected_pkg = store.meta["package_id"]
    safe_ascii_dl = re.sub(r"[^A-Za-z0-9._-]+", "_", download_name).strip("._-") or "roughcut_review.html"
    utf8_dl = quote(download_name, safe="")

    frozen_raw: Optional[bytes] = raw_snapshot_bytes
    if frozen_raw is None and snapshot_path.is_file():
        frozen_raw = snapshot_path.read_bytes()
    resolved_sha12 = snapshot_sha12 or (
        hashlib.sha256(frozen_raw).hexdigest()[:12] if frozen_raw is not None else ""
    )
    frozen_served: Optional[bytes] = served_html_bytes
    if frozen_served is None and frozen_raw is not None:
        frozen_served = _inject_snapshot_meta(frozen_raw, resolved_sha12)

    frozen_transcripts_raw: Optional[bytes] = raw_transcripts_bytes
    if frozen_transcripts_raw is None and transcripts_snapshot_path is not None and transcripts_snapshot_path.is_file():
        frozen_transcripts_raw = transcripts_snapshot_path.read_bytes()
    resolved_transcripts_sha12 = transcripts_sha12 or (
        hashlib.sha256(frozen_transcripts_raw).hexdigest()[:12] if frozen_transcripts_raw is not None else ""
    )
    frozen_transcripts_served: Optional[bytes] = served_transcripts_bytes
    if frozen_transcripts_served is None and frozen_transcripts_raw is not None:
        frozen_transcripts_served = _inject_snapshot_meta(frozen_transcripts_raw, resolved_transcripts_sha12)
    eff_tr_dl_name = transcripts_download_name or f"{Path(download_name).stem}_全部同期声.html"
    safe_ascii_tr_dl = re.sub(r"[^A-Za-z0-9._-]+", "_", eff_tr_dl_name).strip("._-") or "roughcut_transcripts.html"
    utf8_tr_dl = quote(eff_tr_dl_name, safe="")

    class ReviewHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            rendered = redact_token_text(fmt % args, access_token=access_token)
            line = f"[{ts}] {self.client_address[0]} - {rendered}\n"
            target = log_stream if log_stream is not None else sys.stdout
            try:
                target.write(line)
                target.flush()
            except Exception:
                pass

        def _is_loopback_client(self) -> bool:
            addr = str(self.client_address[0] or "").strip().lower()
            return addr in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

        def _has_valid_cookie(self) -> bool:
            if not access_token:
                return True
            raw_cookie = self.headers.get("Cookie")
            if not raw_cookie:
                return False
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return False
            morsel = jar.get(cookie_name)
            if morsel is None:
                return False
            return hmac.compare_digest(str(morsel.value), access_token)

        def _has_valid_header_token(self) -> bool:
            if not access_token:
                return True
            hdr = self.headers.get("X-Review-Token")
            if not hdr:
                return False
            return hmac.compare_digest(hdr.strip(), access_token)

        def _has_valid_query_token(self, query: str) -> bool:
            if not access_token:
                return True
            if not query:
                return False
            for pair in query.split("&"):
                if not pair or "=" not in pair:
                    continue
                raw_key, raw_val = pair.split("=", 1)
                # Strict exact parameter name match: never accept percent-encoded names like %74oken.
                if raw_key != "token":
                    continue
                val = unquote(raw_val)
                if val and hmac.compare_digest(val, access_token):
                    return True
            return False

        def _is_authenticated_non_entry(self) -> bool:
            if mode_flag != "lan" or not access_token:
                return True
            return self._has_valid_cookie() or self._has_valid_header_token()

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_json(self, status: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers=extra_headers)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            req_path = unquote(parsed.path)

            if req_path in ("/", "/index.html", "/review", f"/{download_name}", f"/{snapshot_path.name}"):
                extra: Dict[str, str] = {}
                if mode_flag == "lan" and access_token:
                    if self._has_valid_query_token(parsed.query):
                        extra["Set-Cookie"] = (
                            f"{cookie_name}={access_token}; HttpOnly; SameSite=Strict; Path=/"
                        )
                    elif not (self._has_valid_cookie() or self._has_valid_header_token()):
                        self._send_json(
                            HTTPStatus.FORBIDDEN,
                            {"error": "Valid access token or session cookie is required"},
                        )
                        return
                if frozen_served is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "HTML snapshot not found"})
                    return
                if resolved_sha12:
                    extra["X-Roughcut-Snapshot-Sha"] = resolved_sha12
                self._send_bytes(
                    HTTPStatus.OK,
                    frozen_served,
                    "text/html; charset=utf-8",
                    extra_headers=extra or None,
                )
                return

            if req_path == "/transcripts":
                extra = {}
                if mode_flag == "lan" and access_token:
                    if self._has_valid_query_token(parsed.query):
                        extra["Set-Cookie"] = (
                            f"{cookie_name}={access_token}; HttpOnly; SameSite=Strict; Path=/"
                        )
                    elif not (self._has_valid_cookie() or self._has_valid_header_token()):
                        self._send_json(
                            HTTPStatus.FORBIDDEN,
                            {"error": "Valid access token or session cookie is required"},
                        )
                        return
                qs = parse_qs(parsed.query, keep_blank_values=True)
                req_pkg = (qs.get("package_id") or [""])[0]
                req_ver = (qs.get("v") or [""])[0]
                valid_vers = {v for v in (resolved_sha12, resolved_transcripts_sha12) if v}
                if (req_pkg and req_pkg != expected_pkg) or (req_ver and req_ver not in valid_vers):
                    latest_link = (
                        '<a href="/transcripts" style="display:inline-block;padding:7px 14px;background:#1f1f1f;'
                        'color:#fff;border-radius:8px;text-decoration:none;margin-right:8px">打开最新版全部同期声</a>'
                        if frozen_transcripts_served is not None
                        else ""
                    )
                    stale_html = (
                        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                        "<title>台本已更新 · Roughcut</title></head>"
                        "<body style=\"font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;"
                        "background:#f7f7f7;color:#1f1f1f;padding:48px 20px;\">"
                        "<div style=\"max-width:520px;margin:0 auto;background:#fff;border:1px solid #e6e6e6;"
                        "border-radius:12px;padding:24px 26px;\">"
                        "<h2 style=\"margin:0 0 10px;font-size:17px;\">当前台本已更新到新版本</h2>"
                        "<p style=\"margin:0 0 18px;font-size:13.5px;line-height:1.7;color:#555;\">"
                        "你刚才从旧版台本标签页打开了「全部同期声」。为避免引用到旧版时码或错位版本，"
                        "请先刷新台本页，或直接打开当前最新版。</p>"
                        f"{latest_link}"
                        "<a href=\"/\" style=\"display:inline-block;padding:7px 14px;border:1px solid #d4d4d4;"
                        "color:#1f1f1f;border-radius:8px;text-decoration:none;\">返回最新版台本</a>"
                        "</div></body></html>"
                    ).encode("utf-8")
                    self._send_bytes(
                        HTTPStatus.CONFLICT,
                        stale_html,
                        "text/html; charset=utf-8",
                        extra_headers=extra or None,
                    )
                    return
                if frozen_transcripts_served is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "Transcripts companion page is not configured for this review session"},
                    )
                    return
                if resolved_transcripts_sha12:
                    extra["X-Roughcut-Snapshot-Sha"] = resolved_transcripts_sha12
                self._send_bytes(
                    HTTPStatus.OK,
                    frozen_transcripts_served,
                    "text/html; charset=utf-8",
                    extra_headers=extra or None,
                )
                return

            if req_path == "/download/transcripts":
                if not self._is_authenticated_non_entry():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Authentication required"})
                    return
                qs = parse_qs(parsed.query, keep_blank_values=True)
                req_pkg = (qs.get("package_id") or [""])[0]
                req_ver = (qs.get("v") or [""])[0]
                valid_vers = {v for v in (resolved_sha12, resolved_transcripts_sha12) if v}
                if (req_pkg and req_pkg != expected_pkg) or (req_ver and req_ver not in valid_vers):
                    latest_tr_btn = (
                        "<a href=\"/transcripts\" style=\"display:inline-block;padding:7px 14px;background:#1f1f1f;"
                        "color:#fff;border-radius:8px;text-decoration:none;margin-right:8px;\">打开最新版全部同期声</a>"
                        if frozen_transcripts_served is not None
                        else ""
                    )
                    stale_dl_html = (
                        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                        "<title>快照已更新 · Roughcut</title></head>"
                        "<body style=\"font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;"
                        "background:#f7f7f7;color:#1f1f1f;padding:48px 20px;\">"
                        "<div style=\"max-width:520px;margin:0 auto;background:#fff;border:1px solid #e6e6e6;"
                        "border-radius:12px;padding:24px 26px;\">"
                        "<h2 style=\"margin:0 0 10px;font-size:17px;\">当前页面版本已过期，已阻止下载错版离线文件</h2>"
                        "<p style=\"margin:0 0 18px;font-size:13.5px;line-height:1.7;color:#555;\">"
                        "服务已切换到新版台本，请先刷新到最新版再下载离线「全部同期声」HTML。</p>"
                        f"{latest_tr_btn}"
                        "<a href=\"/\" style=\"display:inline-block;padding:7px 14px;border:1px solid #d4d4d4;"
                        "color:#1f1f1f;border-radius:8px;text-decoration:none;\">返回最新版台本</a>"
                        "</div></body></html>"
                    ).encode("utf-8")
                    self._send_bytes(HTTPStatus.CONFLICT, stale_dl_html, "text/html; charset=utf-8")
                    return
                if frozen_transcripts_raw is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Transcripts snapshot not found"})
                    return
                sanitized_tr = _sanitize_html_for_download(frozen_transcripts_raw, access_token=access_token)
                self._send_bytes(
                    HTTPStatus.OK,
                    sanitized_tr,
                    "text/html; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": (
                            f'attachment; filename="{safe_ascii_tr_dl}"; filename*=UTF-8\'\'{utf8_tr_dl}'
                        )
                    },
                )
                return

            if req_path == "/download/html":
                if not self._is_authenticated_non_entry():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Authentication required"})
                    return
                qs = parse_qs(parsed.query, keep_blank_values=True)
                req_pkg = (qs.get("package_id") or [""])[0]
                req_ver = (qs.get("v") or [""])[0]
                if (req_pkg and req_pkg != expected_pkg) or (req_ver and resolved_sha12 and req_ver != resolved_sha12):
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"error": "Snapshot version or package_id mismatch; please reload page before downloading"},
                    )
                    return
                if frozen_raw is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "HTML snapshot not found"})
                    return
                sanitized_bytes = _sanitize_html_for_download(frozen_raw, access_token=access_token)
                self._send_bytes(
                    HTTPStatus.OK,
                    sanitized_bytes,
                    "text/html; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": (
                            f'attachment; filename="{safe_ascii_dl}"; filename*=UTF-8\'\'{utf8_dl}'
                        )
                    },
                )
                return

            if req_path == "/api/audio":
                if not self._is_authenticated_non_entry():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Authentication required"})
                    return
                qs = parse_qs(parsed.query, keep_blank_values=True)
                req_kind = (qs.get("kind") or ["entry"])[0]
                req_pkg = (qs.get("package_id") or [""])[0]
                req_ver = (qs.get("v") or [""])[0]
                if req_kind == "transcript":
                    if req_pkg != expected_pkg or not resolved_transcripts_sha12 or req_ver != resolved_transcripts_sha12:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "Transcripts snapshot version or package_id mismatch; please reload page"},
                        )
                        return
                    req_src = (qs.get("src") or [""])[0]
                    req_seg_from = (qs.get("seg_from") or [""])[0]
                    req_seg_to = (qs.get("seg_to") or [""])[0]
                    if not req_src or not req_seg_from or not req_seg_to or audio_manager is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Transcript audio range not available"})
                        return
                    clip_path, ctype, info, err = audio_manager.get_transcript_clip(req_src, req_seg_from, req_seg_to)
                else:
                    req_entry = (qs.get("entry") or [""])[0]
                    req_mode = (qs.get("mode") or ["padded"])[0].strip().lower()
                    if req_pkg != expected_pkg or not resolved_sha12 or req_ver != resolved_sha12:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "Snapshot version or package_id mismatch; please reload page"},
                        )
                        return
                    if not req_entry or audio_manager is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Audio entry not available"})
                        return
                    if req_mode == "exact" and hasattr(audio_manager, "get_exact_clip"):
                        clip_path, ctype, info, err = audio_manager.get_exact_clip(req_entry)
                    else:
                        clip_path, ctype, info, err = audio_manager.get_clip(req_entry)
                if err is not None or clip_path is None:
                    status_code, msg = err if err is not None else (int(HTTPStatus.NOT_FOUND), "Audio clip unavailable")
                    self._send_json(status_code, {"error": msg})
                    return

                try:
                    total_size = clip_path.stat().st_size
                except OSError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Audio clip disappeared"})
                    return

                range_status, byte_range = _parse_single_byte_range(self.headers.get("Range"), total_size)
                common_headers: Dict[str, str] = {
                    "Accept-Ranges": "bytes",
                    "X-Clip-Start": f"{float(info['clip_start']):.3f}",
                    "X-Clip-End": f"{float(info['clip_end']):.3f}",
                }
                if info.get("core_start") is not None:
                    common_headers["X-Core-Start"] = f"{float(info['core_start']):.3f}"
                if info.get("core_end") is not None:
                    common_headers["X-Core-End"] = f"{float(info['core_end']):.3f}"
                if info.get("audio_mode"):
                    common_headers["X-Audio-Mode"] = str(info["audio_mode"])
                if info.get("truncated"):
                    common_headers["X-Audio-Truncated"] = "1"

                if range_status == "unsatisfiable":
                    common_headers["Content-Range"] = f"bytes */{total_size}"
                    self._send_bytes(
                        HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                        b"",
                        ctype,
                        extra_headers=common_headers,
                    )
                    return

                if range_status == "ok" and byte_range is not None:
                    first, last = byte_range
                    length = last - first + 1
                    with clip_path.open("rb") as fh:
                        fh.seek(first)
                        chunk = fh.read(length)
                    common_headers["Content-Range"] = f"bytes {first}-{last}/{total_size}"
                    self._send_bytes(
                        HTTPStatus.PARTIAL_CONTENT,
                        chunk,
                        ctype,
                        extra_headers=common_headers,
                    )
                    return

                full_bytes = clip_path.read_bytes()
                self._send_bytes(
                    HTTPStatus.OK,
                    full_bytes,
                    ctype,
                    extra_headers=common_headers,
                )
                return

            if req_path == "/api/health":
                actual_port = int(self.server.server_address[1])
                can_see_full = (
                    mode_flag != "lan"
                    or self._is_loopback_client()
                    or self._has_valid_cookie()
                    or self._has_valid_header_token()
                )
                if not can_see_full:
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "mode": mode_flag,
                            "package_id": expected_pkg,
                            "port": actual_port,
                        },
                    )
                    return
                health_payload: Dict[str, Any] = {
                    "ok": True,
                    "mode": mode_flag,
                    "server_id": server_id,
                    "pid": os.getpid(),
                    "port": actual_port,
                    "bind_address": bind_info["bind_address"],
                    "dual_stack": bind_info["dual_stack"],
                    "html_exists": frozen_served is not None,
                    "state_path": str(store.state_path),
                    "package_id": expected_pkg,
                    "snapshot_sha12": resolved_sha12,
                    "audio_enabled": bool(audio_manager and audio_manager.audio_enabled),
                    "transcripts_enabled": frozen_transcripts_served is not None,
                    "transcripts_sha12": resolved_transcripts_sha12 or None,
                    "transcripts_audio_enabled": bool(audio_manager and audio_manager.transcript_audio_enabled),
                    "draft_id": store.meta.get("draft_id"),
                    "draft_schema_version": store.meta.get("draft_schema_version"),
                    "draft_content_hash": store.meta.get("draft_content_hash"),
                    "run_id": store.meta.get("run_id"),
                    "version_label": store.meta.get("version_label"),
                    "draft_anchor_id": store.meta.get("draft_anchor_id"),
                }
                if bind_info.get("lan_url"):
                    health_payload["lan_url"] = bind_info["lan_url"]
                if bind_info.get("mdns_url"):
                    health_payload["mdns_url"] = bind_info["mdns_url"]
                self._send_json(HTTPStatus.OK, health_payload)
                return

            if req_path == "/api/state":
                if not self._is_authenticated_non_entry():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Authentication required"})
                    return
                try:
                    state = store.read()
                except StatePackageMismatchError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, state)
                return

            if req_path == "/favicon.ico":
                self._send_bytes(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            req_path = unquote(parsed.path)
            if req_path != "/api/state":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return

            if not self._is_authenticated_non_entry():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Authentication required"})
                return

            if not _is_same_origin(
                self.headers.get("Origin"),
                self.headers.get("Referer"),
                self.headers.get("Host"),
                expected_port=int(self.server.server_address[1]),
                local_only=(mode_flag == "local"),
            ):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "Same-origin Origin/Referer header matching bound Host is required"},
                )
                return

            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
                return

            if content_len <= 0 or content_len > MAX_BODY_BYTES:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Payload size out of bounds"})
                return

            raw = self.rfile.read(content_len)
            try:
                incoming = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
                return

            if not isinstance(incoming, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected JSON object"})
                return

            if incoming.get("package_id") != expected_pkg:
                self._send_json(HTTPStatus.CONFLICT, {"error": "package_id mismatch"})
                return

            try:
                merged, conflicts = store.apply_client_ops(incoming)
            except StatePackageMismatchError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "state_revision": merged["state_revision"],
                    "conflicts": conflicts,
                    "state": merged,
                    "updated_at": merged.get("updated_at"),
                    "comment_count": len(merged.get("comments") or []),
                    "draft_count": sum(
                        1
                        for v in (merged.get("drafts") or {}).values()
                        if isinstance(v, dict) and str(v.get("text", "")).strip()
                    ),
                },
            )

    return ReviewHandler


class LocalThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class DualStackThreadingHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def create_server(lan: bool, port: int, handler_cls: Any, *, fallback_to_ephemeral: bool = False):
    def _bind_once(target_port: int):
        if not lan:
            srv = LocalThreadingHTTPServer(("127.0.0.1", target_port), handler_cls)
            return srv, {"bind_address": "127.0.0.1", "dual_stack": False, "warning": None}
        try:
            srv = DualStackThreadingHTTPServer(("::", target_port), handler_cls)
            return srv, {"bind_address": "::", "dual_stack": True, "warning": None}
        except OSError as exc:
            warn = (
                f"IPv6 dual-stack bind on [::]:{target_port} failed ({exc}); "
                "falling back to IPv4-only 0.0.0.0 (mDNS .local over IPv6 may not connect)."
            )
            srv = LocalThreadingHTTPServer(("0.0.0.0", target_port), handler_cls)
            return srv, {"bind_address": "0.0.0.0", "dual_stack": False, "warning": warn}

    try:
        return _bind_once(port)
    except OSError:
        if fallback_to_ephemeral and port != 0:
            return _bind_once(0)
        raise


def _default_registry_dir() -> Path:
    return (Path.home() / ".roughcut" / "review-sessions").resolve()


def _session_file(registry_dir: Path, session_key: str) -> Path:
    return registry_dir / "sessions" / f"{_stable_id_slug(session_key, 'default')}.json"


def _session_lock_file(registry_dir: Path, session_key: str) -> Path:
    return registry_dir / "locks" / f"{_stable_id_slug(session_key, 'default')}.lock"


@contextlib.contextmanager
def _session_lock(registry_dir: Path, session_key: str, *, timeout: float = 10.0) -> Iterator[None]:
    """Cross-platform exclusive per-session lock serializing start/stop operations."""
    lock_path = _session_lock_file(registry_dir, session_key)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    locked = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        fd = handle.fileno()
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise SessionLockBusyError(
                        f"Timed out waiting for exclusive session lock ({lock_path}) for session {session_key!r}."
                    ) from exc
                time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                fd = handle.fileno()
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _probe_loopback_health(port: int, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    url = f"http://127.0.0.1:{port}/api/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == pid:
            return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate_pid(pid: int, timeout: float = 3.0) -> bool:
    if not _is_pid_alive(pid):
        return True
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return not _is_pid_alive(pid)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.05)

    if os.name != "nt":
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        end_kill = time.monotonic() + 1.0
        while time.monotonic() < end_kill:
            if not _is_pid_alive(pid):
                return True
            time.sleep(0.05)
    return not _is_pid_alive(pid)


def _wait_port_free(port: int, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return
        time.sleep(0.05)


def _open_in_default_browser(url: str) -> bool:
    try:
        if sys.platform == "darwin" and shutil.which("open"):
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        return bool(webbrowser.open(url))
    except Exception:
        return False


def _write_immutable_snapshot(
    registry_dir: Path,
    session_key: str,
    package_id: str,
    html_bytes: bytes,
) -> Path:
    snap_dir = registry_dir / "snapshots" / _stable_id_slug(session_key, "default")
    snap_dir.mkdir(parents=True, exist_ok=True)
    sha12 = hashlib.sha256(html_bytes).hexdigest()[:12]
    slug = _stable_id_slug(package_id, "review")
    candidate = snap_dir / f"{slug}_{sha12}.html"
    if candidate.exists():
        if candidate.read_bytes() == html_bytes:
            return candidate.resolve()
        candidate = snap_dir / f"{slug}_{sha12}_{secrets.token_hex(2)}.html"
    _atomic_write_bytes(candidate, html_bytes)
    return candidate.resolve()


def _default_state_and_backup(html_path: Path, package_id: str) -> Tuple[Path, Path]:
    slug = _stable_id_slug(package_id, fallback="pkg")
    state_path = (html_path.parent / ".review_states" / f"{slug}_state.json").resolve()
    backup_dir = (html_path.parent / ".review_backups" / slug).resolve()
    return state_path, backup_dir


def _build_url_fields(mode: str, port: int, access_token: Optional[str]) -> Dict[str, Any]:
    fields: Dict[str, Any] = {"local_url": f"http://127.0.0.1:{port}/"}
    if mode == "lan":
        if access_token:
            fields["authorized_local_url"] = f"http://127.0.0.1:{port}/?token={access_token}"
        lan_ip = detect_lan_ipv4()
        mdns_host = _compute_mdns_hostname()
        if lan_ip:
            fields["lan_url"] = f"http://{lan_ip}:{port}/"
            if access_token:
                fields["authorized_lan_url"] = f"http://{lan_ip}:{port}/?token={access_token}"
        if mdns_host:
            fields["mdns_url"] = f"http://{mdns_host}:{port}/"
            if access_token:
                fields["authorized_mdns_url"] = f"http://{mdns_host}:{port}/?token={access_token}"
    return fields


def _spawn_detached_daemon(
    registry_dir: Path,
    session_key: str,
    daemon_spec: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Launch detached daemon via 0o600 config file and verify --ready-json + /api/health."""
    run_tmp_dir = registry_dir / "tmp"
    run_tmp_dir.mkdir(parents=True, exist_ok=True)
    log_dir = registry_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    sess_slug = _stable_id_slug(session_key, "default")
    log_path = log_dir / f"{sess_slug}.log"

    nonce = secrets.token_hex(6)
    cfg_path = run_tmp_dir / f"cfg_{sess_slug}_{nonce}.json"
    ready_path = run_tmp_dir / f"ready_{sess_slug}_{nonce}.json"
    _atomic_write_json(cfg_path, daemon_spec, mode=0o600)

    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_daemon",
        "--config",
        str(cfg_path),
        "--ready-json",
        str(ready_path),
    ]
    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
        popen_kwargs["creationflags"] = creationflags
    else:
        popen_kwargs["start_new_session"] = True

    proc: Optional[subprocess.Popen[Any]] = None
    try:
        with log_path.open("ab") as log_handle:
            popen_kwargs["stdout"] = log_handle
            popen_kwargs["stderr"] = log_handle
            proc = subprocess.Popen(cmd, **popen_kwargs)

        deadline = time.monotonic() + 5.0
        ready_data: Optional[Dict[str, Any]] = None
        while time.monotonic() < deadline:
            if ready_path.is_file():
                try:
                    parsed = json.loads(ready_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict) and parsed.get("ok") and parsed.get("port"):
                        ready_data = parsed
                        break
                except Exception:
                    pass
            if proc.poll() is not None:
                return None, f"Detached daemon exited prematurely with code {proc.returncode}"
            time.sleep(0.05)

        if ready_data is None:
            if proc.poll() is None:
                _terminate_pid(proc.pid)
            return None, "Timed out waiting for detached daemon ready-json"

        actual_port = int(ready_data["port"])
        health = _probe_loopback_health(actual_port, timeout=2.0)
        if not health or not health.get("ok"):
            _terminate_pid(proc.pid)
            return None, "Loopback /api/health probe failed after daemon startup"
        if (
            health.get("server_id") != daemon_spec["server_id"]
            or health.get("package_id") != daemon_spec["meta"]["package_id"]
            or health.get("mode") != daemon_spec["mode"]
        ):
            _terminate_pid(proc.pid)
            return None, "Loopback /api/health identity mismatch after daemon startup"

        ready_data["pid"] = int(health.get("pid") or proc.pid)
        ready_data["log_path"] = str(log_path)
        return ready_data, None
    except Exception as exc:
        if proc is not None and proc.poll() is None:
            _terminate_pid(proc.pid)
        return None, str(exc)
    finally:
        for tmp_f in (cfg_path, ready_path):
            try:
                tmp_f.unlink(missing_ok=True)
            except OSError:
                pass


def _run_server_loop(
    snapshot_path: Path,
    state_path: Path,
    backup_dir: Path,
    meta: Dict[str, Any],
    *,
    mode_flag: str,
    port: int,
    fallback_to_ephemeral: bool,
    server_id: str,
    cookie_name: str,
    access_token: Optional[str],
    download_name: str,
    ready_json_path: Optional[Path] = None,
    session_key: str = "default",
    registry_dir: Optional[Path] = None,
    project_dir: Optional[Path] = None,
    media_map_path: Optional[Path] = None,
    ffmpeg_path: Optional[str] = None,
    transcripts_snapshot_path: Optional[Path] = None,
    transcripts_download_name: Optional[str] = None,
) -> int:
    resolved_registry = registry_dir.expanduser().resolve() if registry_dir is not None else _default_registry_dir()
    source_catalog: Dict[str, Any] = {"by_source_id": {}, "by_display_name": {}, "by_basename": {}}
    media_dirs: List[Path] = []
    if project_dir is not None or media_map_path is not None:
        source_catalog, media_dirs = _load_media_sources(project_dir, media_map_path)

    _assert_write_path_isolated(state_path, "state_path", project_dir=project_dir, media_dirs=media_dirs)
    _assert_write_path_isolated(backup_dir, "backup_dir", project_dir=project_dir, media_dirs=media_dirs)
    _assert_write_path_isolated(resolved_registry, "registry_dir", project_dir=project_dir, media_dirs=media_dirs)
    if ready_json_path is not None:
        _assert_write_path_isolated(ready_json_path, "ready_json", project_dir=project_dir, media_dirs=media_dirs)

    store = ReviewStateStore(state_path, backup_dir, meta)
    store.read()  # Fails fast on StatePackageMismatchError

    # Freeze immutable snapshot bytes ONCE at startup so disk overwrites never cause drift.
    raw_snapshot_bytes = snapshot_path.read_bytes()
    snapshot_sha12 = hashlib.sha256(raw_snapshot_bytes).hexdigest()[:12]
    served_html_bytes = _inject_snapshot_meta(raw_snapshot_bytes, snapshot_sha12)

    raw_transcripts_bytes: Optional[bytes] = None
    transcripts_sha12 = ""
    served_transcripts_bytes: Optional[bytes] = None
    transcript_audio_index: Dict[str, Dict[str, Any]] = {}
    if transcripts_snapshot_path is not None:
        if not transcripts_snapshot_path.is_file():
            raise ValueError(f"Transcripts HTML file not found: {transcripts_snapshot_path}")
        raw_transcripts_bytes = transcripts_snapshot_path.read_bytes()
        _validate_transcripts_coupling(meta, raw_transcripts_bytes, str(transcripts_snapshot_path))
        transcripts_sha12 = hashlib.sha256(raw_transcripts_bytes).hexdigest()[:12]
        served_transcripts_bytes = _inject_snapshot_meta(raw_transcripts_bytes, transcripts_sha12)
        if project_dir is not None or media_map_path is not None:
            try:
                t_embedded = _extract_embedded_data_from_bytes(raw_transcripts_bytes, str(transcripts_snapshot_path))
                transcript_audio_index = _build_transcript_audio_index(t_embedded, source_catalog)
            except Exception:
                transcript_audio_index = {}

    allowlist: Dict[str, Dict[str, Any]] = {}
    if project_dir is not None or media_map_path is not None:
        try:
            embedded_data = _extract_embedded_data_from_bytes(raw_snapshot_bytes, str(snapshot_path))
            allowlist = _build_audio_allowlist(embedded_data, source_catalog)
        except Exception:
            allowlist = {}

    resolved_ffmpeg = _discover_ffmpeg(ffmpeg_path)
    audio_cache_root = resolved_registry / "audio_cache"
    session_cache_dir = audio_cache_root / _stable_id_slug(session_key, "default")
    pkg_cache_dir = session_cache_dir / _stable_id_slug(meta["package_id"], "pkg")
    _assert_audio_cache_safe(
        audio_cache_root,
        session_cache_dir,
        pkg_cache_dir,
        project_dir=project_dir,
        media_dirs=media_dirs,
    )
    audio_manager = AudioClipManager(
        allowlist=allowlist,
        ffmpeg_path=resolved_ffmpeg,
        cache_dir=pkg_cache_dir,
        session_cache_dir=session_cache_dir,
        snapshot_sha12=snapshot_sha12,
        package_id=meta["package_id"],
        transcript_audio_index=transcript_audio_index,
        transcripts_sha12=transcripts_sha12,
    )

    bind_info: Dict[str, Any] = {"bind_address": "", "dual_stack": False, "warning": None}
    handler_cls = make_handler(
        snapshot_path,
        store,
        mode_flag,
        bind_info,
        server_id=server_id,
        cookie_name=cookie_name,
        access_token=access_token,
        download_name=download_name,
        raw_snapshot_bytes=raw_snapshot_bytes,
        served_html_bytes=served_html_bytes,
        snapshot_sha12=snapshot_sha12,
        audio_manager=audio_manager,
        transcripts_snapshot_path=transcripts_snapshot_path,
        raw_transcripts_bytes=raw_transcripts_bytes,
        served_transcripts_bytes=served_transcripts_bytes,
        transcripts_sha12=transcripts_sha12 or None,
        transcripts_download_name=transcripts_download_name,
    )
    server, actual_bind = create_server(
        mode_flag == "lan",
        port,
        handler_cls,
        fallback_to_ephemeral=fallback_to_ephemeral,
    )
    bind_info.update(actual_bind)
    actual_port = int(server.server_address[1])

    url_fields = _build_url_fields(mode_flag, actual_port, access_token=None)
    if url_fields.get("lan_url"):
        bind_info["lan_url"] = url_fields["lan_url"]
    if url_fields.get("mdns_url"):
        bind_info["mdns_url"] = url_fields["mdns_url"]

    ready_info: Dict[str, Any] = {
        "ok": True,
        "server_id": server_id,
        "pid": os.getpid(),
        "mode": mode_flag,
        "bind_address": bind_info["bind_address"],
        "dual_stack": bind_info["dual_stack"],
        "port": actual_port,
        "local_url": url_fields["local_url"],
        "snapshot_path": str(snapshot_path),
        "snapshot_sha12": snapshot_sha12,
        "audio_enabled": audio_manager.audio_enabled,
        "transcripts_enabled": served_transcripts_bytes is not None,
        "transcripts_sha12": transcripts_sha12 or None,
        "transcripts_audio_enabled": audio_manager.transcript_audio_enabled,
        "state_path": str(state_path),
        "package_id": meta["package_id"],
        "cookie_name": cookie_name,
    }
    if url_fields.get("lan_url"):
        ready_info["lan_url"] = url_fields["lan_url"]
    if url_fields.get("mdns_url"):
        ready_info["mdns_url"] = url_fields["mdns_url"]
    if bind_info.get("warning"):
        ready_info["warning"] = bind_info["warning"]

    if ready_json_path is not None:
        _atomic_write_json(ready_json_path, ready_info)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, _handle_sigterm)
        except Exception:
            pass

    if ready_json_path is None:
        out_preview = dict(ready_info)
        if mode_flag == "lan" and access_token:
            auth_urls = _build_url_fields("lan", actual_port, access_token=access_token)
            if auth_urls.get("authorized_lan_url"):
                out_preview["authorized_lan_url"] = auth_urls["authorized_lan_url"]
            if auth_urls.get("authorized_mdns_url"):
                out_preview["authorized_mdns_url"] = auth_urls["authorized_mdns_url"]
        print(json.dumps(out_preview, ensure_ascii=False, indent=2), flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        audio_manager.shutdown()
        server.server_close()
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser().resolve()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    ready_path = Path(args.ready_json).expanduser().resolve() if args.ready_json else None
    return _run_server_loop(
        snapshot_path=Path(cfg["snapshot_path"]),
        state_path=Path(cfg["state_path"]),
        backup_dir=Path(cfg["backup_dir"]),
        meta=cfg["meta"],
        mode_flag=cfg["mode"],
        port=int(cfg["port"]),
        fallback_to_ephemeral=bool(cfg.get("fallback_to_ephemeral", False)),
        server_id=str(cfg["server_id"]),
        cookie_name=str(cfg["cookie_name"]),
        access_token=cfg.get("access_token"),
        download_name=str(cfg.get("download_name") or "roughcut_review.html"),
        ready_json_path=ready_path,
        session_key=str(cfg.get("session") or "default"),
        registry_dir=Path(cfg["registry_dir"]) if cfg.get("registry_dir") else None,
        project_dir=Path(cfg["project_dir"]) if cfg.get("project_dir") else None,
        media_map_path=Path(cfg["media_map_path"]) if cfg.get("media_map_path") else None,
        ffmpeg_path=cfg.get("ffmpeg_path"),
        transcripts_snapshot_path=(
            Path(cfg["transcripts_snapshot_path"]) if cfg.get("transcripts_snapshot_path") else None
        ),
        transcripts_download_name=cfg.get("transcripts_download_name"),
    )


def _inspect_recorded_session(rec: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Classify a recorded session as 'verified_live', 'unverified_alive', or 'dead_stale'."""
    port = int(rec.get("port") or 0)
    pid = int(rec.get("pid") or 0)
    server_id = str(rec.get("server_id") or "")

    def _matches(h: Optional[Dict[str, Any]]) -> bool:
        return bool(
            h
            and h.get("ok")
            and h.get("server_id") == server_id
            and int(h.get("pid", -1)) == pid
        )

    health = _probe_loopback_health(port) if port > 0 else None
    if _matches(health):
        return "verified_live", health

    if pid > 0 and _is_pid_alive(pid):
        # Retry once briefly in case the live daemon experienced a transient stall.
        if port > 0 and health is None:
            time.sleep(0.15)
            health = _probe_loopback_health(port)
            if _matches(health):
                return "verified_live", health
        return "unverified_alive", health

    return "dead_stale", None


def cmd_start(args: argparse.Namespace) -> int:
    registry_dir = Path(args.registry_dir).expanduser().resolve() if args.registry_dir else _default_registry_dir()
    _assert_not_inside_roughcut_project(registry_dir, "registry_dir")

    session_key = _normalize_session_name(args.session)
    html_path = Path(args.html).expanduser().resolve()
    if not html_path.is_file():
        print(json.dumps({"ok": False, "error": f"HTML file not found: {html_path}"}, ensure_ascii=False), file=sys.stderr)
        return 1

    explicit_project_dir = Path(args.project).expanduser().resolve() if getattr(args, "project", None) else None
    explicit_media_map = Path(args.media_map).expanduser().resolve() if getattr(args, "media_map", None) else None
    explicit_ffmpeg = getattr(args, "ffmpeg", None)
    explicit_transcripts_html = (
        Path(args.transcripts_html).expanduser().resolve() if getattr(args, "transcripts_html", None) else None
    )
    explicit_transcripts_bytes: Optional[bytes] = None

    # 1. Pre-validate new HTML + optional transcripts HTML + state + explicit media/write isolation BEFORE touching session lock or stopping any existing daemon.
    try:
        html_bytes = html_path.read_bytes()
        meta = extract_metadata_from_bytes(html_bytes, str(html_path))
        if args.package_id:
            meta["package_id"] = args.package_id
        if explicit_transcripts_html is not None:
            if not explicit_transcripts_html.is_file():
                raise ValueError(f"Transcripts HTML file not found: {explicit_transcripts_html}")
            explicit_transcripts_bytes = explicit_transcripts_html.read_bytes()
            _validate_transcripts_coupling(meta, explicit_transcripts_bytes, str(explicit_transcripts_html))
        default_state, default_backup = _default_state_and_backup(html_path, meta["package_id"])
        state_path = Path(args.state).expanduser().resolve() if args.state else default_state
        backup_dir = Path(args.backup_dir).expanduser().resolve() if args.backup_dir else default_backup
        explicit_media_dirs: List[Path] = []
        if explicit_project_dir is not None or explicit_media_map is not None:
            _, explicit_media_dirs = _load_media_sources(explicit_project_dir, explicit_media_map)
        _assert_write_path_isolated(
            registry_dir, "registry_dir", project_dir=explicit_project_dir, media_dirs=explicit_media_dirs
        )
        _assert_write_path_isolated(
            state_path, "state_path", project_dir=explicit_project_dir, media_dirs=explicit_media_dirs
        )
        _assert_write_path_isolated(
            backup_dir, "backup_dir", project_dir=explicit_project_dir, media_dirs=explicit_media_dirs
        )
        _audio_root_pre = registry_dir / "audio_cache"
        _session_cache_pre = _audio_root_pre / _stable_id_slug(session_key, "default")
        _pkg_cache_pre = _session_cache_pre / _stable_id_slug(meta["package_id"], "pkg")
        _assert_audio_cache_safe(
            _audio_root_pre,
            _session_cache_pre,
            _pkg_cache_pre,
            project_dir=explicit_project_dir,
            media_dirs=explicit_media_dirs,
        )
        # Validate existing state compatibility without modifying disk.
        ReviewStateStore(state_path, backup_dir, meta).read()
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "error": str(exc), "previous_session_untouched": True},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1

    try:
        lock_ctx = _session_lock(registry_dir, session_key)
        with lock_ctx:
            # 2. Check for existing live session in registry and record old_spec for lossless rollback.
            sess_file = _session_file(registry_dir, session_key)
            old_spec: Optional[Dict[str, Any]] = None
            if sess_file.is_file():
                try:
                    old_rec = json.loads(sess_file.read_text(encoding="utf-8"))
                except Exception as exc:
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "error_code": "existing_session_record_unreadable",
                                "error": f"Existing session record is unreadable ({exc}); refusing to overwrite",
                                "session": session_key,
                                "previous_session_untouched": True,
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        file=sys.stderr,
                    )
                    return 1
                if isinstance(old_rec, dict) and old_rec.get("port") and old_rec.get("server_id") and old_rec.get("pid"):
                    rec_state, _rec_health = _inspect_recorded_session(old_rec)
                    if rec_state == "verified_live":
                        old_spec = old_rec
                    elif rec_state == "unverified_alive":
                        print(
                            json.dumps(
                                {
                                    "ok": False,
                                    "error_code": "existing_session_unverified_alive",
                                    "error": (
                                        f"Recorded daemon pid={old_rec.get('pid')} on port={old_rec.get('port')} is still alive "
                                        "but failed loopback /api/health verification; refusing to spawn a duplicate or overwrite session record"
                                    ),
                                    "session": session_key,
                                    "pid": old_rec.get("pid"),
                                    "port": old_rec.get("port"),
                                    "previous_session_untouched": True,
                                },
                                ensure_ascii=False,
                                indent=2,
                            ),
                            file=sys.stderr,
                        )
                        return 1

            # 3. Resolve mode, port, access_token, and audio config (hot-swap inherits omitted options).
            effective_project_dir: Optional[Path] = explicit_project_dir
            if effective_project_dir is None and old_spec is not None and old_spec.get("project_dir"):
                effective_project_dir = Path(str(old_spec["project_dir"])).expanduser().resolve()

            effective_media_map: Optional[Path] = explicit_media_map
            if effective_media_map is None and old_spec is not None and old_spec.get("media_map_path"):
                effective_media_map = Path(str(old_spec["media_map_path"])).expanduser().resolve()

            effective_ffmpeg: Optional[str] = explicit_ffmpeg
            if effective_ffmpeg is None and old_spec is not None and old_spec.get("ffmpeg_path") is not None:
                effective_ffmpeg = old_spec.get("ffmpeg_path")

            # Re-validate write-path isolation with inherited project/media-map BEFORE writing snapshot or stopping old_spec.
            try:
                inherited_media_dirs: List[Path] = []
                if effective_project_dir is not None or effective_media_map is not None:
                    _, inherited_media_dirs = _load_media_sources(effective_project_dir, effective_media_map)
                _assert_write_path_isolated(
                    registry_dir, "registry_dir", project_dir=effective_project_dir, media_dirs=inherited_media_dirs
                )
                _assert_write_path_isolated(
                    state_path, "state_path", project_dir=effective_project_dir, media_dirs=inherited_media_dirs
                )
                _assert_write_path_isolated(
                    backup_dir, "backup_dir", project_dir=effective_project_dir, media_dirs=inherited_media_dirs
                )
                _audio_root_inh = registry_dir / "audio_cache"
                _session_cache_inh = _audio_root_inh / _stable_id_slug(session_key, "default")
                _pkg_cache_inh = _session_cache_inh / _stable_id_slug(meta["package_id"], "pkg")
                _assert_audio_cache_safe(
                    _audio_root_inh,
                    _session_cache_inh,
                    _pkg_cache_inh,
                    project_dir=effective_project_dir,
                    media_dirs=inherited_media_dirs,
                )
            except Exception as exc:
                print(
                    json.dumps(
                        {"ok": False, "error": str(exc), "previous_session_untouched": True},
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 1

            snapshot_path = _write_immutable_snapshot(registry_dir, session_key, meta["package_id"], html_bytes)

            transcripts_snapshot_path: Optional[Path] = None
            transcripts_download_name: Optional[str] = None
            if explicit_transcripts_html is not None and explicit_transcripts_bytes is not None:
                transcripts_snapshot_path = _write_immutable_snapshot(
                    registry_dir,
                    session_key,
                    f"{meta['package_id']}_transcripts",
                    explicit_transcripts_bytes,
                )
                transcripts_download_name = explicit_transcripts_html.name
            elif old_spec is not None and old_spec.get("transcripts_snapshot_path"):
                # Version-safe inheritance: ONLY inherit companion transcripts if package_id, draft_id,
                # and draft_content_hash all match the same draft version (never bind stale transcripts to a new draft).
                old_meta = old_spec.get("meta") or {}
                if meta.get("draft_content_hash") or old_meta.get("draft_content_hash"):
                    same_version = (
                        old_meta.get("package_id") == meta.get("package_id")
                        and old_meta.get("draft_id") == meta.get("draft_id")
                        and old_meta.get("draft_content_hash") == meta.get("draft_content_hash")
                    )
                else:
                    old_snap = Path(str(old_spec.get("snapshot_path") or ""))
                    same_version = (
                        old_meta.get("package_id") == meta.get("package_id")
                        and old_meta.get("version") == meta.get("version")
                        and old_snap.is_file()
                        and old_snap.read_bytes() == html_bytes
                    )
                old_tr_path = Path(str(old_spec["transcripts_snapshot_path"]))
                if same_version and old_tr_path.is_file():
                    try:
                        _validate_transcripts_coupling(meta, old_tr_path.read_bytes(), str(old_tr_path))
                        transcripts_snapshot_path = old_tr_path
                        transcripts_download_name = old_spec.get("transcripts_download_name") or old_tr_path.name
                    except Exception:
                        transcripts_snapshot_path = None
                        transcripts_download_name = None

            if args.lan:
                mode_flag = "lan"
            elif args.local:
                mode_flag = "local"
            elif old_spec is not None:
                mode_flag = str(old_spec.get("mode") or "local")
            else:
                mode_flag = "local"

            if mode_flag == "lan":
                if old_spec is not None and old_spec.get("access_token"):
                    access_token: Optional[str] = str(old_spec["access_token"])
                else:
                    access_token = secrets.token_urlsafe(32)
            else:
                access_token = None

            if args.port is not None:
                preferred_port = int(args.port)
                fallback_ephemeral = False
            elif old_spec is not None and old_spec.get("port"):
                preferred_port = int(old_spec["port"])
                fallback_ephemeral = True
            else:
                preferred_port = DEFAULT_PREFERRED_PORT
                fallback_ephemeral = True

            cookie_name = _safe_cookie_name(session_key, meta["package_id"])
            new_server_id = f"srv_{secrets.token_hex(8)}"
            new_spec: Dict[str, Any] = {
                "session": session_key,
                "server_id": new_server_id,
                "mode": mode_flag,
                "port": preferred_port,
                "fallback_to_ephemeral": fallback_ephemeral,
                "snapshot_path": str(snapshot_path),
                "source_html_path": str(html_path),
                "download_name": html_path.name,
                "transcripts_snapshot_path": str(transcripts_snapshot_path) if transcripts_snapshot_path is not None else None,
                "transcripts_download_name": transcripts_download_name,
                "state_path": str(state_path),
                "backup_dir": str(backup_dir),
                "registry_dir": str(registry_dir),
                "project_dir": str(effective_project_dir) if effective_project_dir is not None else None,
                "media_map_path": str(effective_media_map) if effective_media_map is not None else None,
                "ffmpeg_path": effective_ffmpeg,
                "cookie_name": cookie_name,
                "access_token": access_token,
                "meta": meta,
            }

            # 4. Stop verified previous daemon cleanly if running; fail closed if termination fails.
            if old_spec is not None:
                old_pid = int(old_spec["pid"])
                old_port = int(old_spec["port"])
                terminated = _terminate_pid(old_pid, timeout=3.0)
                if not terminated or _is_pid_alive(old_pid):
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "error_code": "previous_daemon_terminate_failed",
                                "error": (
                                    f"Failed to terminate existing review daemon (pid={old_pid}, port={old_port}); "
                                    "preserving existing session record"
                                ),
                                "session": session_key,
                                "previous_session_untouched": True,
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        file=sys.stderr,
                    )
                    return 1
                _wait_port_free(old_port, timeout=3.0)

            # 5. Spawn new detached daemon & verify /api/health.
            ready_data, err = _spawn_detached_daemon(registry_dir, session_key, new_spec)
            if ready_data is None:
                rolled_back = False
                if old_spec is not None and Path(str(old_spec.get("snapshot_path", ""))).is_file():
                    restore_server_id = f"srv_{secrets.token_hex(8)}"
                    restore_spec = {
                        "session": session_key,
                        "server_id": restore_server_id,
                        "mode": old_spec["mode"],
                        "port": int(old_spec["port"]),
                        "fallback_to_ephemeral": True,
                        "snapshot_path": old_spec["snapshot_path"],
                        "source_html_path": old_spec.get("source_html_path"),
                        "download_name": old_spec.get("download_name") or "roughcut_review.html",
                        "transcripts_snapshot_path": old_spec.get("transcripts_snapshot_path"),
                        "transcripts_download_name": old_spec.get("transcripts_download_name"),
                        "state_path": old_spec["state_path"],
                        "backup_dir": old_spec["backup_dir"],
                        "registry_dir": old_spec.get("registry_dir") or str(registry_dir),
                        "project_dir": old_spec.get("project_dir"),
                        "media_map_path": old_spec.get("media_map_path"),
                        "ffmpeg_path": old_spec.get("ffmpeg_path"),
                        "cookie_name": old_spec.get("cookie_name")
                        or _safe_cookie_name(session_key, old_spec["meta"]["package_id"]),
                        "access_token": old_spec.get("access_token"),
                        "meta": old_spec["meta"],
                    }
                    rb_ready, _rb_err = _spawn_detached_daemon(registry_dir, session_key, restore_spec)
                    if rb_ready is not None:
                        rolled_back = True
                        restored_record = dict(restore_spec)
                        restored_record["pid"] = int(rb_ready["pid"])
                        restored_record["port"] = int(rb_ready["port"])
                        restored_record["log_path"] = rb_ready.get("log_path")
                        restored_record["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        _atomic_write_json(sess_file, restored_record, mode=0o600)

                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": err or "Failed to launch new detached daemon",
                            "rolled_back_to_previous": rolled_back,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    file=sys.stderr,
                )
                return 1

            actual_port = int(ready_data["port"])
            record = dict(new_spec)
            record["pid"] = int(ready_data["pid"])
            record["port"] = actual_port
            record["log_path"] = ready_data.get("log_path")
            record["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            _atomic_write_json(sess_file, record, mode=0o600)
    except SessionLockBusyError as exc:
        print(
            json.dumps(
                {"ok": False, "error_code": "session_lock_busy", "error": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1

    urls = _build_url_fields(mode_flag, actual_port, access_token=access_token)
    opened_browser = False
    if mode_flag == "local" and args.open:
        opened_browser = _open_in_default_browser(urls["local_url"])

    output: Dict[str, Any] = {
        "ok": True,
        "session": session_key,
        "server_id": new_server_id,
        "pid": record["pid"],
        "mode": mode_flag,
        "port": actual_port,
        "local_url": urls["local_url"],
        "opened_browser": opened_browser,
        "snapshot_path": str(snapshot_path),
        "snapshot_sha12": ready_data.get("snapshot_sha12"),
        "audio_enabled": bool(ready_data.get("audio_enabled", False)),
        "transcripts_enabled": bool(ready_data.get("transcripts_enabled", False)),
        "transcripts_sha12": ready_data.get("transcripts_sha12"),
        "transcripts_audio_enabled": bool(ready_data.get("transcripts_audio_enabled", False)),
        "state_path": str(state_path),
        "log_path": record["log_path"],
        "cookie_name": cookie_name,
        "package_id": meta["package_id"],
        "draft_id": meta.get("draft_id"),
        "draft_schema_version": meta.get("draft_schema_version"),
        "draft_content_hash": meta.get("draft_content_hash"),
        "content_draft_ref": meta.get("content_draft_ref"),
        "run_id": meta.get("run_id"),
        "version_label": meta.get("version_label"),
        "draft_anchor_id": meta.get("draft_anchor_id"),
    }
    if mode_flag == "lan":
        for k in ("lan_url", "mdns_url", "authorized_lan_url", "authorized_mdns_url", "authorized_local_url"):
            if urls.get(k):
                output[k] = urls[k]
    if ready_data.get("warning"):
        output["warning"] = ready_data["warning"]

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    registry_dir = Path(args.registry_dir).expanduser().resolve() if args.registry_dir else _default_registry_dir()
    session_key = _normalize_session_name(args.session)
    sess_file = _session_file(registry_dir, session_key)
    if not sess_file.is_file():
        print(json.dumps({"ok": True, "session": session_key, "running": False}, ensure_ascii=False, indent=2))
        return 0

    rec = json.loads(sess_file.read_text(encoding="utf-8"))
    port = int(rec.get("port") or 0)
    pid = int(rec.get("pid") or 0)
    server_id = str(rec.get("server_id") or "")
    health = _probe_loopback_health(port) if port > 0 else None
    running = bool(
        health
        and health.get("ok")
        and health.get("server_id") == server_id
        and int(health.get("pid", -1)) == pid
    )
    mode_flag = str(rec.get("mode") or "local")
    token = rec.get("access_token") if args.show_authorized_urls else None
    urls = _build_url_fields(mode_flag, port, access_token=token) if running else {}

    out: Dict[str, Any] = {
        "ok": True,
        "session": session_key,
        "running": running,
        "mode": mode_flag,
        "port": port if running else None,
        "pid": pid if running else None,
        "server_id": server_id if running else None,
        "package_id": (rec.get("meta") or {}).get("package_id"),
        "draft_id": (rec.get("meta") or {}).get("draft_id"),
        "draft_schema_version": (rec.get("meta") or {}).get("draft_schema_version"),
        "draft_content_hash": (rec.get("meta") or {}).get("draft_content_hash"),
        "version_label": (rec.get("meta") or {}).get("version_label"),
        "state_path": rec.get("state_path"),
        "snapshot_path": rec.get("snapshot_path"),
        "transcripts_enabled": bool(health.get("transcripts_enabled")) if running and health else bool(rec.get("transcripts_snapshot_path")),
        "transcripts_sha12": health.get("transcripts_sha12") if running and health else None,
        "token_configured": bool(rec.get("access_token")),
    }
    if running:
        out["local_url"] = urls.get("local_url")
        if mode_flag == "lan":
            for k in ("lan_url", "mdns_url"):
                if urls.get(k):
                    out[k] = urls[k]
            if args.show_authorized_urls:
                for k in ("authorized_lan_url", "authorized_mdns_url", "authorized_local_url"):
                    if urls.get(k):
                        out[k] = urls[k]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    registry_dir = Path(args.registry_dir).expanduser().resolve() if args.registry_dir else _default_registry_dir()
    session_key = _normalize_session_name(args.session)
    if not registry_dir.exists():
        print(
            json.dumps({"ok": True, "session": session_key, "stopped": False, "reason": "not_found"}, ensure_ascii=False, indent=2)
        )
        return 0

    try:
        with _session_lock(registry_dir, session_key):
            sess_file = _session_file(registry_dir, session_key)
            if not sess_file.is_file():
                print(
                    json.dumps(
                        {"ok": True, "session": session_key, "stopped": False, "reason": "not_found"},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0

            rec = json.loads(sess_file.read_text(encoding="utf-8"))
            port = int(rec.get("port") or 0)
            pid = int(rec.get("pid") or 0)
            rec_state, _health = _inspect_recorded_session(rec)
            verified = rec_state == "verified_live"
            stopped = False
            reason = "verified_and_terminated"
            if verified:
                stopped = _terminate_pid(pid, timeout=3.0)
                if not stopped or _is_pid_alive(pid):
                    stopped = False
                    reason = "terminate_timeout"
            elif rec_state == "unverified_alive":
                reason = "health_probe_failed_while_pid_alive"
                if not getattr(args, "force_clear_stale", False):
                    # Preserve session record so a temporarily unresponsive live daemon is never stranded.
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "error_code": "unverified_live_pid_record_preserved",
                                "session": session_key,
                                "stopped": False,
                                "verified": False,
                                "reason": reason,
                                "pid": pid,
                                "port": port,
                                "session_record_preserved": True,
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        file=sys.stderr,
                    )
                    return 1
                reason = "stale_or_unverified_pid_force_cleared"
            else:
                reason = "stale_dead_pid_cleaned"

            if verified and not stopped:
                # Preserve session record so status/stop can continue managing the still-running daemon.
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error_code": "terminate_timeout",
                            "session": session_key,
                            "stopped": False,
                            "verified": True,
                            "reason": reason,
                            "pid": pid,
                            "port": port,
                            "session_record_preserved": True,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    file=sys.stderr,
                )
                return 1

            try:
                sess_file.unlink(missing_ok=True)
            except OSError:
                pass
            audio_cache_root = registry_dir / "audio_cache"
            session_audio_cache = audio_cache_root / _stable_id_slug(session_key, "default")
            _cleanup_owned_audio_cache(audio_cache_root, session_audio_cache)
    except SessionLockBusyError as exc:
        print(
            json.dumps(
                {"ok": False, "error_code": "session_lock_busy", "error": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1

    print(
        json.dumps(
            {"ok": True, "session": session_key, "stopped": stopped, "verified": verified, "reason": reason},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    html_path = Path(args.html).expanduser().resolve()
    if not html_path.is_file():
        print(json.dumps({"ok": False, "error": f"HTML file not found: {html_path}"}, ensure_ascii=False), file=sys.stderr)
        return 1

    try:
        meta = extract_metadata_from_html(html_path)
    except Exception as exc:
        if args.package_id:
            meta = {
                "package_id": args.package_id,
                "draft_id": None,
                "title": html_path.stem,
                "version": "",
                "mode": "review",
            }
        else:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1

    if args.package_id:
        meta["package_id"] = args.package_id

    default_state, default_backup = _default_state_and_backup(html_path, meta["package_id"])
    state_path = Path(args.state).expanduser().resolve() if args.state else default_state
    backup_dir = Path(args.backup_dir).expanduser().resolve() if args.backup_dir else default_backup
    registry_dir = Path(args.registry_dir).expanduser().resolve() if getattr(args, "registry_dir", None) else _default_registry_dir()
    ready_path = Path(args.ready_json).expanduser().resolve() if args.ready_json else None
    project_dir = Path(args.project).expanduser().resolve() if getattr(args, "project", None) else None
    media_map_path = Path(args.media_map).expanduser().resolve() if getattr(args, "media_map", None) else None
    ffmpeg_path = getattr(args, "ffmpeg", None)
    transcripts_html_path = (
        Path(args.transcripts_html).expanduser().resolve() if getattr(args, "transcripts_html", None) else None
    )
    if transcripts_html_path is not None:
        if not transcripts_html_path.is_file():
            print(
                json.dumps({"ok": False, "error": f"Transcripts HTML file not found: {transcripts_html_path}"}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 1
        try:
            _validate_transcripts_coupling(meta, transcripts_html_path.read_bytes(), str(transcripts_html_path))
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1

    try:
        media_dirs: List[Path] = []
        if project_dir is not None or media_map_path is not None:
            _, media_dirs = _load_media_sources(project_dir, media_map_path)
        _assert_write_path_isolated(state_path, "state_path", project_dir=project_dir, media_dirs=media_dirs)
        _assert_write_path_isolated(backup_dir, "backup_dir", project_dir=project_dir, media_dirs=media_dirs)
        _assert_write_path_isolated(registry_dir, "registry_dir", project_dir=project_dir, media_dirs=media_dirs)
        if ready_path is not None:
            _assert_write_path_isolated(ready_path, "ready_json", project_dir=project_dir, media_dirs=media_dirs)
        session_key_pre = _normalize_session_name(args.session)
        _audio_root_srv = registry_dir / "audio_cache"
        _session_cache_srv = _audio_root_srv / _stable_id_slug(session_key_pre, "default")
        _pkg_cache_srv = _session_cache_srv / _stable_id_slug(meta["package_id"], "pkg")
        _assert_audio_cache_safe(
            _audio_root_srv,
            _session_cache_srv,
            _pkg_cache_srv,
            project_dir=project_dir,
            media_dirs=media_dirs,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    mode_flag = "lan" if args.lan else "local"
    access_token = secrets.token_urlsafe(32) if mode_flag == "lan" else None
    session_key = _normalize_session_name(args.session)
    cookie_name = _safe_cookie_name(args.session, meta["package_id"])
    server_id = f"srv_{secrets.token_hex(8)}"

    try:
        return _run_server_loop(
            snapshot_path=html_path,
            state_path=state_path,
            backup_dir=backup_dir,
            meta=meta,
            mode_flag=mode_flag,
            port=int(args.port),
            fallback_to_ephemeral=False,
            server_id=server_id,
            cookie_name=cookie_name,
            access_token=access_token,
            download_name=html_path.name,
            ready_json_path=ready_path,
            session_key=session_key,
            registry_dir=registry_dir,
            project_dir=project_dir,
            media_map_path=media_map_path,
            ffmpeg_path=ffmpeg_path,
            transcripts_snapshot_path=transcripts_html_path,
            transcripts_download_name=transcripts_html_path.name if transcripts_html_path is not None else None,
        )
    except (StatePackageMismatchError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Serve or manage detached script-roughcut review HTML servers with live atomic autosave."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Start or hot-swap a detached review server session")
    p_start.add_argument("--session", default="default", help="Session key (used for hot-swap & cookie isolation)")
    p_start.add_argument("--html", required=True, help="Path to rendered interactive review HTML")
    p_start.add_argument("--state", default=None, help="Optional live state JSON path (defaults per package_id)")
    p_start.add_argument("--backup-dir", default=None, help="Optional rotating backup directory")
    p_start.add_argument("--package-id", default=None, help="Optional package_id override")
    p_start.add_argument("--port", type=int, default=None, help="Optional explicit port (defaults to inherited or 8765)")
    mode_grp = p_start.add_mutually_exclusive_group()
    mode_grp.add_argument("--lan", action="store_true", help="Enable LAN dual-stack mode with token auth")
    mode_grp.add_argument("--local", action="store_true", help="Force localhost-only mode")
    p_start.add_argument("--open", action="store_true", help="Open local_url in default browser (ignored in --lan mode)")
    p_start.add_argument("--registry-dir", default=None, help="Registry directory for sessions/snapshots/logs")
    p_start.add_argument("--project", default=None, help="Optional Roughcut project directory (read-only) for /api/audio")
    p_start.add_argument("--media-map", default=None, help="Optional read-only JSON mapping source_id/source -> media path")
    p_start.add_argument("--ffmpeg", default=None, help="Optional explicit ffmpeg binary path")
    p_start.add_argument("--transcripts-html", default=None, help="Optional companion「全部同期声」HTML path")
    p_start.set_defaults(func=cmd_start)

    p_status = sub.add_parser("status", help="Inspect live review session status (tokens redacted by default)")
    p_status.add_argument("--session", default="default", help="Session key")
    p_status.add_argument("--registry-dir", default=None, help="Registry directory")
    p_status.add_argument(
        "--show-authorized-urls",
        action="store_true",
        help="Explicitly emit authorized_lan_url / authorized_mdns_url for re-delivery to user",
    )
    p_status.set_defaults(func=cmd_status)

    p_stop = sub.add_parser("stop", help="Verify server_id + pid and stop a detached review session")
    p_stop.add_argument("--session", default="default", help="Session key")
    p_stop.add_argument("--registry-dir", default=None, help="Registry directory")
    p_stop.add_argument(
        "--force-clear-stale",
        action="store_true",
        help="Explicitly clear a session record whose PID is alive but permanently fails /api/health (never kills the PID)",
    )
    p_stop.set_defaults(func=cmd_stop)

    p_serve = sub.add_parser("serve", help="Run review server in foreground")
    p_serve.add_argument("--html", required=True, help="Path to rendered interactive review HTML")
    p_serve.add_argument("--state", default=None, help="Path to live autosave JSON file")
    p_serve.add_argument("--backup-dir", default=None, help="Directory for rotating backups")
    p_serve.add_argument("--package-id", default=None, help="Optional explicit package_id")
    p_serve.add_argument("--session", default=None, help="Optional session key for cookie scoping")
    p_serve.add_argument("--port", type=int, default=0, help="TCP port to bind (default 0 = auto free port)")
    p_serve.add_argument("--lan", action="store_true", help="Expose on LAN dual-stack with token auth")
    p_serve.add_argument("--ready-json", default=None, help="Optional ready-json file path")
    p_serve.add_argument("--registry-dir", default=None, help="Registry directory for audio cache")
    p_serve.add_argument("--project", default=None, help="Optional Roughcut project directory (read-only) for /api/audio")
    p_serve.add_argument("--media-map", default=None, help="Optional read-only JSON mapping source_id/source -> media path")
    p_serve.add_argument("--ffmpeg", default=None, help="Optional explicit ffmpeg binary path")
    p_serve.add_argument("--transcripts-html", default=None, help="Optional companion「全部同期声」HTML path")
    p_serve.set_defaults(func=cmd_serve)

    p_daemon = sub.add_parser("_daemon", help=argparse.SUPPRESS)
    p_daemon.add_argument("--config", required=True)
    p_daemon.add_argument("--ready-json", default=None)
    p_daemon.set_defaults(func=cmd_daemon)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Backward compatibility: `serve_review.py --html foo.html` -> `serve` subcommand
    if raw_argv and raw_argv[0] not in SUBCOMMANDS and raw_argv[0] not in ("-h", "--help"):
        raw_argv = ["serve", *raw_argv]
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
