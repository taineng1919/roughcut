#!/usr/bin/env python3
"""Render a standalone「全部同期声」companion HTML page for Roughcut / 台本.

Strictly read-only against Roughcut projects: uses only official read-only CLI
commands (`project-open`, `content-draft-read`, `readable-transcript-read`,
`transcript-page`) — NEVER calls `workflow-status` and NEVER reads internal
`transcripts/*.json` directly.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit, urlunsplit

TICKS_PER_SECOND = 120_000
PAGE_LIMIT = 200
LARGE_HTML_WARN_BYTES = 8 * 1024 * 1024

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
INLINE_URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]]+", re.IGNORECASE)
REL_URL_QUERY_RE = re.compile(r"(?:[A-Za-z0-9_./:-]*)(?:\?|&#0*63;|&#x0*3f;)[^\s\"'<>()\[\]]+", re.IGNORECASE)
ENTITY_QUERY_PARAM_RE = re.compile(
    r"(\?|&#0*63;|&#x0*3f;|&amp;|&#0*38;|&#x0*26;|&)([\t\r\n]*[^=&#?\"' <>]+)=([^&#\"'\s<>]*)",
    re.IGNORECASE,
)
URL_CTRL_RE = re.compile(r"[\t\r\n]+")

SCHEMA_EXAMPLE: Dict[str, Any] = {
    "package_id": "myproject-draft_001",
    "draft_id": "draft_001",
    "draft_content_hash": "0" * 64,
    "version_label": "V1",
    "title": "《示例人物专题》",
    "version": "V1｜全部同期声",
    "view_hash": "a" * 64,
    "project_revision": 5,
    "sources": [
        {
            "source_id": "src_01",
            "transcript_version_id": "tv_01",
            "display_name": "01_深度采访_主收声",
            "original_file": "A机/C0011.MP4",
            "duration_sec": 120.0,
        }
    ],
    "paragraphs": [
        {
            "paragraph_id": "para_001",
            "display_number": "P001",
            "source_id": "src_01",
            "transcript_version_id": "tv_01",
            "source_display_name": "01_深度采访_主收声",
            "speaker": "主人公",
            "local_speaker_id": "spk_0",
            "text": "大家好，这里就是我每天工作的地方。\n其实那年冬天店里只剩两个人。",
            "start_ticks": 1_488_000,
            "end_ticks": 3_408_000,
            "segments": [
                {
                    "segment_id": "seg_000010",
                    "start_ticks": 1_488_000,
                    "end_ticks": 2_184_000,
                    "text": "大家好，这里就是我每天工作的地方。",
                },
                {
                    "segment_id": "seg_000011",
                    "start_ticks": 2_280_000,
                    "end_ticks": 3_408_000,
                    "text": "其实那年冬天店里只剩两个人。",
                },
            ],
        }
    ],
}


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="strict")
            except Exception:
                pass


def _safe_inline_json(obj: Any) -> str:
    """Serialize RFC 8259-compliant JSON safely for embedding inside an HTML <script> block."""
    raw = json.dumps(obj, ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\u0021--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _unescape_html_twice(text: str) -> str:
    decoded = text
    for _ in range(2):
        nxt = html.unescape(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    return decoded


def _whatwg_normalize_url(text: str) -> str:
    decoded = _unescape_html_twice(text)
    return URL_CTRL_RE.sub("", decoded).strip(
        " \x00\x01\x02\x03\x04\x05\x06\x07\x08\x0b\x0c\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f"
    )


def _strip_token_query_params(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    uses_amp_entity = "&amp;" in text.lower()
    decoded = _whatwg_normalize_url(text)
    parsed = urlsplit(decoded)
    if not parsed.query:
        return text
    kept_pairs: List[str] = []
    removed = False
    for pair in parsed.query.split("&"):
        if not pair:
            continue
        raw_key = pair.split("=", 1)[0]
        if unquote(URL_CTRL_RE.sub("", raw_key)).strip().lower() == "token":
            removed = True
            continue
        kept_pairs.append(pair)
    if not removed:
        return text
    joiner = "&amp;" if uses_amp_entity else "&"
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, joiner.join(kept_pairs), parsed.fragment))


def _scrub_string_tokens(text: str) -> str:
    if not text:
        return text
    whatwg = _whatwg_normalize_url(text)
    if ("?" not in whatwg and "&" not in whatwg) or "token" not in unquote(whatwg).lower():
        return text
    if " " not in whatwg and (re.match(r"^https?://", whatwg, re.IGNORECASE) or whatwg.startswith(("/", "?"))):
        stripped = _strip_token_query_params(text)
        if stripped != text:
            return stripped
    cleaned = INLINE_URL_RE.sub(lambda m: _strip_token_query_params(m.group(0)), text)
    whatwg_after = _whatwg_normalize_url(cleaned)
    if ("?" in whatwg_after or "&" in whatwg_after) and "token" in unquote(whatwg_after).lower():
        cleaned = REL_URL_QUERY_RE.sub(lambda m: _strip_token_query_params(m.group(0)), cleaned)
        whatwg_after = _whatwg_normalize_url(cleaned)
    if ("?" in whatwg_after or "&" in whatwg_after) and "token" in unquote(whatwg_after).lower():
        def _mask_rel_token(m: re.Match[str]) -> str:
            if unquote(_whatwg_normalize_url(m.group(2))).strip().lower() == "token":
                return f"{m.group(1)}token=REDACTED"
            return m.group(0)
        cleaned = ENTITY_QUERY_PARAM_RE.sub(_mask_rel_token, cleaned)
    return cleaned


def _scrub_sensitive_keys(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            key_lower = str(k).strip().lower()
            if key_lower == "access_token" or key_lower.startswith("authorized_"):
                continue
            clean_k = _scrub_string_tokens(k) if isinstance(k, str) else k
            if isinstance(v, str) and key_lower in ("lan_url", "mdns_url", "local_url"):
                cleaned[clean_k] = _strip_token_query_params(v)
            else:
                cleaned[clean_k] = _scrub_sensitive_keys(v)
        return cleaned
    if isinstance(obj, list):
        return [_scrub_sensitive_keys(item) for item in obj]
    if isinstance(obj, str):
        return _scrub_string_tokens(obj)
    return obj


def _sanitize_original_file(raw: Any) -> Optional[str]:
    """Strip absolute path prefixes and traversal so no local filesystem path leaks into offline HTML."""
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
        tail = parts[-2:] if len(parts) >= 2 else parts[-1:]
        if len(tail) == 2 and tail[0].lower() in ("users", "volumes", "home"):
            tail = tail[-1:]
        return "/".join(tail)
    return "/".join(parts)


def _short_draft_id(draft_id: str) -> str:
    text = str(draft_id or "").strip()
    if len(text) <= 14:
        return text
    return text[:12]


def _canonical_normalize_string(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in normalized):
        raise ValueError("canonical JSON rejects unpaired surrogate characters")
    return normalized


def _canonical_normalize_json(value: Any) -> Any:
    """Mirror Core domain/workflow.py canonical_json_v1 (CRLF/CR->LF + NFC) for exact subject_content_hash."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return _canonical_normalize_string(value)
    if isinstance(value, list):
        return [_canonical_normalize_json(item) for item in value]
    if isinstance(value, dict):
        normalized: Dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("canonical JSON object keys must be strings")
            nk = _canonical_normalize_string(k)
            if nk in normalized:
                raise ValueError("canonical JSON contains duplicate normalized keys")
            normalized[nk] = _canonical_normalize_json(v)
        return normalized
    raise ValueError(f"Unsupported value type in canonical JSON: {type(value).__name__}")


