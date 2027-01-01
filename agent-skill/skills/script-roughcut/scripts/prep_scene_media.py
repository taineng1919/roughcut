#!/usr/bin/env python3
"""Read-only FFmpeg helper for script-roughcut Step 1 (Scene Visual Perception).

Provides two subcommands:
  - clip:       L1 native A/V perception — cuts compact 480p preview MP4 clip(s)
                from main (and optional synced aux) source media.
  - storyboard: L2 image-vision fallback — extracts evenly spaced frames with
                burned source timecodes into PNG contact sheets + silencedetect report.

Safety contract:
  - Strictly read-only on all input media files.
  - Rejects symlinks in --out-dir or its existing ancestor chain.
  - Refuses to write inside a Roughcut Project directory or any input media's parent dir.
  - Always creates a brand-new exclusive run subdirectory (run_<YYYYMMDD_HHMMSS>_<rand8>)
    via atomic os.mkdir, runs FFmpeg with -n (no-clobber), and writes metadata files with
    exclusive creation mode "x".
  - Intended ONLY for visual scene inspection, never for Roughcut proxy or final render.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROUGHCUT_RUNTIME_JSON = Path.home() / ".roughcut" / "runtime.json"
DEFAULT_MAX_DURATION_SEC = 240.0

SILENCE_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
SILENCE_END_RE = re.compile(
    r"silence_end:\s*(-?\d+(?:\.\d+)?)\s*\|\s*silence_duration:\s*(-?\d+(?:\.\d+)?)"
)

FONT_CANDIDATES = [
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Supplemental/Courier New.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    "C:/Windows/Fonts/consola.ttf",
]

DARWIN_SYSTEM_SYMLINKS = {Path("/var"), Path("/tmp"), Path("/etc")}


def parse_time_to_seconds(value: str) -> float:
    """Parse seconds ('45.5') or timecode ('MM:SS', 'HH:MM:SS.ms') into float seconds."""
    text = str(value).strip()
    if not text:
        raise ValueError("Empty time value")
    if ":" not in text:
        sec = float(text)
    else:
        parts = text.split(":")
        if len(parts) == 2:
            m, s = parts
            sec = int(m) * 60 + float(s)
        elif len(parts) == 3:
            h, m, s = parts
            sec = int(h) * 3600 + int(m) * 60 + float(s)
        else:
            raise ValueError(f"Unsupported timecode format: {value!r}")
    if sec < 0:
        raise ValueError(f"Time cannot be negative: {value!r}")
    return sec


def fmt_tc(seconds: float) -> str:
    """Format seconds as MM:SS.d or HH:MM:SS.d."""
    sec = max(0.0, float(seconds))
    h = int(sec // 3600)
    rem = sec - h * 3600
    m = int(rem // 60)
    s = rem - m * 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:04.1f}"
    return f"{m:02d}:{s:04.1f}"


def find_binary(name: str, explicit: Optional[str] = None) -> str:
    """Locate ffmpeg/ffprobe: explicit flag -> env -> Roughcut runtime.json -> PATH."""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
        raise FileNotFoundError(f"Explicit {name} binary not executable: {explicit}")

    env_val = os.environ.get(f"ROUGHCUT_{name.upper()}")
    if env_val:
        p = Path(env_val).expanduser()
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)

    if ROUGHCUT_RUNTIME_JSON.is_file():
        try:
            rt = json.loads(ROUGHCUT_RUNTIME_JSON.read_text(encoding="utf-8"))
            cmd = (rt.get(name) or {}).get("command")
            if cmd and Path(cmd).is_file() and os.access(cmd, os.X_OK):
                return str(cmd)
        except Exception:
            pass

    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(
        f"Unable to locate executable '{name}'. Pass --{name} or ensure it is on PATH."
    )


def _is_roughcut_project_dir(directory: Path) -> bool:
    """Heuristic check for a Roughcut project folder to enforce read-only isolation."""
    if (directory / ".roughcut-project.lock").exists():
        return True
    proj_json = directory / "project.json"
    if proj_json.is_file():
        markers = ("transcripts", "edits", "workflow", "drafts", "content-drafts", "proposals")
        if any((directory / m).exists() for m in markers):
            return True
    return False


def _reject_symlink_chain(raw_path: Path, *, role: str = "output path") -> None:
    """Reject any symlink on raw_path or any existing ancestor component."""
    expanded = raw_path.expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    # Build prefix chain from anchor downward without resolving symlinks.
    parts = expanded.parts
    if not parts:
        return
    cursor = Path(parts[0])
    for seg in parts[1:]:
        cursor = cursor / seg
        if cursor.is_symlink():
            if sys.platform == "darwin" and cursor in DARWIN_SYSTEM_SYMLINKS:
                continue
            raise ValueError(
                f"Refusing to access {role} through symlink path component ({cursor}). "
                "Pass a real non-symlink path."
            )


def _assert_inside_run_dir(run_dir: Path, artifact_path: Path) -> None:
    run_resolved = run_dir.resolve()
    if artifact_path.is_symlink():
        raise ValueError(f"Output artifact unexpectedly became a symlink: {artifact_path}")
    resolved = artifact_path.resolve()
    try:
        resolved.relative_to(run_resolved)
    except ValueError as exc:
        raise ValueError(
            f"Output artifact {resolved} escaped exclusive run directory {run_resolved}"
        ) from exc


def validate_and_create_run_dir(out_dir: Path, input_paths: Sequence[Path]) -> Path:
    """Validate --out-dir isolation and atomically mkdir a fresh exclusive run subdir."""
    _reject_symlink_chain(out_dir, role="output directory")
    for inp in input_paths:
        _reject_symlink_chain(inp, role="input media")
    resolved_out = out_dir.expanduser().resolve()
    home_resolved = Path.home().resolve()

    cur = resolved_out
    while True:
        if _is_roughcut_project_dir(cur):
            raise ValueError(
                f"Refusing to write inside Roughcut project directory ({cur}). "
                "Use an external temporary/scratch directory for scene perception artifacts."
            )
        if cur == cur.parent or cur == home_resolved:
            break
        cur = cur.parent

    for inp in input_paths:
        inp_dir = inp.expanduser().resolve().parent
        if resolved_out == inp_dir or inp_dir in resolved_out.parents:
            raise ValueError(
                f"Refusing to write inside source media directory ({inp_dir}). "
                "Use a separate temporary/scratch output directory outside source folders."
            )

    resolved_out.mkdir(parents=True, exist_ok=True)
    # Re-check after mkdir in case of race or pre-existing symlink.
    if out_dir.expanduser().is_symlink():
        raise ValueError(f"Refusing to write to symlink output directory: {out_dir}")

    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    for _ in range(16):
        run_name = f"run_{ts}_{secrets.token_hex(4)}"
        candidate = resolved_out / run_name
        try:
            os.mkdir(candidate)
            return candidate.resolve()
        except FileExistsError:
            continue
    raise RuntimeError("Failed to create an exclusive run subdirectory after repeated attempts")


def _write_text_exclusive(path: Path, run_dir: Path, content: str) -> None:
    with open(path, "x", encoding="utf-8") as handle:
        handle.write(content)
    _assert_inside_run_dir(run_dir, path)


def probe_media(ffprobe: str, path: Path) -> Dict[str, Any]:
    """Read technical stream metadata via ffprobe."""
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {res.stderr.strip()}")

    data = json.loads(res.stdout)
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = float(fmt.get("duration") or (v_stream or {}).get("duration") or 0.0)
    fps = None
    if v_stream and v_stream.get("avg_frame_rate") not in (None, "0/0"):
        try:
            num, den = str(v_stream["avg_frame_rate"]).split("/")
            fps = round(float(num) / float(den), 3) if float(den) != 0 else None
        except Exception:
            fps = None

    return {
        "path": str(path),
        "size_bytes": path.stat().st_size,
        "duration_seconds": round(duration, 3),
        "has_video": v_stream is not None,
        "has_audio": a_stream is not None,
        "width": int(v_stream["width"]) if v_stream and v_stream.get("width") else None,
        "height": int(v_stream["height"]) if v_stream and v_stream.get("height") else None,
        "fps": fps,
    }


def has_drawtext_filter(ffmpeg: str) -> bool:
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-filters"],
        capture_output=True,
        text=True,
        check=False,
    )
    return " drawtext " in res.stdout


def pick_font_file() -> Optional[str]:
    for cand in FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand
    return None


def _escape_drawtext_path(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _sanitize_label(label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", label.strip())
    return cleaned.strip("_") or "scene"


def detect_silence(
    ffmpeg: str,
    src: Path,
    start_sec: float,
    duration_sec: float,
    noise_db: str = "-35dB",
    min_dur: float = 1.2,
) -> List[Dict[str, Any]]:
    """Run ffmpeg silencedetect on [start_sec, start_sec + duration_sec] and shift to source time."""
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-ss",
        f"{start_sec:.3f}",
        "-i",
        str(src),
        "-t",
        f"{duration_sec:.3f}",
        "-vn",
        "-af",
        f"silencedetect=noise={noise_db}:d={min_dur:.2f}",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    intervals: List[Dict[str, Any]] = []
    cur_start: Optional[float] = None
    for line in res.stderr.splitlines():
        ms = SILENCE_START_RE.search(line)
        if ms:
            cur_start = max(0.0, float(ms.group(1)))
            continue
        me = SILENCE_END_RE.search(line)
        if me:
            rel_end = max(0.0, float(me.group(1)))
            dur = max(0.0, float(me.group(2)))
            rel_start = cur_start if cur_start is not None else max(0.0, rel_end - dur)
            intervals.append(
                {
                    "source_start_seconds": round(start_sec + rel_start, 2),
                    "source_end_seconds": round(start_sec + rel_end, 2),
                    "source_range": f"{fmt_tc(start_sec + rel_start)}-{fmt_tc(start_sec + rel_end)}",
                    "duration_seconds": round(dur, 2),
                }
            )
            cur_start = None
    if cur_start is not None and cur_start < duration_sec:
        dur = duration_sec - cur_start
        if dur >= min_dur:
            intervals.append(
                {
                    "source_start_seconds": round(start_sec + cur_start, 2),
                    "source_end_seconds": round(start_sec + duration_sec, 2),
                    "source_range": f"{fmt_tc(start_sec + cur_start)}-{fmt_tc(start_sec + duration_sec)}",
                    "duration_seconds": round(dur, 2),
                }
            )
    return intervals


def _encode_preview_clip(
    ffmpeg: str,
    ffprobe: str,
    src: Path,
    run_dir: Path,
    out_mp4: Path,
    start_sec: float,
    duration_sec: float,
    height: int,
    crf: int,
    burn_tc: bool,
) -> Dict[str, Any]:
    meta = probe_media(ffprobe, src)
    if not meta["has_video"]:
        raise ValueError(f"Input file has no video stream: {src}")

    effective_dur = duration_sec
    if meta["duration_seconds"] > 0 and start_sec < meta["duration_seconds"]:
        effective_dur = min(duration_sec, max(0.1, meta["duration_seconds"] - start_sec))
    elif meta["duration_seconds"] > 0 and start_sec >= meta["duration_seconds"]:
        raise ValueError(
            f"Start time {start_sec}s exceeds source duration {meta['duration_seconds']}s for {src.name}"
        )

    vf_parts = [f"scale=-2:{height}:flags=lanczos"]
    tc_burned = False
    if burn_tc and has_drawtext_filter(ffmpeg):
        font = pick_font_file()
        font_opt = f"fontfile='{_escape_drawtext_path(font)}':" if font else ""
        vf_parts.append(
            f"drawtext={font_opt}text='%{{pts\\:hms\\:{start_sec:.3f}}}':"
            "x=10:y=h-th-10:fontsize=18:fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=4"
        )
        tc_burned = True

    cmd = [
        ffmpeg,
        "-n",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start_sec:.3f}",
        "-i",
        str(src),
        "-t",
        f"{effective_dur:.3f}",
        "-vf",
        ",".join(vf_parts),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
    ]
    if meta["has_audio"]:
        cmd.extend(["-c:a", "aac", "-b:a", "96k", "-ac", "1"])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(out_mp4)])

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg clip failed for {src}: {res.stderr.strip()}")
    _assert_inside_run_dir(run_dir, out_mp4)

    return {
        "source": meta,
        "output_path": str(out_mp4),
        "output_size_bytes": out_mp4.stat().st_size,
        "clip_start_seconds": round(start_sec, 3),
        "clip_duration_seconds": round(effective_dur, 3),
        "clip_range": f"{fmt_tc(start_sec)}-{fmt_tc(start_sec + effective_dur)}",
        "height": height,
        "timecode_burned": tc_burned,
    }


def cmd_clip(args: argparse.Namespace) -> int:
    raw_main = Path(args.main)
    _reject_symlink_chain(raw_main, role="input media")
    main_path = raw_main.expanduser().resolve()
    if not main_path.is_file():
        raise FileNotFoundError(f"Main media file not found: {main_path}")

    aux_paths: List[Path] = []
    for raw_aux in args.aux or []:
        raw_aux_path = Path(raw_aux)
        _reject_symlink_chain(raw_aux_path, role="input media")
        p = raw_aux_path.expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Aux media file not found: {p}")
        aux_paths.append(p)

    ffmpeg = find_binary("ffmpeg", args.ffmpeg)
    ffprobe = find_binary("ffprobe", args.ffprobe)

    start_sec = parse_time_to_seconds(args.start)
    aux_start_sec = (
        parse_time_to_seconds(args.aux_start) if args.aux_start is not None else start_sec
    )
    duration_sec = float(args.duration)
    if duration_sec <= 0:
        raise ValueError("--duration must be positive")
    if duration_sec > args.max_duration:
        raise ValueError(
            f"Requested duration {duration_sec}s exceeds safety cap {args.max_duration}s. "
            "Narrow the window around the target scene or pass --max-duration explicitly."
        )

    run_dir = validate_and_create_run_dir(Path(args.out_dir), [main_path, *aux_paths])
    prefix = _sanitize_label(args.prefix)

    clips: List[Dict[str, Any]] = []
    main_out = run_dir / f"{prefix}_main_preview.mp4"
    main_info = _encode_preview_clip(
        ffmpeg, ffprobe, main_path, run_dir, main_out, start_sec, duration_sec, args.height, args.crf, args.burn_tc
    )
    main_info["role"] = "main"
    clips.append(main_info)

    for idx, aux_path in enumerate(aux_paths, start=1):
        suffix = f"aux{idx}" if len(aux_paths) > 1 else "aux"
        aux_out = run_dir / f"{prefix}_{suffix}_preview.mp4"
        aux_info = _encode_preview_clip(
            ffmpeg,
            ffprobe,
            aux_path,
            run_dir,
            aux_out,
            aux_start_sec,
            duration_sec,
            args.height,
            args.crf,
            args.burn_tc,
        )
        aux_info["role"] = suffix
        clips.append(aux_info)

    manifest = {
        "mode": "L1_native_preview_clip",
        "prefix": prefix,
        "run_dir": str(run_dir),
        "clips": clips,
    }
    manifest_path = run_dir / f"{prefix}_clip_manifest.json"
    _write_text_exclusive(
        manifest_path,
        run_dir,
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )
    manifest["manifest_path"] = str(manifest_path)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


def cmd_storyboard(args: argparse.Namespace) -> int:
    raw_src = Path(args.input)
    _reject_symlink_chain(raw_src, role="input media")
    src_path = raw_src.expanduser().resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Input media file not found: {src_path}")

    ffmpeg = find_binary("ffmpeg", args.ffmpeg)
    ffprobe = find_binary("ffprobe", args.ffprobe)

    start_sec = parse_time_to_seconds(args.start)
    duration_sec = float(args.duration)
    interval = float(args.interval)
    if duration_sec <= 0 or interval <= 0:
        raise ValueError("--duration and --interval must be positive")
    if duration_sec > args.max_duration:
        raise ValueError(
            f"Requested duration {duration_sec}s exceeds safety cap {args.max_duration}s."
        )
    if args.cols <= 0 or args.rows <= 0:
        raise ValueError("--cols and --rows must be positive integers")

    run_dir = validate_and_create_run_dir(Path(args.out_dir), [src_path])
    prefix = _sanitize_label(args.prefix)
    label = _sanitize_label(args.label)
    stem = f"{prefix}_{label}_storyboard"

    meta = probe_media(ffprobe, src_path)
    if not meta["has_video"]:
        raise ValueError(f"Input file has no video stream: {src_path}")

    effective_dur = duration_sec
    if meta["duration_seconds"] > 0 and start_sec < meta["duration_seconds"]:
        effective_dur = min(duration_sec, max(0.1, meta["duration_seconds"] - start_sec))
    elif meta["duration_seconds"] > 0 and start_sec >= meta["duration_seconds"]:
        raise ValueError(
            f"Start time {start_sec}s exceeds source duration {meta['duration_seconds']}s"
        )

    if not has_drawtext_filter(ffmpeg):
        raise RuntimeError(
            "FFmpeg build lacks the 'drawtext' (libfreetype) filter required to burn exact "
            "source timecodes into L2 storyboard PNGs. Use an FFmpeg build with drawtext or "
            "fall back explicitly to L3 conservative text mode."
        )

    font = pick_font_file()
    font_opt = f"fontfile='{_escape_drawtext_path(font)}':" if font else ""
    fps_expr = f"1/{interval:.6f}"
    vf_parts = [
        f"fps={fps_expr}",
        f"scale={args.tile_width}:-2:flags=lanczos",
        (
            f"drawtext={font_opt}text='%{{pts\\:hms\\:{start_sec:.3f}}}':"
            "x=6:y=6:fontsize=16:fontcolor=white:box=1:boxcolor=black@0.72:boxborderw=3"
        ),
        f"tile={args.cols}x{args.rows}:padding=4:margin=4:color=0x181c20",
    ]
    tc_burned = True

    out_pattern = str(run_dir / f"{stem}_%02d.png")
    cmd = [
        ffmpeg,
        "-n",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start_sec:.3f}",
        "-i",
        str(src_path),
        "-t",
        f"{effective_dur:.3f}",
        "-vf",
        ",".join(vf_parts),
        "-fps_mode",
        "vfr",
        out_pattern,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg storyboard failed for {src_path}: {res.stderr.strip()}")

    sheets_paths = sorted(run_dir.glob(f"{stem}_*.png"))
    if not sheets_paths:
        raise RuntimeError("No storyboard PNG sheets were produced.")
    for spath in sheets_paths:
        _assert_inside_run_dir(run_dir, spath)

    frames_per_sheet = args.cols * args.rows
    total_frames = max(1, int(math.floor(effective_dur / interval)) + 1)
    sheets_meta: List[Dict[str, Any]] = []
    for s_idx, spath in enumerate(sheets_paths):
        base_frame = s_idx * frames_per_sheet
        cells: List[Dict[str, Any]] = []
        for local_i in range(frames_per_sheet):
            frame_num = base_frame + local_i
            ts = start_sec + frame_num * interval
            if frame_num >= total_frames and local_i > 0:
                break
            cells.append(
                {
                    "row": (local_i // args.cols) + 1,
                    "col": (local_i % args.cols) + 1,
                    "source_seconds": round(ts, 2),
                    "timecode": fmt_tc(ts),
                }
            )
        sheets_meta.append(
            {
                "sheet_index": s_idx + 1,
                "path": str(spath),
                "size_bytes": spath.stat().st_size,
                "range": f"{cells[0]['timecode']}-{cells[-1]['timecode']}" if cells else "",
                "cells": cells,
            }
        )

    silence_intervals: List[Dict[str, Any]] = []
    if meta["has_audio"]:
        silence_intervals = detect_silence(
            ffmpeg,
            src_path,
            start_sec,
            effective_dur,
            noise_db=args.silence_noise,
            min_dur=args.silence_min,
        )

    manifest = {
        "mode": "L2_storyboard_fallback",
        "prefix": prefix,
        "label": label,
        "run_dir": str(run_dir),
        "source": meta,
        "window_start_seconds": round(start_sec, 3),
        "window_duration_seconds": round(effective_dur, 3),
        "window_range": f"{fmt_tc(start_sec)}-{fmt_tc(start_sec + effective_dur)}",
        "interval_seconds": interval,
        "grid": {"cols": args.cols, "rows": args.rows, "tile_width": args.tile_width},
        "timecode_burned": tc_burned,
        "sheets": sheets_meta,
        "silence_intervals": silence_intervals,
    }
    manifest_path = run_dir / f"{stem}_manifest.json"
    _write_text_exclusive(
        manifest_path,
        run_dir,
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )

    md_lines = [
        f"# L2 故事板时间码索引｜{src_path.name} ({label})",
        f"- 窗口：`{manifest['window_range']}`（每格间隔 `{interval}s`，网格 `{args.cols}×{args.rows}`，画面时间码烧录：`{'已烧录' if tc_burned else '未烧录，请按下方格位对照'}`）",
        "",
        "## 故事板图片与格位时间码",
    ]
    for sh in sheets_meta:
        md_lines.append(f"### 图 {sh['sheet_index']}：`{Path(sh['path']).name}`（{sh['range']}）")
        md_lines.append(f"- 路径：`{sh['path']}`")
        row_map: Dict[int, List[str]] = {}
        for cell in sh["cells"]:
            row_map.setdefault(cell["row"], []).append(f"C{cell['col']}={cell['timecode']}")
        for r_idx in sorted(row_map):
            md_lines.append(f"  - 第{r_idx}行：" + " | ".join(row_map[r_idx]))
        md_lines.append("")

    md_lines.append("## 静音/无对白动作空档区间（silencedetect）")
    if silence_intervals:
        for iv in silence_intervals:
            md_lines.append(f"- `{iv['source_range']}`（持续 `{iv['duration_seconds']:.1f}s`）")
    else:
        md_lines.append("- 未检测到持续静音空档（环境声连续或无音轨）。")

    index_md_path = run_dir / f"{stem}_index.md"
    _write_text_exclusive(index_md_path, run_dir, "\n".join(md_lines) + "\n")

    manifest["manifest_path"] = str(manifest_path)
    manifest["index_md_path"] = str(index_md_path)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only FFmpeg media prep for script-roughcut scene perception (L1 clips & L2 storyboards)."
    )
    parser.add_argument("--ffmpeg", default=None, help="Explicit path to ffmpeg binary")
    parser.add_argument("--ffprobe", default=None, help="Explicit path to ffprobe binary")
    sub = parser.add_subparsers(dest="command", required=True)

    p_clip = sub.add_parser("clip", help="L1: Create compact 480p preview MP4(s) for native video+audio perception")
    p_clip.add_argument("--main", required=True, help="Path to main (audio-bearing) source media")
    p_clip.add_argument("--aux", action="append", default=[], help="Optional synced auxiliary camera path (repeatable)")
    p_clip.add_argument("--start", default="0", help="Start time (seconds or MM:SS / HH:MM:SS)")
    p_clip.add_argument("--aux-start", default=None, help="Optional separate start time for aux camera(s)")
    p_clip.add_argument("--duration", type=float, default=120.0, help="Clip duration in seconds (default 120)")
    p_clip.add_argument("--max-duration", type=float, default=DEFAULT_MAX_DURATION_SEC, help="Safety cap in seconds")
    p_clip.add_argument("--height", type=int, default=480, help="Preview height in pixels (default 480)")
    p_clip.add_argument("--crf", type=int, default=28, help="H.264 CRF quality (default 28)")
    p_clip.add_argument("--burn-tc", action="store_true", help="Burn source timecode overlay onto preview clip")
    p_clip.add_argument("--prefix", default="scene", help="Filename prefix for outputs")
    p_clip.add_argument("--out-dir", required=True, help="Temporary output directory outside Roughcut project")
    p_clip.set_defaults(func=cmd_clip)

    p_sb = sub.add_parser("storyboard", help="L2: Create timecode contact-sheet PNGs + silence table for image-vision fallback")
    p_sb.add_argument("--input", required=True, help="Path to source video file")
    p_sb.add_argument("--label", default="main", help="Camera/role label (e.g. main, aux)")
    p_sb.add_argument("--start", default="0", help="Window start time (seconds or MM:SS / HH:MM:SS)")
    p_sb.add_argument("--duration", type=float, default=120.0, help="Window duration in seconds (default 120)")
    p_sb.add_argument("--max-duration", type=float, default=DEFAULT_MAX_DURATION_SEC, help="Safety cap in seconds")
    p_sb.add_argument("--interval", type=float, default=2.0, help="Seconds between extracted frames (default 2.0)")
    p_sb.add_argument("--cols", type=int, default=5, help="Columns per contact sheet (default 5)")
    p_sb.add_argument("--rows", type=int, default=4, help="Rows per contact sheet (default 4)")
    p_sb.add_argument("--tile-width", type=int, default=320, help="Width of each thumbnail in pixels (default 320)")
    p_sb.add_argument("--silence-noise", default="-35dB", help="silencedetect noise threshold (default -35dB)")
    p_sb.add_argument("--silence-min", type=float, default=1.2, help="silencedetect minimum duration in seconds")
    p_sb.add_argument("--prefix", default="scene", help="Filename prefix for outputs")
    p_sb.add_argument("--out-dir", required=True, help="Temporary output directory outside Roughcut project")
    p_sb.set_defaults(func=cmd_storyboard)

    return parser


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
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
