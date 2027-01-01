#!/usr/bin/env python3
"""Assemble a self-contained interactive review HTML from a structured review_data.json.

Keeps layout (review_template.html), visual theme (review_theme.css), and
interaction logic (review_app.js) cleanly decoupled in ../assets/ so the UI
can later be restyled without touching this script or the annotation data contract.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit, urlunsplit

ALLOWED_ENTRY_TYPES = {"同期声", "画面", "字幕", "解说"}
ALLOWED_MODES = {"review", "reference"}
TICKS_PER_SECOND = 120_000
AV_MODE_CANONICAL = ("现场实拍", "有声气口", "画外音", "坐姿采访")
AV_MODE_ALIASES: Dict[str, str] = {
    "现场实拍": "现场实拍",
    "现场": "现场实拍",
    "live": "现场实拍",
    "live_action": "现场实拍",
    "live_sync": "现场实拍",
    "有声气口": "有声气口",
    "气口": "有声气口",
    "breath": "有声气口",
    "breathing": "有声气口",
    "ambient_breath": "有声气口",
    "画外音": "画外音",
    "vo": "画外音",
    "voiceover": "画外音",
    "over_broll": "画外音",
    "坐姿采访": "坐姿采访",
    "采访": "坐姿采访",
    "interview": "坐姿采访",
    "seated_interview": "坐姿采访",
}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
STAMP_SPLIT_RE = re.compile(r"\s*[–—-]\s*")

SCHEMA_EXAMPLE: Dict[str, Any] = {
    "package_id": "myproject-draft_001",
    "draft_id": "draft_001",
    "draft_schema_version": 2,
    "draft_content_hash": "0" * 64,
    "run_id": "wfr_example001",
    "version_label": "V1",
    "draft_anchor_id": "draft_001",
    "title": "《示例人物专题》",
    "version": "V1｜台本审阅版（独立终审通过）",
    "mode": "review",
    "target_range_seconds": [600, 660],
    "duration_status": "within_target",
    "exact_total_seconds": 625.4,
    "full_timeline_seconds": 648.0,
    "intro_summary": [
        "本版按已确认大纲编排，已完成动态现场画面感知与零历史独立终审。",
    ],
    "footer_notes": [
        "展示层发言人前缀与校字标注仅供审稿参考，不改动 Roughcut 底层原转录与剪点。",
    ],
    "sections": [
        {
            "id": "01",
            "title": "第一章｜开篇与人物出场",
            "desc": "用动态现场建立人物与环境，随后交代核心背景。",
        }
    ],
    "entries": [
        {
            "id": "S01-001",
            "chapter": "01",
            "subId": "1.1",
            "subTitle": "1.1 现场引子",
            "type": "画面",
            "avMode": "有声气口",
            "exactSeconds": 4.0,
            "text": "【L1 画面感知建议】副机位 B机-特写/C0011.MP4 00:03–00:07 推门入画 4 秒定场，保留自然推门声效气口。",
            "evidence": "现场感知报告 · 双机位核验",
        },
        {
            "id": "S01-002",
            "chapter": "01",
            "subId": "1.1",
            "subTitle": "1.1 现场引子",
            "type": "同期声",
            "avMode": "现场实拍",
            "draftBlockId": "blk_01_01",
            "source_id": "src_01",
            "original_file": "A机-广角/C0011.MP4",
            "turns": [
                {"speaker": "主人公", "text": "大家好，这里就是我每天工作的地方。"}
            ],
            "rawText": "大家好，这里就是我每天工作的地方。",
            "corrections": [],
            "audioCheck": False,
            "checkNote": "",
            "person": "主人公",
            "source": "01_现场介绍_主收声",
            "paragraph": "素材01 · seg_000010..seg_000012",
            "stamp": "00:12.40–00:18.20",
            "start_ticks": 1_488_000,
            "end_ticks": 2_184_000,
            "startSeconds": 12.4,
            "endSeconds": 18.2,
            "exactSeconds": 5.8,
            "audioSegments": [
                {
                    "start_ticks": 1_488_000,
                    "end_ticks": 2_184_000,
                    "startSeconds": 12.4,
                    "endSeconds": 18.2,
                    "text": "大家好，这里就是我每天工作的地方。",
                }
            ],
            "fullSourceText": "  [seg_000009 | 00:09.10–00:12.00 | 编导] 给我们介绍一下吧。\n▶ [seg_000010 | 00:12.40–00:18.20 | 主人公] 大家好，这里就是我每天工作的地方。",
        },
    ],
}


def _safe_inline_json(obj: Any) -> str:
    """Serialize RFC 8259-compliant JSON safely for embedding inside an HTML <script> block."""
    raw = json.dumps(obj, ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\u0021--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


INLINE_URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]]+", re.IGNORECASE)
REL_URL_QUERY_RE = re.compile(r"(?:[A-Za-z0-9_./:-]*)(?:\?|&#0*63;|&#x0*3f;)[^\s\"'<>()\[\]]+", re.IGNORECASE)
ENTITY_QUERY_PARAM_RE = re.compile(
    r"(\?|&#0*63;|&#x0*3f;|&amp;|&#0*38;|&#x0*26;|&)([\t\r\n]*[^=&#?\"' <>]+)=([^&#\"'\s<>]*)",
    re.IGNORECASE,
)
URL_CTRL_RE = re.compile(r"[\t\r\n]+")


def _unescape_html_twice(text: str) -> str:
    decoded = text
    for _ in range(2):
        nxt = html.unescape(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    return decoded


def _whatwg_normalize_url(text: str) -> str:
    """Normalize HTML entities and strip ASCII tabs/newlines per WHATWG URL §4.3."""
    decoded = _unescape_html_twice(text)
    return URL_CTRL_RE.sub("", decoded).strip(" \x00\x01\x02\x03\x04\x05\x06\x07\x08\x0b\x0c\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f")


def _strip_token_query_params(url: str) -> str:
    """Strip any 'token' query parameter (case-insensitive, percent-encoded, HTML-entity or WHATWG tab/newline) from a URL."""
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
    """Strip token query parameters from any URL or query string embedded inside arbitrary strings (including HTML entities & WHATWG tabs)."""
    if not text:
        return text
    whatwg = _whatwg_normalize_url(text)
    if ("?" not in whatwg and "&" not in whatwg) or "token" not in unquote(whatwg).lower():
        return text
    # Whole-string URL fast path (handles literal/entity tabs inside a standalone URL such as JSON keys or list URLs)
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
    """Recursively remove access_token / authorized_* keys and strip token= params from dict keys, values, lists, and strings."""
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
    """Sanitize original_file so no absolute path prefix or parent traversal leaks into offline HTML."""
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


def _parse_timecode_to_seconds(raw: str) -> Optional[float]:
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
    return round(sec, 3) if sec >= 0 else None


def _parse_stamp_range(stamp: Any) -> Optional[Tuple[float, float]]:
    text = str(stamp or "").strip()
    if not text:
        return None
    parts = STAMP_SPLIT_RE.split(text)
    if len(parts) != 2:
        return None
    start = _parse_timecode_to_seconds(parts[0])
    end = _parse_timecode_to_seconds(parts[1])
    if start is None or end is None or end < start:
        return None
    return start, end


def _ticks_to_seconds(ticks: int) -> float:
    return round(float(ticks) / float(TICKS_PER_SECOND), 3)


def _parse_ticks_pair(obj: Dict[str, Any], label: str) -> Optional[Tuple[int, int]]:
    """Parse exact integer Core ticks (start_ticks/end_ticks or startTicks/endTicks)."""
    raw_st_snake = obj.get("start_ticks")
    raw_st_camel = obj.get("startTicks")
    raw_et_snake = obj.get("end_ticks")
    raw_et_camel = obj.get("endTicks")

    if raw_st_snake is not None and raw_st_camel is not None and raw_st_snake != raw_st_camel:
        raise ValueError(f"{label}: conflicting 'start_ticks' and 'startTicks' values.")
    if raw_et_snake is not None and raw_et_camel is not None and raw_et_snake != raw_et_camel:
        raise ValueError(f"{label}: conflicting 'end_ticks' and 'endTicks' values.")

    raw_s = raw_st_snake if raw_st_snake is not None else raw_st_camel
    raw_e = raw_et_snake if raw_et_snake is not None else raw_et_camel
    if raw_s is None and raw_e is None:
        return None
    if raw_s is None or raw_e is None:
        raise ValueError(f"{label}: 'start_ticks' and 'end_ticks' must both be provided.")
    if isinstance(raw_s, bool) or not isinstance(raw_s, int) or isinstance(raw_e, bool) or not isinstance(raw_e, int):
        raise ValueError(f"{label}: 'start_ticks' and 'end_ticks' must be integers.")
    if raw_s < 0 or raw_e < raw_s:
        raise ValueError(f"{label}: invalid start_ticks/end_ticks range ({raw_s}, {raw_e}).")
    return raw_s, raw_e


def _normalize_continuous_ranges(
    raw_ranges: Any,
    ref_count: int,
    label: str,
) -> List[Dict[str, int]]:
    """Validate optional Core SourceExcerptBlock.continuous_ranges metadata."""
    if raw_ranges is None:
        return []
    if not isinstance(raw_ranges, list):
        raise ValueError(f"{label}: 'continuous_ranges' must be a list.")
    norm: List[Dict[str, int]] = []
    prev_end_idx = 0
    for idx, item in enumerate(raw_ranges):
        if not isinstance(item, dict):
            raise ValueError(f"{label}: continuous_ranges[{idx}] must be an object.")
        fr = item.get("first_ref")
        rc = item.get("ref_count")
        if (
            isinstance(fr, bool)
            or not isinstance(fr, int)
            or isinstance(rc, bool)
            or not isinstance(rc, int)
            or fr < prev_end_idx
            or rc < 2
            or (ref_count > 0 and fr + rc > ref_count)
        ):
            raise ValueError(f"{label}: continuous_ranges[{idx}] has invalid first_ref/ref_count.")
        ticks = _parse_ticks_pair(item, f"{label}: continuous_ranges[{idx}]")
        if ticks is None:
            raise ValueError(f"{label}: continuous_ranges[{idx}] requires start_ticks and end_ticks.")
        prev_end_idx = fr + rc
        norm.append(
            {
                "first_ref": fr,
                "ref_count": rc,
                "start_ticks": ticks[0],
                "end_ticks": ticks[1],
            }
        )
    return norm


def _single_continuous_cover(
    items: List[Dict[str, Any]],
    continuous_ranges: List[Dict[str, int]],
) -> bool:
    """Return True iff continuous_ranges explicitly merges all items into one Core playback group."""
    if len(continuous_ranges) != 1 or len(items) < 2:
        return False
    cr = continuous_ranges[0]
    if cr["first_ref"] != 0 or cr["ref_count"] != len(items):
        return False
    return cr["start_ticks"] == items[0]["start_ticks"] and cr["end_ticks"] == items[-1]["end_ticks"]


def _items_are_zero_gap_contiguous(items: List[Dict[str, Any]]) -> bool:
    """Return True iff consecutive tick-bearing items have no cut gap between them."""
    if len(items) <= 1:
        return bool(items)
    running_end = items[0]["end_ticks"]
    for nxt in items[1:]:
        if nxt["start_ticks"] < items[0]["start_ticks"]:
            return False
        if nxt["start_ticks"] > running_end:
            return False
        if nxt["end_ticks"] > running_end:
            running_end = nxt["end_ticks"]
    return True


def _refs_playback_duration_ticks(
    norm_refs: List[Dict[str, Any]],
    continuous_ranges: List[Dict[str, int]],
) -> int:
    """Compute exact Core playback duration ticks across playback_groups() without counting cut gaps."""
    total = 0
    cursor = 0
    for cr in continuous_ranges:
        for r in norm_refs[cursor : cr["first_ref"]]:
            total += max(0, r["end_ticks"] - r["start_ticks"])
        total += max(0, cr["end_ticks"] - cr["start_ticks"])
        cursor = cr["first_ref"] + cr["ref_count"]
    for r in norm_refs[cursor:]:
        total += max(0, r["end_ticks"] - r["start_ticks"])
    return total


def _normalize_av_mode(obj: Dict[str, Any], eid: str) -> Optional[str]:
    """Normalize optional entry audiovisual mode badge (avMode / av_mode) with zero-impact omission."""
    raw_camel = obj.get("avMode")
    raw_snake = obj.get("av_mode")
    if raw_camel is not None and not isinstance(raw_camel, str):
        raise ValueError(f"Entry {eid!r}: 'avMode' must be a string.")
    if raw_snake is not None and not isinstance(raw_snake, str):
        raise ValueError(f"Entry {eid!r}: 'av_mode' must be a string.")
    c_str = raw_camel.strip() if isinstance(raw_camel, str) else ""
    s_str = raw_snake.strip() if isinstance(raw_snake, str) else ""
    if c_str and s_str:
        c_norm = AV_MODE_ALIASES.get(c_str.lower(), AV_MODE_ALIASES.get(c_str, c_str))
        s_norm = AV_MODE_ALIASES.get(s_str.lower(), AV_MODE_ALIASES.get(s_str, s_str))
        if c_norm != s_norm:
            raise ValueError(f"Entry {eid!r}: conflicting 'avMode' ({c_str!r}) and 'av_mode' ({s_str!r}).")
    chosen = c_str or s_str
    if not chosen:
        return None
    return AV_MODE_ALIASES.get(chosen.lower(), AV_MODE_ALIASES.get(chosen, chosen))


def _short_draft_id(draft_id: str) -> str:
    text = str(draft_id or "").strip()
    if len(text) <= 14:
        return text
    return text[:12]


def _validate_roughcut_binding(data: Dict[str, Any], entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Enforce exact Core content_draft_ref (artifact_id, schema_version, content_hash) & block IDs."""
    draft_id = data.get("draft_id")
    if not isinstance(draft_id, str) or not draft_id.strip():
        raise ValueError("--require-roughcut-binding requires non-empty string 'draft_id'")
    draft_id = draft_id.strip()

    schema_ver = data.get("draft_schema_version")
    if not isinstance(schema_ver, int) or isinstance(schema_ver, bool) or schema_ver < 1:
        raise ValueError("--require-roughcut-binding requires positive integer 'draft_schema_version'")

    content_hash = data.get("draft_content_hash")
    if not isinstance(content_hash, str) or not SHA256_RE.fullmatch(content_hash.strip().lower()):
        raise ValueError("--require-roughcut-binding requires valid 64-hex sha256 'draft_content_hash'")
    content_hash = content_hash.strip().lower()

    run_id = data.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("--require-roughcut-binding requires non-empty string 'run_id'")

    version_label = data.get("version_label")
    if not isinstance(version_label, str) or not version_label.strip():
        raise ValueError("--require-roughcut-binding requires non-empty string 'version_label'")

    for e in entries:
        etype = e["type"]
        needs_block = etype == "同期声" or (etype == "解说" and e.get("maps_to_core_block", True) is not False)
        if needs_block:
            blk = e.get("draftBlockId")
            if not isinstance(blk, str) or not blk.strip():
                raise ValueError(
                    f"--require-roughcut-binding requires non-empty 'draftBlockId' on entry {e['id']!r} (type={etype!r})"
                )

    return {
        "artifact_id": draft_id,
        "schema_version": schema_ver,
        "content_hash": content_hash,
    }