def _content_draft_subject_hash(draft: Dict[str, Any]) -> Optional[str]:
    """Derive exact Core subject_content_hash('content_draft', schema_version, draft) when schema_version is present."""
    sv = draft.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, int) or sv <= 0:
        return None
    envelope = {
        "hash_schema": 1,
        "hash_kind": "subject_content",
        "subject_kind": "content_draft",
        "schema_version": sv,
        "content": draft,
    }
    raw = json.dumps(
        _canonical_normalize_json(envelope),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _ticks_to_sec(ticks: int) -> float:
    return round(float(ticks) / float(TICKS_PER_SECOND), 3)


def _sec_to_ticks(sec: float) -> int:
    return int(round(float(sec) * TICKS_PER_SECOND))


def _resolve_cli_cmd(explicit_cli: Optional[str]) -> List[str]:
    if explicit_cli:
        cand = Path(explicit_cli).expanduser().resolve()
        if not cand.is_file():
            raise FileNotFoundError(f"roughcut CLI not found at --cli: {cand}")
        if cand.suffix.lower() == ".py":
            return [sys.executable, str(cand)]
        return [str(cand)]
    found = shutil.which("roughcut")
    if found:
        return [found]
    return [sys.executable, "-m", "roughcut.cli"]


def _run_cli_json(cli_cmd: Sequence[str], args: Sequence[str]) -> Dict[str, Any]:
    cmd = [*cli_cmd, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stdout or stderr or f"exit code {proc.returncode}"
        raise RuntimeError(f"roughcut CLI failed ({' '.join(args[:2])}): {detail}")
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"roughcut CLI returned non-JSON output for {args[0]!r}: {stdout[:200]}") from exc
    if not isinstance(payload, dict) or payload.get("ok") is False:
        raise RuntimeError(f"roughcut CLI returned error for {args[0]!r}: {payload}")
    return payload


def _read_project(cli_cmd: Sequence[str], project_dir: Path) -> Dict[str, Any]:
    payload = _run_cli_json(cli_cmd, ["project-open", "--project", str(project_dir)])
    proj = payload.get("project")
    if not isinstance(proj, dict) or not isinstance(proj.get("revision"), int):
        raise ValueError("project-open returned invalid project payload")
    return proj


def _read_content_draft(cli_cmd: Sequence[str], project_dir: Path, draft_id: str) -> Dict[str, Any]:
    payload = _run_cli_json(
        cli_cmd,
        ["content-draft-read", "--project", str(project_dir), "--content-draft-id", draft_id],
    )
    draft = payload.get("content_draft")
    if not isinstance(draft, dict) or draft.get("content_draft_id") != draft_id:
        raise ValueError(f"content-draft-read returned unexpected draft for {draft_id!r}")
    return draft


def _read_all_readable_paragraphs(
    cli_cmd: Sequence[str],
    project_dir: Path,
    bindings: List[Dict[str, str]],
    expected_revision: int,
) -> Dict[str, Any]:
    offset = 0
    paragraphs: List[Dict[str, Any]] = []
    frozen_meta: Optional[Dict[str, Any]] = None
    bindings_json = json.dumps(bindings, ensure_ascii=False)
    while True:
        payload = _run_cli_json(
            cli_cmd,
            [
                "readable-transcript-read",
                "--project",
                str(project_dir),
                "--source-bindings-json",
                bindings_json,
                "--expected-revision",
                str(expected_revision),
                "--offset",
                str(offset),
                "--limit",
                str(PAGE_LIMIT),
            ],
        )
        view = payload.get("readable_transcript")
        if not isinstance(view, dict) or not isinstance(view.get("paragraphs"), list):
            raise ValueError("readable-transcript-read returned invalid view payload")
        current = {
            "view_hash": view.get("view_hash"),
            "project_id": view.get("project_id"),
            "project_revision": view.get("project_revision"),
            "source_bindings": view.get("source_bindings"),
        }
        if (
            not isinstance(current["view_hash"], str)
            or not SHA256_RE.fullmatch(current["view_hash"])
            or not isinstance(current["project_revision"], int)
            or not isinstance(current["source_bindings"], list)
        ):
            raise ValueError("readable-transcript-read returned invalid metadata")
        if frozen_meta is None:
            frozen_meta = current
        elif current != frozen_meta:
            raise RuntimeError("readable transcript view changed during pagination; please retry")
        paragraphs.extend(view["paragraphs"])
        cursor = view.get("next_cursor")
        if cursor is None:
            break
        if not isinstance(cursor, int) or cursor <= offset:
            raise ValueError(f"Invalid next_cursor from readable-transcript-read: {cursor!r}")
        offset = cursor
    if frozen_meta is None:
        raise ValueError("readable-transcript-read returned no pages")
    return {**frozen_meta, "paragraphs": paragraphs}


def _read_all_transcript_segments(
    cli_cmd: Sequence[str],
    project_dir: Path,
    bindings: List[Dict[str, str]],
) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    seg_map: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for b in bindings:
        sid = str(b["source_id"])
        tvid = str(b["transcript_version_id"])
        offset = 0
        while True:
            payload = _run_cli_json(
                cli_cmd,
                [
                    "transcript-page",
                    "--project",
                    str(project_dir),
                    "--source-id",
                    sid,
                    "--transcript-id",
                    tvid,
                    "--offset",
                    str(offset),
                    "--limit",
                    str(PAGE_LIMIT),
                ],
            )
            page = payload.get("transcript_page")
            if not isinstance(page, dict) or not isinstance(page.get("segments"), list):
                raise ValueError(f"transcript-page returned invalid payload for ({sid}, {tvid})")
            for seg in page["segments"]:
                if not isinstance(seg, dict) or not seg.get("segment_id"):
                    continue
                seg_id = str(seg["segment_id"])
                eff_text = str(seg.get("corrected_text") or seg.get("original_text") or "")
                seg_map[(sid, tvid, seg_id)] = {
                    "segment_id": seg_id,
                    "start_ticks": int(seg.get("start_ticks", 0)),
                    "end_ticks": int(seg.get("end_ticks", 0)),
                    "text": eff_text,
                }
            next_off = page.get("next_offset")
            if next_off is None:
                break
            if not isinstance(next_off, int) or next_off <= offset:
                raise ValueError(f"Invalid next_offset from transcript-page: {next_off!r}")
            offset = next_off
    return seg_map


def _merge_intervals(intervals: Sequence[Tuple[int, int]]) -> List[Tuple[int, int]]:
    cleaned = sorted((int(a), int(b)) for a, b in intervals if int(b) > int(a))
    if not cleaned:
        return []
    merged: List[Tuple[int, int]] = [cleaned[0]]
    for a, b in cleaned[1:]:
        pa, pb = merged[-1]
        if a <= pb:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def _covered_ticks_in_range(merged: Sequence[Tuple[int, int]], start: int, end: int) -> int:
    if end <= start or not merged:
        return 0
    total = 0
    for a, b in merged:
        if b <= start:
            continue
        if a >= end:
            break
        lo = max(start, a)
        hi = min(end, b)
        if hi > lo:
            total += hi - lo
    return total


def _build_entry_map_from_review_data(
    review_data: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]]]:
    """Map draftBlockId -> list of Taiben entry summaries, plus list of all voice entries."""
    by_block: Dict[str, List[Dict[str, Any]]] = {}
    voice_entries: List[Dict[str, Any]] = []
    if not isinstance(review_data, dict):
        return by_block, voice_entries
    sec_titles: Dict[str, str] = {}
    for sec in review_data.get("sections") or []:
        if isinstance(sec, dict) and sec.get("id"):
            sec_titles[str(sec["id"])] = str(sec.get("title") or "")
    entries = review_data.get("entries") or []
    for idx, e in enumerate(entries, start=1):
        if not isinstance(e, dict):
            continue
        eid = str(e.get("id") or "").strip()
        if not eid:
            continue
        info = {
            "entryId": eid,
            "no": idx,
            "chapter": str(e.get("chapter") or ""),
            "chapterTitle": sec_titles.get(str(e.get("chapter") or ""), ""),
            "draftBlockId": str(e.get("draftBlockId") or "").strip(),
        }
        if info["draftBlockId"]:
            by_block.setdefault(info["draftBlockId"], []).append(info)
        if e.get("type") in ("同期声", "解说"):
            voice_entries.append({**info, "_raw": e})
    return by_block, voice_entries