def normalize_and_validate(
    data: Dict[str, Any],
    lan_url: Optional[str] = None,
    *,
    require_roughcut_binding: bool = False,
) -> Dict[str, Any]:
    """Validate review_data.json schema and derive missing chapter/subsection stats."""
    if not isinstance(data, dict):
        raise ValueError("Top-level review data must be a JSON object.")

    for req in ("package_id", "title", "version", "sections", "entries"):
        if req not in data or data[req] in (None, ""):
            raise ValueError(f"Missing required field: {req!r}")

    mode = data.get("mode", "review")
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Invalid mode {mode!r}; expected one of {sorted(ALLOWED_MODES)}")

    sections_raw = data["sections"]
    entries_raw = data["entries"]
    if not isinstance(sections_raw, list) or not sections_raw:
        raise ValueError("'sections' must be a non-empty list.")
    if not isinstance(entries_raw, list) or not entries_raw:
        raise ValueError("'entries' must be a non-empty list.")

    sections: List[Dict[str, Any]] = []
    sec_by_id: Dict[str, Dict[str, Any]] = {}
    for s in sections_raw:
        if not isinstance(s, dict) or not s.get("id") or not s.get("title"):
            raise ValueError(f"Each section requires 'id' and 'title': {s!r}")
        sid = str(s["id"])
        if sid in sec_by_id:
            raise ValueError(f"Duplicate section id: {sid!r}")
        sec_copy = dict(s)
        sec_copy["id"] = sid
        sec_copy.setdefault("desc", "")
        sec_copy["_calc_sec"] = 0.0
        sec_copy["_calc_count"] = 0
        sec_copy["_sub_order"] = []
        sec_copy["_sub_map"] = {}
        sections.append(sec_copy)
        sec_by_id[sid] = sec_copy

    entries: List[Dict[str, Any]] = []
    seen_entry_ids = set()
    derived_total_sec = 0.0

    for idx, e in enumerate(entries_raw):
        if not isinstance(e, dict):
            raise ValueError(f"Entry at index {idx} must be an object.")
        eid = str(e.get("id") or "").strip()
        if not eid:
            raise ValueError(f"Entry at index {idx} is missing 'id'.")
        if eid in seen_entry_ids:
            raise ValueError(f"Duplicate entry id: {eid!r}")
        seen_entry_ids.add(eid)

        chapter = str(e.get("chapter") or "").strip()
        if chapter not in sec_by_id:
            raise ValueError(f"Entry {eid!r} references unknown chapter {chapter!r}.")

        etype = str(e.get("type") or "").strip()
        if etype not in ALLOWED_ENTRY_TYPES:
            raise ValueError(
                f"Entry {eid!r} has invalid type {etype!r}; expected one of {sorted(ALLOWED_ENTRY_TYPES)}."
            )

        ecopy = dict(e)
        ecopy["id"] = eid
        ecopy["chapter"] = chapter
        ecopy["type"] = etype

        turns = ecopy.get("turns")
        if turns is not None:
            if not isinstance(turns, list):
                raise ValueError(f"Entry {eid!r}: 'turns' must be a list of {{speaker, text}}.")
            norm_turns = []
            speakers: List[str] = []
            for t in turns:
                if not isinstance(t, dict) or "speaker" not in t or "text" not in t:
                    raise ValueError(f"Entry {eid!r}: invalid turn item {t!r}")
                spk = str(t["speaker"]).strip()
                txt = str(t["text"])
                norm_turns.append({"speaker": spk, "text": txt})
                if spk and spk not in speakers:
                    speakers.append(spk)
            ecopy["turns"] = norm_turns
            if not ecopy.get("text"):
                ecopy["text"] = "\n".join(f"{t['speaker']}：{t['text']}" for t in norm_turns)
            if not ecopy.get("person") and speakers:
                ecopy["person"] = " / ".join(speakers)

        if "text" not in ecopy or ecopy["text"] is None:
            raise ValueError(f"Entry {eid!r} is missing 'text'.")
        ecopy["text"] = str(ecopy["text"])

        # Optional audiovisual mode badge (backward-compatible: omitted when absent/empty)
        av_mode = _normalize_av_mode(ecopy, eid)
        ecopy.pop("av_mode", None)
        if av_mode is not None:
            ecopy["avMode"] = av_mode
        else:
            ecopy.pop("avMode", None)

        # Optional audio/source metadata (all backward-compatible)
        if "source_id" in ecopy:
            raw_sid = ecopy.get("source_id")
            if raw_sid is None or str(raw_sid).strip() == "":
                ecopy.pop("source_id", None)
            else:
                ecopy["source_id"] = str(raw_sid).strip()

        if "original_file" in ecopy:
            sanitized_orig = _sanitize_original_file(ecopy.get("original_file"))
            if sanitized_orig is None:
                ecopy.pop("original_file", None)
            else:
                ecopy["original_file"] = sanitized_orig

        if "nonContiguousAudio" in ecopy:
            ecopy["nonContiguousAudio"] = bool(ecopy["nonContiguousAudio"])
        is_non_contiguous = bool(ecopy.get("nonContiguousAudio"))

        # Optional Core refs[] & continuous_ranges passthrough (strict Core playback_groups semantics)
        refs_ticks_range: Optional[Tuple[int, int]] = None
        refs_non_contiguous = False
        refs_duration_ticks: Optional[int] = None
        norm_continuous_ranges: List[Dict[str, int]] = []
        if "refs" in ecopy and ecopy["refs"] is not None:
            raw_refs = ecopy["refs"]
            if not isinstance(raw_refs, list):
                raise ValueError(f"Entry {eid!r}: 'refs' must be a list.")
            norm_refs: List[Dict[str, Any]] = []
            ref_sids: set[str] = set()
            all_refs_have_ticks = bool(raw_refs)
            monotonic_refs = True
            prev_ref_start = -1
            for r_idx, ref in enumerate(raw_refs):
                if not isinstance(ref, dict):
                    raise ValueError(f"Entry {eid!r}: refs[{r_idx}] must be an object.")
                rcopy = dict(ref)
                rticks = _parse_ticks_pair(rcopy, f"Entry {eid!r}: refs[{r_idx}]")
                rcopy.pop("startTicks", None)
                rcopy.pop("endTicks", None)
                if rticks is not None:
                    rcopy["start_ticks"], rcopy["end_ticks"] = rticks
                    if rticks[0] < prev_ref_start:
                        monotonic_refs = False
                    prev_ref_start = rticks[0]
                else:
                    all_refs_have_ticks = False
                rsid = str(rcopy.get("source_id") or "").strip()
                if rsid:
                    ref_sids.add(rsid)
                norm_refs.append(rcopy)
            ecopy["refs"] = norm_refs
            if "continuous_ranges" in ecopy and ecopy["continuous_ranges"] is not None:
                norm_continuous_ranges = _normalize_continuous_ranges(
                    ecopy["continuous_ranges"], len(norm_refs), f"Entry {eid!r}"
                )
                ecopy["continuous_ranges"] = norm_continuous_ranges
            if all_refs_have_ticks:
                refs_duration_ticks = _refs_playback_duration_ticks(norm_refs, norm_continuous_ranges)
                single_group = (
                    monotonic_refs
                    and len(ref_sids) <= 1
                    and (
                        len(norm_refs) == 1
                        or _single_continuous_cover(norm_refs, norm_continuous_ranges)
                        or (not norm_continuous_ranges and _items_are_zero_gap_contiguous(norm_refs))
                    )
                )
                if single_group and not is_non_contiguous:
                    max_ref_end = max(r["end_ticks"] for r in norm_refs)
                    if max_ref_end >= norm_refs[0]["start_ticks"]:
                        refs_ticks_range = (norm_refs[0]["start_ticks"], max_ref_end)
                elif len(norm_refs) > 1 or len(ref_sids) > 1:
                    # Multi-ref card whose refs form 2+ Core playback groups: NEVER collapse gaps into one slice!
                    refs_non_contiguous = True
                    is_non_contiguous = True
                    ecopy["nonContiguousAudio"] = True
        elif "continuous_ranges" in ecopy and ecopy["continuous_ranges"] is not None:
            norm_continuous_ranges = _normalize_continuous_ranges(
                ecopy["continuous_ranges"], 0, f"Entry {eid!r}"
            )
            ecopy["continuous_ranges"] = norm_continuous_ranges

        # Normalize audioSegments first so word/segment-level ticks can propagate cleanly
        aseg_ticks_range: Optional[Tuple[int, int]] = None
        aseg_non_contiguous = False
        if "audioSegments" in ecopy and ecopy["audioSegments"] is not None:
            raw_segs = ecopy["audioSegments"]
            if not isinstance(raw_segs, list):
                raise ValueError(f"Entry {eid!r}: 'audioSegments' must be a list.")
            norm_segs: List[Dict[str, Any]] = []
            prev_start = -1.0
            prev_ticks_start: Optional[int] = None
            all_segs_have_ticks = bool(raw_segs)
            for seg_idx, seg in enumerate(raw_segs):
                if not isinstance(seg, dict):
                    raise ValueError(f"Entry {eid!r}: audioSegments[{seg_idx}] must be an object.")
                seg_ticks = _parse_ticks_pair(seg, f"Entry {eid!r}: audioSegments[{seg_idx}]")
                if seg_ticks is not None:
                    st_t, et_t = seg_ticks
                    ss = _ticks_to_seconds(st_t)
                    se = _ticks_to_seconds(et_t)
                    if prev_ticks_start is not None:
                        if st_t < prev_ticks_start:
                            raise ValueError(
                                f"Entry {eid!r}: audioSegments must be ordered by non-decreasing start_ticks."
                            )
                    elif ss < prev_start:
                        raise ValueError(
                            f"Entry {eid!r}: audioSegments must be ordered by non-decreasing startSeconds."
                        )
                    prev_ticks_start = st_t
                    prev_start = ss
                    seg_rec: Dict[str, Any] = {
                        "start_ticks": st_t,
                        "end_ticks": et_t,
                        "startSeconds": ss,
                        "endSeconds": se,
                    }
                else:
                    all_segs_have_ticks = False
                    if seg.get("startSeconds") is None or seg.get("endSeconds") is None:
                        raise ValueError(
                            f"Entry {eid!r}: audioSegments[{seg_idx}] requires start_ticks/end_ticks or startSeconds/endSeconds."
                        )
                    ss = float(seg["startSeconds"])
                    se = float(seg["endSeconds"])
                    if ss < 0 or se < ss:
                        raise ValueError(
                            f"Entry {eid!r}: audioSegments[{seg_idx}] has invalid range ({ss}, {se})."
                        )
                    if ss < prev_start:
                        raise ValueError(
                            f"Entry {eid!r}: audioSegments must be ordered by non-decreasing startSeconds."
                        )
                    prev_ticks_start = None
                    prev_start = ss
                    seg_rec = {
                        "startSeconds": round(ss, 3),
                        "endSeconds": round(se, 3),
                    }
                if seg.get("segment_id") is not None and str(seg.get("segment_id")).strip():
                    seg_rec["segment_id"] = str(seg["segment_id"]).strip()
                if seg.get("text") is not None:
                    seg_rec["text"] = str(seg["text"])
                norm_segs.append(seg_rec)
            ecopy["audioSegments"] = norm_segs
            if all_segs_have_ticks and not is_non_contiguous:
                single_seg_group = (
                    len(norm_segs) == 1
                    or _single_continuous_cover(norm_segs, norm_continuous_ranges)
                    or (not norm_continuous_ranges and _items_are_zero_gap_contiguous(norm_segs))
                )
                if single_seg_group:
                    max_seg_end = max(s["end_ticks"] for s in norm_segs)
                    if max_seg_end >= norm_segs[0]["start_ticks"]:
                        aseg_ticks_range = (norm_segs[0]["start_ticks"], max_seg_end)
                elif len(norm_segs) > 1:
                    aseg_non_contiguous = True

        # Resolve entry-level playback bounds (authoritative Core ticks > contiguous refs ticks > contiguous audioSegments ticks > startSeconds/endSeconds > stamp)
        entry_ticks = _parse_ticks_pair(ecopy, f"Entry {eid!r}")
        ecopy.pop("startTicks", None)
        ecopy.pop("endTicks", None)
        has_start = ecopy.get("startSeconds") is not None
        has_end = ecopy.get("endSeconds") is not None
        if refs_non_contiguous:
            # Multi-group refs[] card: keep nonContiguousAudio=True and never fabricate a single collapsed tick slice
            ecopy.pop("start_ticks", None)
            ecopy.pop("end_ticks", None)
        elif entry_ticks is not None:
            ecopy["start_ticks"], ecopy["end_ticks"] = entry_ticks
            ecopy["startSeconds"] = _ticks_to_seconds(entry_ticks[0])
            ecopy["endSeconds"] = _ticks_to_seconds(entry_ticks[1])
        elif refs_ticks_range is not None:
            ecopy["start_ticks"], ecopy["end_ticks"] = refs_ticks_range
            ecopy["startSeconds"] = _ticks_to_seconds(refs_ticks_range[0])
            ecopy["endSeconds"] = _ticks_to_seconds(refs_ticks_range[1])
        elif aseg_ticks_range is not None:
            ecopy["start_ticks"], ecopy["end_ticks"] = aseg_ticks_range
            ecopy["startSeconds"] = _ticks_to_seconds(aseg_ticks_range[0])
            ecopy["endSeconds"] = _ticks_to_seconds(aseg_ticks_range[1])
        elif aseg_non_contiguous:
            # Tick-bearing audioSegments with an unmerged cut gap: refuse to synthesize a single slice
            ecopy["nonContiguousAudio"] = True
        elif has_start or has_end:
            if not (has_start and has_end):
                raise ValueError(f"Entry {eid!r}: 'startSeconds' and 'endSeconds' must both be provided.")
            s_val = float(ecopy["startSeconds"])
            e_val = float(ecopy["endSeconds"])
            if s_val < 0 or e_val < s_val:
                raise ValueError(
                    f"Entry {eid!r}: invalid startSeconds/endSeconds range ({s_val}, {e_val})."
                )
            ecopy["startSeconds"] = round(s_val, 3)
            ecopy["endSeconds"] = round(e_val, 3)
        elif ecopy.get("stamp"):
            derived_range = _parse_stamp_range(ecopy.get("stamp"))
            if derived_range is not None:
                ecopy["startSeconds"], ecopy["endSeconds"] = derived_range

        dur = ecopy.get("exactSeconds")
        if dur is not None:
            dur = float(dur)
            if dur < 0:
                raise ValueError(f"Entry {eid!r} has negative exactSeconds: {dur}")
            ecopy["exactSeconds"] = round(dur, 2)
        elif etype in ("同期声", "解说") and refs_duration_ticks is not None and refs_duration_ticks > 0:
            ecopy["exactSeconds"] = round(float(refs_duration_ticks) / float(TICKS_PER_SECOND), 2)
        elif (
            etype in ("同期声", "解说")
            and ecopy.get("start_ticks") is not None
            and ecopy.get("end_ticks") is not None
            and ecopy["end_ticks"] > ecopy["start_ticks"]
        ):
            ecopy["exactSeconds"] = round(
                float(ecopy["end_ticks"] - ecopy["start_ticks"]) / float(TICKS_PER_SECOND), 2
            )
        elif etype == "同期声":
            ecopy["exactSeconds"] = 0.0

        sec_obj = sec_by_id[chapter]
        if etype in ("同期声", "解说"):
            d_val = float(ecopy.get("exactSeconds") or 0.0)
            sec_obj["_calc_sec"] += d_val
            sec_obj["_calc_count"] += 1
            derived_total_sec += d_val

        sub_id = ecopy.get("subId")
        if sub_id:
            sub_id = str(sub_id)
            ecopy["subId"] = sub_id
            sub_title = str(ecopy.get("subTitle") or sub_id)
            ecopy["subTitle"] = sub_title
            if sub_id not in sec_obj["_sub_map"]:
                sub_rec = {"id": sub_id, "title": sub_title, "exactSeconds": 0.0, "count": 0}
                sec_obj["_sub_map"][sub_id] = sub_rec
                sec_obj["_sub_order"].append(sub_rec)
            if etype in ("同期声", "解说"):
                sec_obj["_sub_map"][sub_id]["exactSeconds"] += float(ecopy.get("exactSeconds") or 0.0)
                sec_obj["_sub_map"][sub_id]["count"] += 1

        entries.append(ecopy)

    clean_sections: List[Dict[str, Any]] = []
    for s in sections:
        if s.get("exactSeconds") is None:
            s["exactSeconds"] = round(s["_calc_sec"], 2)
        else:
            s["exactSeconds"] = round(float(s["exactSeconds"]), 2)
        if s.get("excerptCount") is None:
            s["excerptCount"] = s["_calc_count"]
        if not s.get("subSections") and s["_sub_order"]:
            for ss in s["_sub_order"]:
                ss["exactSeconds"] = round(ss["exactSeconds"], 2)
            s["subSections"] = s["_sub_order"]
        for k in ("_calc_sec", "_calc_count", "_sub_order", "_sub_map"):
            s.pop(k, None)
        clean_sections.append(s)

    out = dict(data)
    out["mode"] = mode
    out["sections"] = clean_sections
    out["entries"] = entries
    if out.get("exact_total_seconds") is None:
        out["exact_total_seconds"] = round(derived_total_sec, 2)
    else:
        out["exact_total_seconds"] = round(float(out["exact_total_seconds"]), 2)
    if out.get("full_timeline_seconds") is not None:
        raw_ft = out["full_timeline_seconds"]
        if isinstance(raw_ft, bool):
            raise ValueError("'full_timeline_seconds' must be a non-negative number.")
        ft_val = float(raw_ft)
        if ft_val < 0:
            raise ValueError(f"'full_timeline_seconds' cannot be negative: {ft_val}")
        out["full_timeline_seconds"] = round(ft_val, 2)

    if require_roughcut_binding:
        ref = _validate_roughcut_binding(out, entries)
        out["draft_id"] = ref["artifact_id"]
        out["draft_schema_version"] = ref["schema_version"]
        out["draft_content_hash"] = ref["content_hash"]
        out["content_draft_ref"] = ref
    elif (
        isinstance(out.get("draft_id"), str)
        and out["draft_id"].strip()
        and isinstance(out.get("draft_schema_version"), int)
        and not isinstance(out.get("draft_schema_version"), bool)
        and out["draft_schema_version"] >= 1
        and isinstance(out.get("draft_content_hash"), str)
        and SHA256_RE.fullmatch(out["draft_content_hash"].strip().lower())
    ):
        out["draft_content_hash"] = out["draft_content_hash"].strip().lower()
        out["content_draft_ref"] = {
            "artifact_id": out["draft_id"].strip(),
            "schema_version": out["draft_schema_version"],
            "content_hash": out["draft_content_hash"],
        }

    # Build prominent version_badge (e.g., "V2 · draft_7223f4") for header display.
    vlabel = str(out.get("version_label") or "").strip()
    did = str(out.get("draft_id") or "").strip()
    if vlabel and did:
        out["version_badge"] = f"{vlabel} · {_short_draft_id(did)}"
    elif vlabel:
        out["version_badge"] = vlabel
    elif did:
        out["version_badge"] = _short_draft_id(did)

    if lan_url:
        cleaned_lan = _strip_token_query_params(lan_url)
        if cleaned_lan:
            out["lan_url"] = cleaned_lan

    out = _scrub_sensitive_keys(out)
    return out


def render_html(data: Dict[str, Any], assets_dir: Path) -> str:
    tpl_path = assets_dir / "review_template.html"
    css_path = assets_dir / "review_theme.css"
    js_path = assets_dir / "review_app.js"
    for p in (tpl_path, css_path, js_path):
        if not p.is_file():
            raise FileNotFoundError(f"Required asset file missing: {p}")

    template = tpl_path.read_text(encoding="utf-8")
    css = css_path.read_text(encoding="utf-8")
    js = js_path.read_text(encoding="utf-8")
    data_json = _safe_inline_json(data)
    badge = f" ({data['version_badge']})" if data.get("version_badge") else ""
    page_title = html.escape(f"{data['title']} · {data['version']}{badge}")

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


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="strict")
            except Exception:
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Render a standalone interactive review HTML from review_data.json."
    )
    parser.add_argument("--schema", action="store_true", help="Print example review_data.json schema and exit")
    parser.add_argument("--input", "-i", help="Path to input review_data.json")
    parser.add_argument("--output", "-o", help="Path to output standalone HTML file")
    parser.add_argument(
        "--assets-dir",
        default=None,
        help="Optional custom assets directory (defaults to ../assets relative to this script)",
    )
    parser.add_argument(
        "--lan-url",
        default=None,
        help="Optional LAN URL hint (ONLY pass when explicitly deploying with serve_review.py --lan)",
    )
    parser.add_argument(
        "--require-roughcut-binding",
        action="store_true",
        help="Require exact Roughcut content_draft_ref (draft_id, draft_schema_version, draft_content_hash), run_id, version_label, and draftBlockId on voice/narration entries",
    )
    args = parser.parse_args(argv)

    if args.schema:
        print(json.dumps(SCHEMA_EXAMPLE, ensure_ascii=False, indent=2))
        return 0

    if not args.input or not args.output:
        parser.error("--input and --output are required unless --schema is specified.")

    try:
        in_path = Path(args.input).expanduser().resolve()
        out_path = Path(args.output).expanduser().resolve()
        assets_dir = (
            Path(args.assets_dir).expanduser().resolve()
            if args.assets_dir
            else Path(__file__).resolve().parent.parent / "assets"
        )

        raw = json.loads(in_path.read_text(encoding="utf-8"))
        normalized = normalize_and_validate(
            raw,
            lan_url=args.lan_url,
            require_roughcut_binding=args.require_roughcut_binding,
        )
        html_out = render_html(normalized, assets_dir)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp_path.write_text(html_out, encoding="utf-8")
        os.replace(str(tmp_path), str(out_path))

        voice_count = sum(1 for e in normalized["entries"] if e["type"] == "同期声")
        av_mode_counts: Dict[str, int] = {}
        for e in normalized["entries"]:
            avm = e.get("avMode")
            if avm:
                av_mode_counts[avm] = av_mode_counts.get(avm, 0) + 1
        summary: Dict[str, Any] = {
            "ok": True,
            "output_html": str(out_path),
            "size_bytes": out_path.stat().st_size,
            "package_id": normalized["package_id"],
            "draft_id": normalized.get("draft_id"),
            "draft_schema_version": normalized.get("draft_schema_version"),
            "draft_content_hash": normalized.get("draft_content_hash"),
            "content_draft_ref": normalized.get("content_draft_ref"),
            "run_id": normalized.get("run_id"),
            "version_label": normalized.get("version_label"),
            "draft_anchor_id": normalized.get("draft_anchor_id"),
            "version_badge": normalized.get("version_badge"),
            "mode": normalized["mode"],
            "section_count": len(normalized["sections"]),
            "entry_count": len(normalized["entries"]),
            "voice_count": voice_count,
            "exact_total_seconds": normalized["exact_total_seconds"],
        }
        if av_mode_counts:
            summary["av_mode_counts"] = av_mode_counts
        if normalized.get("full_timeline_seconds") is not None:
            summary["full_timeline_seconds"] = normalized["full_timeline_seconds"]
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