def _build_draft_coverage_index(
    draft: Optional[Dict[str, Any]],
    review_data: Optional[Dict[str, Any]],
) -> Tuple[
    Dict[Tuple[str, str, str], List[Tuple[int, int]]],
    Dict[Tuple[str, str, str], List[Dict[str, Any]]],
    Dict[str, List[Tuple[int, int, Dict[str, Any]]]],
]:
    """Build exact tick-interval coverage maps from bound ContentDraft blocks (source_excerpt.refs + recorded narration.recorded_refs)."""
    by_block, voice_entries = _build_entry_map_from_review_data(review_data)
    seg_intervals_raw: Dict[Tuple[str, str, str], List[Tuple[int, int]]] = {}
    seg_users: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    fallback_src_intervals: Dict[str, List[Tuple[int, int, Dict[str, Any]]]] = {}

    if isinstance(draft, dict) and isinstance(draft.get("blocks"), list):
        for blk in draft["blocks"]:
            if not isinstance(blk, dict):
                continue
            kind = blk.get("kind")
            if kind == "source_excerpt":
                blk_refs = blk.get("refs") or []
            elif kind == "narration" and blk.get("status") == "recorded":
                blk_refs = blk.get("recorded_refs") or []
            else:
                continue
            bid = str(blk.get("block_id") or "").strip()
            linked_entries = by_block.get(bid) or ([{"entryId": bid, "no": 0, "chapter": "", "chapterTitle": ""}] if bid else [])
            for ref in blk_refs:
                if not isinstance(ref, dict):
                    continue
                sid = str(ref.get("source_id") or "").strip()
                tvid = str(ref.get("transcript_version_id") or "").strip()
                seg_id = str(ref.get("segment_id") or "").strip()
                st = int(ref.get("start_ticks", 0))
                et = int(ref.get("end_ticks", 0))
                if not sid or not tvid or not seg_id or et <= st:
                    continue
                key = (sid, tvid, seg_id)
                seg_intervals_raw.setdefault(key, []).append((st, et))
                if linked_entries:
                    bucket = seg_users.setdefault(key, [])
                    seen_ids = {u["entryId"] for u in bucket}
                    for le in linked_entries:
                        if le["entryId"] not in seen_ids:
                            bucket.append(
                                {
                                    "entryId": le["entryId"],
                                    "no": le["no"],
                                    "chapter": le["chapter"],
                                    "chapterTitle": le["chapterTitle"],
                                }
                            )
                            seen_ids.add(le["entryId"])
        seg_intervals = {k: _merge_intervals(v) for k, v in seg_intervals_raw.items()}
        return seg_intervals, seg_users, fallback_src_intervals

    # Fallback ONLY for --input mode without a bound Core Draft.
    # Precedence matches render_review_page.py / serve_review.py so stale audioSegments seconds
    # NEVER override narrowed card-level exact ticks, and multi-ref cards never collapse cut gaps.
    def _valid_ticks(obj: Any) -> Optional[Tuple[int, int]]:
        if not isinstance(obj, dict):
            return None
        raw_s = obj.get("start_ticks") if obj.get("start_ticks") is not None else obj.get("startTicks")
        raw_e = obj.get("end_ticks") if obj.get("end_ticks") is not None else obj.get("endTicks")
        if (
            isinstance(raw_s, int)
            and not isinstance(raw_s, bool)
            and isinstance(raw_e, int)
            and not isinstance(raw_e, bool)
            and raw_s >= 0
            and raw_e > raw_s
        ):
            return raw_s, raw_e
        return None

    for ve in voice_entries:
        raw_e = ve["_raw"]
        sid = str(raw_e.get("source_id") or "").strip()
        meta = {
            "entryId": ve["entryId"],
            "no": ve["no"],
            "chapter": ve["chapter"],
            "chapterTitle": ve["chapterTitle"],
        }
        refs = raw_e.get("refs")
        ref_intervals: List[Tuple[str, int, int]] = []
        if isinstance(refs, list) and refs:
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                ref_sid = str(ref.get("source_id") or "").strip() or sid
                rt = _valid_ticks(ref)
                if ref_sid and rt is not None:
                    ref_intervals.append((ref_sid, rt[0], rt[1]))

        # Priority 1: Multi-ref cards (emit each exact ref interval; never collapse cut-out gaps)
        if len(ref_intervals) > 1:
            for ref_sid, st, et in ref_intervals:
                fallback_src_intervals.setdefault(ref_sid, []).append((st, et, meta))
            continue

        # Priority 2: Authoritative card-level start_ticks/end_ticks (overrides stale audioSegments seconds)
        card_ticks = _valid_ticks(raw_e)
        if sid and card_ticks is not None:
            fallback_src_intervals.setdefault(sid, []).append((card_ticks[0], card_ticks[1], meta))
            continue

        # Priority 3: Single-ref refs[] ticks
        if len(ref_intervals) == 1:
            ref_sid, st, et = ref_intervals[0]
            fallback_src_intervals.setdefault(ref_sid, []).append((st, et, meta))
            continue

        if not sid:
            continue

        # Priority 4: Tick-bearing audioSegments (only entries carrying integer ticks)
        asegs = raw_e.get("audioSegments")
        aseg_tick_intervals: List[Tuple[int, int]] = []
        if isinstance(asegs, list) and asegs:
            for aseg in asegs:
                at = _valid_ticks(aseg)
                if at is not None:
                    aseg_tick_intervals.append(at)
        if aseg_tick_intervals:
            for st, et in aseg_tick_intervals:
                fallback_src_intervals.setdefault(sid, []).append((st, et, meta))
            continue

        # Priority 5: Legacy seconds-only fallback (only when NO ticks exist anywhere on the card)
        added_aseg_sec = False
        if isinstance(asegs, list) and asegs:
            for aseg in asegs:
                if isinstance(aseg, dict) and aseg.get("startSeconds") is not None and aseg.get("endSeconds") is not None:
                    st = _sec_to_ticks(float(aseg["startSeconds"]))
                    et = _sec_to_ticks(float(aseg["endSeconds"]))
                    if et > st:
                        fallback_src_intervals.setdefault(sid, []).append((st, et, meta))
                        added_aseg_sec = True
        if not added_aseg_sec and raw_e.get("startSeconds") is not None and raw_e.get("endSeconds") is not None:
            st = _sec_to_ticks(float(raw_e["startSeconds"]))
            et = _sec_to_ticks(float(raw_e["endSeconds"]))
            if et > st:
                fallback_src_intervals.setdefault(sid, []).append((st, et, meta))
    return {}, {}, fallback_src_intervals


def _assemble_from_project(
    project_dir: Path,
    *,
    cli_cmd: Sequence[str],
    content_draft_id: Optional[str] = None,
    review_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    proj = _read_project(cli_cmd, project_dir)
    revision = int(proj["revision"])
    draft: Optional[Dict[str, Any]] = None
    cli_draft_id = str(content_draft_id).strip() if content_draft_id else ""
    rd_draft_id = str((review_data or {}).get("draft_id") or "").strip()
    if cli_draft_id and rd_draft_id and cli_draft_id != rd_draft_id:
        raise ValueError(
            f"--content-draft-id ({cli_draft_id!r}) does not match review_data.draft_id ({rd_draft_id!r}); "
            "refusing to mix draft identity across versions."
        )
    resolved_draft_id = cli_draft_id or rd_draft_id
    computed_draft_hash: Optional[str] = None
    if resolved_draft_id:
        draft = _read_content_draft(cli_cmd, project_dir, resolved_draft_id)
        computed_draft_hash = _content_draft_subject_hash(draft)
        rd_hash = str((review_data or {}).get("draft_content_hash") or "").strip().lower()
        if computed_draft_hash and rd_hash and rd_hash != computed_draft_hash:
            raise ValueError(
                f"review_data.draft_content_hash ({rd_hash[:12]}) does not match authoritative "
                f"content-draft-read payload ({computed_draft_hash[:12]}) for {resolved_draft_id!r}."
            )
        raw_bindings = draft.get("source_bindings")
        if not isinstance(raw_bindings, list) or not raw_bindings:
            raise ValueError(f"ContentDraft {resolved_draft_id!r} has no source_bindings")
        bindings = [
            {
                "source_id": str(b["source_id"]),
                "transcript_version_id": str(b["transcript_version_id"]),
            }
            for b in raw_bindings
        ]
    else:
        active_map = proj.get("active_transcript_versions") or {}
        if not isinstance(active_map, dict):
            raise ValueError("project-open returned invalid active_transcript_versions")
        bindings = []
        for src in proj.get("sources") or []:
            if not isinstance(src, dict):
                continue
            sid = str(src.get("source_id") or "").strip()
            tvid = str(active_map.get(sid) or "").strip()
            if sid and tvid:
                bindings.append({"source_id": sid, "transcript_version_id": tvid})
        if not bindings:
            raise ValueError("Project has no active transcribed sources")

    readable = _read_all_readable_paragraphs(cli_cmd, project_dir, bindings, revision)
    seg_text_map = _read_all_transcript_segments(cli_cmd, project_dir, bindings)

    proj_sources_by_id: Dict[str, Dict[str, Any]] = {}
    for s in proj.get("sources") or []:
        if isinstance(s, dict) and s.get("source_id"):
            proj_sources_by_id[str(s["source_id"])] = s

    sources_raw: List[Dict[str, Any]] = []
    for b in bindings:
        sid = b["source_id"]
        tvid = b["transcript_version_id"]
        ps = proj_sources_by_id.get(sid) or {}
        loc = ps.get("locator") if isinstance(ps.get("locator"), dict) else {}
        raw_path = loc.get("project_relative_path") or loc.get("relative_path") or loc.get("absolute_path")
        probe = ps.get("probe") if isinstance(ps.get("probe"), dict) else {}
        dur_ticks = int(probe.get("duration_ticks") or ps.get("duration_ticks") or 0)
        sources_raw.append(
            {
                "source_id": sid,
                "transcript_version_id": tvid,
                "display_name": str(ps.get("display_name") or sid),
                "original_file": _sanitize_original_file(raw_path),
                "duration_sec": _ticks_to_sec(dur_ticks) if dur_ticks > 0 else 0.0,
            }
        )

    paragraphs_raw: List[Dict[str, Any]] = []
    for p in readable["paragraphs"]:
        sid = str(p["source_id"])
        tvid = str(p["transcript_version_id"])
        p_text = str(p["text"])
        refs = p.get("refs") or []
        segs: List[Dict[str, Any]] = []
        cursor = 0
        joined_parts: List[str] = []
        for idx, ref in enumerate(refs):
            seg_id = str(ref["segment_id"])
            rec = seg_text_map.get((sid, tvid, seg_id))
            if rec is None:
                raise ValueError(f"Segment {seg_id!r} missing from transcript-page for ({sid}, {tvid})")
            if idx:
                cursor += 1
            seg_txt = rec["text"]
            start_c = cursor
            end_c = cursor + len(seg_txt)
            cursor = end_c
            joined_parts.append(seg_txt)
            segs.append(
                {
                    "segment_id": seg_id,
                    "start_ticks": int(ref["start_ticks"]),
                    "end_ticks": int(ref["end_ticks"]),
                    "char_start": start_c,
                    "char_end": end_c,
                    "text": seg_txt,
                }
            )
        if "\n".join(joined_parts) != p_text:
            raise ValueError(
                f"Paragraph {p['paragraph_id']!r} text does not match effective_text join from transcript-page"
            )
        speaker = str(p.get("person_name") or p.get("local_speaker_id") or "未映射人物")
        paragraphs_raw.append(
            {
                "paragraph_id": str(p["paragraph_id"]),
                "display_number": str(p.get("display_number") or ""),
                "source_id": sid,
                "transcript_version_id": tvid,
                "source_display_name": str(p.get("source_display_name") or sid),
                "speaker": speaker,
                "local_speaker_id": str(p.get("local_speaker_id") or ""),
                "text": p_text,
                "start_ticks": int(p["start_ticks"]),
                "end_ticks": int(p["end_ticks"]),
                "segments": segs,
            }
        )

    base_meta: Dict[str, Any] = {
        "package_id": str((review_data or {}).get("package_id") or f"{proj.get('project_id') or 'project'}-transcripts"),
        "title": str((review_data or {}).get("title") or proj.get("name") or "全部同期声"),
        "version": str((review_data or {}).get("version") or "全部同期声"),
        "view_hash": str(readable["view_hash"]),
        "project_revision": int(readable["project_revision"]),
        "sources": sources_raw,
        "paragraphs": paragraphs_raw,
    }
    for k in ("run_id", "version_label", "draft_anchor_id"):
        if review_data and review_data.get(k) not in (None, ""):
            base_meta[k] = review_data[k]
    if draft is not None:
        # Authoritative draft identity ALWAYS comes from content-draft-read, never spoofed by mismatched review_data.
        base_meta["draft_id"] = str(draft["content_draft_id"])
        if not isinstance(draft.get("schema_version"), bool) and isinstance(draft.get("schema_version"), int):
            base_meta["draft_schema_version"] = int(draft["schema_version"])
        elif review_data and review_data.get("draft_schema_version") not in (None, ""):
            base_meta["draft_schema_version"] = review_data["draft_schema_version"]
        if computed_draft_hash:
            base_meta["draft_content_hash"] = computed_draft_hash
        elif review_data and review_data.get("draft_content_hash") not in (None, ""):
            base_meta["draft_content_hash"] = review_data["draft_content_hash"]
    elif review_data:
        for k in ("draft_id", "draft_schema_version", "draft_content_hash"):
            if review_data.get(k) not in (None, ""):
                base_meta[k] = review_data[k]

    return normalize_and_validate(base_meta, draft=draft, review_data=review_data)


def normalize_and_validate(
    raw: Dict[str, Any],
    *,
    draft: Optional[Dict[str, Any]] = None,
    review_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validate and normalize transcripts page payload using an explicit field allowlist."""
    if not isinstance(raw, dict):
        raise ValueError("Top-level transcripts payload must be a JSON object.")
    for req in ("package_id", "title", "sources", "paragraphs"):
        if req not in raw or raw[req] in (None, ""):
            raise ValueError(f"Missing required field: {req!r}")
    if not isinstance(raw["sources"], list) or not raw["sources"]:
        raise ValueError("'sources' must be a non-empty list.")
    if not isinstance(raw["paragraphs"], list):
        raise ValueError("'paragraphs' must be a list.")

    view_hash = str(raw.get("view_hash") or "").strip().lower()
    if view_hash and not SHA256_RE.fullmatch(view_hash):
        raise ValueError(f"Invalid view_hash (expected 64-hex sha256): {view_hash!r}")

    seg_intervals, seg_users, fallback_src_intervals = _build_draft_coverage_index(draft, review_data)

    sources_by_id: Dict[str, Dict[str, Any]] = {}
    ordered_sources: List[Dict[str, Any]] = []
    for s in raw["sources"]:
        if not isinstance(s, dict) or not s.get("source_id"):
            raise ValueError(f"Each source requires 'source_id': {s!r}")
        sid = str(s["source_id"]).strip()
        if sid in sources_by_id:
            raise ValueError(f"Duplicate source_id: {sid!r}")
        src_rec: Dict[str, Any] = {
            "source_id": sid,
            "transcript_version_id": str(s.get("transcript_version_id") or "").strip(),
            "display_name": str(s.get("display_name") or sid).strip(),
            "duration_sec": round(float(s.get("duration_sec") or 0.0), 3),
            "paragraph_count": 0,
            "adopted_count": 0,
            "partial_count": 0,
            "unadopted_count": 0,
            "adopted_pct": 0.0,
            "_total_ticks": 0,
            "_covered_ticks": 0,
            "_max_end_sec": 0.0,
        }
        sanitized_file = _sanitize_original_file(s.get("original_file") or s.get("filename"))
        if sanitized_file:
            src_rec["original_file"] = sanitized_file
        sources_by_id[sid] = src_rec
        ordered_sources.append(src_rec)

    clean_paragraphs: List[Dict[str, Any]] = []
    seen_pids = set()

    for idx, p in enumerate(raw["paragraphs"]):
        if not isinstance(p, dict):
            raise ValueError(f"Paragraph at index {idx} must be an object.")
        pid = str(p.get("paragraph_id") or "").strip()
        if not pid:
            raise ValueError(f"Paragraph at index {idx} is missing 'paragraph_id'.")
        if pid in seen_pids:
            raise ValueError(f"Duplicate paragraph_id: {pid!r}")
        seen_pids.add(pid)

        sid = str(p.get("source_id") or "").strip()
        if sid not in sources_by_id:
            raise ValueError(f"Paragraph {pid!r} references unknown source_id {sid!r}.")
        src_obj = sources_by_id[sid]
        tvid = str(p.get("transcript_version_id") or src_obj["transcript_version_id"] or "").strip()
        p_text = str(p.get("text") or "")

        raw_segs = p.get("segments")
        if not isinstance(raw_segs, list) or not raw_segs:
            raise ValueError(f"Paragraph {pid!r} must include non-empty 'segments'.")

        clean_segs: List[Dict[str, Any]] = []
        cursor = 0
        seg_statuses: List[str] = []
        used_by_map: Dict[str, Dict[str, Any]] = {}
        p_start_ticks: Optional[int] = None
        p_end_ticks: Optional[int] = None

        for s_idx, seg in enumerate(raw_segs):
            if not isinstance(seg, dict) or not seg.get("segment_id"):
                raise ValueError(f"Paragraph {pid!r} segment[{s_idx}] missing 'segment_id'.")
            seg_id = str(seg["segment_id"]).strip()
            if seg.get("start_ticks") is not None and seg.get("end_ticks") is not None:
                st = int(seg["start_ticks"])
                et = int(seg["end_ticks"])
            elif seg.get("start_sec") is not None and seg.get("end_sec") is not None:
                st = _sec_to_ticks(float(seg["start_sec"]))
                et = _sec_to_ticks(float(seg["end_sec"]))
            else:
                raise ValueError(f"Paragraph {pid!r} segment {seg_id!r} missing ticks/seconds bounds.")
            if st < 0 or et < st:
                raise ValueError(f"Paragraph {pid!r} segment {seg_id!r} has invalid bounds ({st}, {et}).")

            seg_txt = str(seg.get("text") or "")
            if seg.get("char_start") is not None and seg.get("char_end") is not None:
                c_start = int(seg["char_start"])
                c_end = int(seg["char_end"])
                if c_start < 0 or c_end < c_start or c_end > len(p_text):
                    raise ValueError(f"Paragraph {pid!r} segment {seg_id!r} char span out of bounds.")
                if seg_txt and p_text[c_start:c_end] != seg_txt:
                    raise ValueError(f"Paragraph {pid!r} segment {seg_id!r} char span text mismatch.")
                if not seg_txt:
                    seg_txt = p_text[c_start:c_end]
            else:
                if s_idx:
                    cursor += 1
                c_start = cursor
                c_end = cursor + len(seg_txt)
                cursor = c_end
                if p_text and (c_end > len(p_text) or p_text[c_start:c_end] != seg_txt):
                    raise ValueError(f"Paragraph {pid!r} segment {seg_id!r} derived char span mismatch.")

            # Exact adoption calculation aligned with Core _adoption_by_segment
            seg_dur = max(0, et - st)
            covered = 0
            key = (sid, tvid, seg_id)
            if seg_intervals:
                merged = seg_intervals.get(key) or []
                covered = _covered_ticks_in_range(merged, st, et)
                for u in seg_users.get(key) or []:
                    used_by_map[u["entryId"]] = u
            elif fallback_src_intervals.get(sid):
                # Fallback for --input mode without Core Draft
                fb_hits: List[Tuple[int, int]] = []
                for fa, fb, meta in fallback_src_intervals[sid]:
                    if fb > st and fa < et:
                        fb_hits.append((fa, fb))
                        used_by_map[meta["entryId"]] = meta
                merged_fb = _merge_intervals(fb_hits)
                covered = _covered_ticks_in_range(merged_fb, st, et)
                # Float millisecond rounding tolerance (~1ms = 120 ticks) ONLY in --input seconds mode
                if seg_dur > 0 and covered >= max(0, seg_dur - 120):
                    covered = seg_dur

            if seg_dur > 0 and covered >= seg_dur:
                seg_status = "adopted"
            elif covered > 0:
                seg_status = "partial"
            else:
                seg_status = "unadopted"
            seg_statuses.append(seg_status)

            src_obj["_total_ticks"] += seg_dur
            src_obj["_covered_ticks"] += min(covered, seg_dur)
            seg_end_sec = _ticks_to_sec(et)
            if seg_end_sec > src_obj["_max_end_sec"]:
                src_obj["_max_end_sec"] = seg_end_sec

            if p_start_ticks is None or st < p_start_ticks:
                p_start_ticks = st
            if p_end_ticks is None or et > p_end_ticks:
                p_end_ticks = et

            clean_segs.append(
                {
                    "segment_id": seg_id,
                    "start_ticks": st,
                    "end_ticks": et,
                    "start_sec": _ticks_to_sec(st),
                    "end_sec": seg_end_sec,
                    "char_start": c_start,
                    "char_end": c_end,
                    "text": seg_txt,
                    "adoption_status": seg_status,
                }
            )

        if not p_text:
            p_text = "\n".join(s["text"] for s in clean_segs)

        if seg_statuses and all(st == "adopted" for st in seg_statuses):
            p_status = "adopted"
            src_obj["adopted_count"] += 1
        elif all(st == "unadopted" for st in seg_statuses):
            p_status = "unadopted"
            src_obj["unadopted_count"] += 1
        else:
            p_status = "partial"
            src_obj["partial_count"] += 1
        src_obj["paragraph_count"] += 1

        st_final = int(p.get("start_ticks")) if p.get("start_ticks") is not None else int(p_start_ticks or 0)
        et_final = int(p.get("end_ticks")) if p.get("end_ticks") is not None else int(p_end_ticks or st_final)
        used_by_sorted = sorted(used_by_map.values(), key=lambda x: (int(x.get("no") or 0), x.get("entryId") or ""))

        clean_paragraphs.append(
            {
                "index": idx,
                "paragraph_id": pid,
                "display_number": str(p.get("display_number") or f"P{idx + 1:03d}"),
                "source_id": sid,
                "transcript_version_id": tvid,
                "source_display_name": str(p.get("source_display_name") or src_obj["display_name"]),
                "speaker": str(p.get("speaker") or p.get("person_name") or p.get("local_speaker_id") or "未映射人物"),
                "local_speaker_id": str(p.get("local_speaker_id") or ""),
                "text": p_text,
                "start_ticks": st_final,
                "end_ticks": et_final,
                "start_sec": _ticks_to_sec(st_final),
                "end_sec": _ticks_to_sec(et_final),
                "adoption_status": p_status,
                "used_by": used_by_sorted,
                "segments": clean_segs,
            }
        )

    clean_sources: List[Dict[str, Any]] = []
    for s in ordered_sources:
        tot = int(s.pop("_total_ticks"))
        cov = int(s.pop("_covered_ticks"))
        max_end = float(s.pop("_max_end_sec"))
        if s["duration_sec"] <= 0 and max_end > 0:
            s["duration_sec"] = round(max_end, 3)
        s["adopted_pct"] = round(100.0 * cov / tot, 1) if tot > 0 else 0.0
        clean_sources.append(s)

    out: Dict[str, Any] = {
        "page_kind": "transcripts",
        "package_id": str(raw["package_id"]).strip(),
        "title": str(raw["title"]).strip(),
        "version": str(raw.get("version") or "全部同期声").strip(),
        "sources": clean_sources,
        "paragraphs": clean_paragraphs,
    }
    if view_hash:
        out["view_hash"] = view_hash
    if raw.get("project_revision") is not None:
        out["project_revision"] = int(raw["project_revision"])

    for k in ("draft_id", "draft_schema_version", "draft_content_hash", "run_id", "version_label", "draft_anchor_id"):
        val = raw.get(k)
        if val not in (None, ""):
            if k == "draft_content_hash":
                h = str(val).strip().lower()
                if not SHA256_RE.fullmatch(h):
                    raise ValueError(f"Invalid draft_content_hash: {val!r}")
                out[k] = h
            elif k == "draft_schema_version":
                out[k] = int(val)
            else:
                out[k] = str(val).strip()

    vlabel = str(out.get("version_label") or "").strip()
    did = str(out.get("draft_id") or "").strip()
    if vlabel and did:
        out["version_badge"] = f"{vlabel} · {_short_draft_id(did)}"
    elif vlabel:
        out["version_badge"] = vlabel
    elif did:
        out["version_badge"] = _short_draft_id(did)

    return _scrub_sensitive_keys(out)


def render_html(data: Dict[str, Any], assets_dir: Path) -> str:
    tpl_path = assets_dir / "transcripts_template.html"
    css_path = assets_dir / "review_theme.css"
    js_path = assets_dir / "transcripts_app.js"
    for p in (tpl_path, css_path, js_path):
        if not p.is_file():
            raise FileNotFoundError(f"Required asset file missing: {p}")

    template = tpl_path.read_text(encoding="utf-8")
    css = css_path.read_text(encoding="utf-8")
    js = js_path.read_text(encoding="utf-8")
    data_json = _safe_inline_json(data)
    badge = f" ({data['version_badge']})" if data.get("version_badge") else ""
    page_title = html.escape(f"{data['title']} · 全部同期声{badge}")

    placeholders = {
        "__PAGE_TITLE__": page_title,
        "__STYLE_CSS__": css,
        "__DATA_JSON__": data_json,
        "__APP_JS__": js,
    }
    for marker in placeholders:
        if marker not in template:
            raise ValueError(f"Template {tpl_path} is missing required placeholder {marker}")
    pattern = re.compile("|".join(re.escape(marker) for marker in placeholders))
    return pattern.sub(lambda match: placeholders[match.group(0)], template)


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Render a standalone「全部同期声」companion HTML page for Roughcut / 台本."
    )
    parser.add_argument("--schema", action="store_true", help="Print example transcripts_data.json schema and exit")
    parser.add_argument("--project", default=None, help="Read-only Roughcut project directory")
    parser.add_argument("--content-draft-id", default=None, help="Optional exact ContentDraft ID to bind")
    parser.add_argument("--review-data", default=None, help="Optional review_data.json for package metadata & entry numbering")
    parser.add_argument("--input", "-i", default=None, help="Optional direct transcripts_data.json input (test/standalone mode)")
    parser.add_argument("--output", "-o", default=None, help="Path to output standalone transcripts HTML file")
    parser.add_argument("--cli", default=None, help="Optional explicit roughcut CLI binary path")
    parser.add_argument("--assets-dir", default=None, help="Optional custom assets directory")
    args = parser.parse_args(argv)

    if args.schema:
        print(json.dumps(SCHEMA_EXAMPLE, ensure_ascii=False, indent=2))
        return 0

    if not args.output:
        parser.error("--output is required unless --schema is specified.")
    if not args.project and not args.input:
        parser.error("Either --project or --input must be specified.")
    if args.project and args.input:
        parser.error("Specify only one of --project or --input.")

    try:
        out_path = Path(args.output).expanduser().resolve()
        assets_dir = (
            Path(args.assets_dir).expanduser().resolve()
            if args.assets_dir
            else Path(__file__).resolve().parent.parent / "assets"
        )
        review_data: Optional[Dict[str, Any]] = None
        if args.review_data:
            rd_path = Path(args.review_data).expanduser().resolve()
            review_data = json.loads(rd_path.read_text(encoding="utf-8"))

        if args.project:
            cli_cmd = _resolve_cli_cmd(args.cli)
            normalized = _assemble_from_project(
                Path(args.project).expanduser().resolve(),
                cli_cmd=cli_cmd,
                content_draft_id=args.content_draft_id,
                review_data=review_data,
            )
        else:
            in_path = Path(args.input).expanduser().resolve()
            raw = json.loads(in_path.read_text(encoding="utf-8"))
            if review_data:
                for k in ("package_id", "title", "version", "draft_id", "draft_schema_version", "draft_content_hash", "run_id", "version_label", "draft_anchor_id"):
                    if not raw.get(k) and review_data.get(k) not in (None, ""):
                        raw[k] = review_data[k]
            normalized = normalize_and_validate(raw, review_data=review_data)

        html_out = render_html(normalized, assets_dir)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp_path.write_text(html_out, encoding="utf-8")
        os.replace(str(tmp_path), str(out_path))

        size_bytes = out_path.stat().st_size
        adopted_cnt = sum(1 for p in normalized["paragraphs"] if p["adoption_status"] == "adopted")
        partial_cnt = sum(1 for p in normalized["paragraphs"] if p["adoption_status"] == "partial")
        unadopted_cnt = sum(1 for p in normalized["paragraphs"] if p["adoption_status"] == "unadopted")
        summary: Dict[str, Any] = {
            "ok": True,
            "output_html": str(out_path),
            "size_bytes": size_bytes,
            "size_warning": size_bytes > LARGE_HTML_WARN_BYTES,
            "package_id": normalized["package_id"],
            "draft_id": normalized.get("draft_id"),
            "draft_content_hash": normalized.get("draft_content_hash"),
            "version_label": normalized.get("version_label"),
            "version_badge": normalized.get("version_badge"),
            "view_hash": normalized.get("view_hash"),
            "source_count": len(normalized["sources"]),
            "paragraph_count": len(normalized["paragraphs"]),
            "adopted_count": adopted_cnt,
            "partial_count": partial_cnt,
            "unadopted_count": unadopted_cnt,
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
