"""Bounded fallback localization and active-window planning."""

from __future__ import annotations

import json
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from roughcut.adapters import audalign
from roughcut.adapters.child_budget import (
    ChildBudget,
    ChildProcessBudgetError,
    ChildProcessMemoryBudgetError,
    ChildProcessTimeBudgetError,
    run_bounded_child,
)
from roughcut.application.waveform_alignment import WaveformEnvelope
from roughcut.domain.alignment import (
    ALIGNMENT_TICKS_PER_SECOND,
    AUDALIGN_FALLBACK_BIN_TICKS,
    AUDALIGN_FALLBACK_MAX_PROBE_TICKS,
    AUDALIGN_FALLBACK_MIN_PROBE_TICKS,
    AUDALIGN_FALLBACK_PADDING_TICKS,
    AUDALIGN_FALLBACK_V6_EXCLUSION_SAMPLES,
    AUDALIGN_FALLBACK_V6_INTERIOR_MARGIN_TICKS,
    AUDALIGN_FALLBACK_V6_PADDING_TICKS,
    AUDALIGN_FALLBACK_V6_PROBE_PERCENTS_3,
    AUDALIGN_FALLBACK_V6_PROBE_PERCENTS_5,
    AUDALIGN_FALLBACK_V6_SAMPLE_RATE_HZ,
    AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
    AlignmentError,
)


@dataclass(frozen=True)
class PlannedV6Window:
    percentage: int
    main_start_ticks: int
    active: bool


def localize_overlap(
    main: WaveformEnvelope,
    auxiliary: WaveformEnvelope,
    alignment_python: Path,
    workspace: Path,
    budget: ChildBudget,
    *,
    recheck_workspace: Callable[[], None] | None = None,
) -> tuple[int | None, str]:
    worker = Path(audalign.__file__).with_name("overlap_worker.py")
    left = workspace / "coarse-main.f32"
    right = workspace / "coarse-auxiliary.f32"
    try:
        for path, envelope in ((left, main), (right, auxiliary)):
            with path.open("wb") as stream:
                array("f", envelope.mono).tofile(stream)
        result = run_bounded_child(
            [str(alignment_python), "-I", str(worker), str(left), str(right),
             str(420_000 // AUDALIGN_FALLBACK_BIN_TICKS)],
            budget=budget, check=False, capture_output=True, text=True, encoding="utf-8",
        )
        if result.returncode != 0:
            raise AlignmentError("alignment_main_index_failed", "overlap localization worker failed")
        try:
            lag, code = json.loads(result.stdout)
        except (ValueError, TypeError) as error:
            raise AlignmentError("alignment_main_index_failed", "invalid overlap localization result") from error
        if type(lag) is int and code == "localized" and -len(auxiliary.mono) < lag < len(main.mono):
            return lag * AUDALIGN_FALLBACK_BIN_TICKS, code
        if lag is None and code in ("no_candidate", "insufficient_probes"):
            return None, code
        raise AlignmentError("alignment_main_index_failed", "invalid overlap localization result")
    finally:
        try:
            if recheck_workspace is not None:
                recheck_workspace()
        finally:
            left.unlink(missing_ok=True)
            right.unlink(missing_ok=True)


def active_overlap_windows(
    main: WaveformEnvelope,
    auxiliary: WaveformEnvelope,
    main_duration: int,
    auxiliary_duration: int,
    coarse_b: int,
) -> tuple[tuple[int, ...], int]:
    """Select the strongest joint speech window in each third of the overlap."""
    step = AUDALIGN_FALLBACK_BIN_TICKS
    lag = coarse_b // step
    padding = AUDALIGN_FALLBACK_PADDING_TICKS
    main_end = min(main_duration, main.decoded_duration_ticks or main_duration)
    auxiliary_end = min(auxiliary_duration, auxiliary.decoded_duration_ticks or auxiliary_duration)
    lower = (max(0, coarse_b) + padding + step - 1) // step
    upper = (min(main_end - padding, auxiliary_end + coarse_b) - step) // step
    if lower >= upper:
        return (), 0
    left = main.mono[lower:upper]
    right = auxiliary.mono[lower - lag:upper - lag]
    def reference(levels: tuple[float, ...]) -> float:
        ordered = sorted(levels)
        return ordered[(len(ordered) - 1) * 95 // 100] or ordered[-1]

    if not left or not right:
        return (), 0
    left_level, right_level = reference(left), reference(right)
    if min(left_level, right_level) < 1e-5:
        return (), 0
    levels = [min(1.0, a / left_level, b / right_level) for a, b in zip(left, right)]
    active = [index for index, level in enumerate(levels) if level >= 0.08]
    if not active:
        return (), 0
    start, end = active[0], active[-1] + 1
    # Retain one bin at each voice boundary to allow sub-bin localization.
    start, end = max(0, start - 1), min(len(levels), end + 1)
    length = min(AUDALIGN_FALLBACK_MAX_PROBE_TICKS // step, (end - start) // 3)
    if length * step < AUDALIGN_FALLBACK_MIN_PROBE_TICKS:
        return (), 0

    energy = [0.0]
    speech = [0]
    for level in levels:
        energy.append(energy[-1] + level * level)
        speech.append(speech[-1] + (level >= 0.08))
    starts: list[int] = []
    for third in range(3):
        first = start + third * (end - start) // 3
        last = start + (third + 1) * (end - start) // 3 - length
        best = max(range(first, last + 1), key=lambda i: energy[i + length] - energy[i])
        if 5 * (speech[best + length] - speech[best]) < length:
            return (), 0
        starts.append((lower + best) * step)
    return tuple(starts), length * step


def _ticks_seconds_text(ticks: int) -> str:
    value = Decimal(ticks) / Decimal(ALIGNMENT_TICKS_PER_SECOND)
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def waveform_localization_fits_budget(
    main_duration_ticks: int,
    auxiliary_duration_ticks: int,
    *,
    max_analysis_memory_bytes: int,
    remaining_disk_bytes: int,
) -> bool:
    """Return whether full-signal 4 kHz waveform FFT fits memory & remaining disk."""
    if main_duration_ticks < 420_000 or auxiliary_duration_ticks < 420_000:
        return False
    m = (
        main_duration_ticks * AUDALIGN_FALLBACK_V6_SAMPLE_RATE_HZ
        + ALIGNMENT_TICKS_PER_SECOND
        - 1
    ) // ALIGNMENT_TICKS_PER_SECOND
    n = (
        auxiliary_duration_ticks * AUDALIGN_FALLBACK_V6_SAMPLE_RATE_HZ
        + ALIGNMENT_TICKS_PER_SECOND
        - 1
    ) // ALIGNMENT_TICKS_PER_SECOND
    if m + n < 2:
        return False
    disk_bytes = 4 * (m + n) + 65_536
    if disk_bytes > remaining_disk_bytes:
        return False
    fft_size = 1 << (m + n - 2).bit_length()
    if fft_size > (1 << 23):
        return False
    worker_peak_bytes = 96 * 1024**2 + 48 * fft_size + 64 * (m + n)
    memory_cap = min(max_analysis_memory_bytes // 2, 1024**3)
    return worker_peak_bytes <= memory_cap


def _extract_waveform_f32(
    source_path: Path,
    destination: Path,
    *,
    ffmpeg_command: str,
    budget: ChildBudget,
    error_code: str,
    start_ticks: int | None = None,
    duration_ticks: int | None = None,
) -> None:
    command = [
        ffmpeg_command,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
    ]
    if start_ticks is not None:
        command.extend(["-ss", _ticks_seconds_text(start_ticks)])
    command.extend(["-i", str(source_path)])
    if duration_ticks is not None:
        command.extend(["-t", _ticks_seconds_text(duration_ticks)])
    command.extend([
        "-map", "0:a:0",
        "-map_metadata", "-1",
        "-vn",
        "-af", "highpass=f=250,lowpass=f=1800",
        "-ac", "1",
        "-ar", str(AUDALIGN_FALLBACK_V6_SAMPLE_RATE_HZ),
        "-c:a", "pcm_f32le",
        "-f", "f32le",
        "-y",
        str(destination),
    ])
    try:
        result = run_bounded_child(
            command,
            budget=budget,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (ChildProcessTimeBudgetError, ChildProcessMemoryBudgetError, ChildProcessBudgetError):
        raise
    if result.returncode != 0 or not destination.is_file():
        raise AlignmentError(error_code, "waveform audio extraction failed")
    size = destination.stat().st_size
    if size < 4 or size % 4 != 0:
        raise AlignmentError(error_code, "waveform audio extraction produced empty or invalid data")


def localize_waveform_overlap(
    main_path: Path,
    auxiliary_path: Path,
    *,
    main_duration_ticks: int,
    auxiliary_duration_ticks: int,
    ffmpeg_command: str,
    alignment_python: Path,
    workspace: Path,
    budget: ChildBudget,
    recheck_workspace: Callable[[], None] | None = None,
) -> tuple[int | None, str]:
    """Bidirectional overlap-energy-normalized 4 kHz waveform coarse localization."""
    worker = Path(audalign.__file__).with_name("overlap_worker.py")
    left = workspace / "wf-coarse-main.f32"
    right = workspace / "wf-coarse-auxiliary.f32"
    min_samples = 420_000 // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE
    try:
        _extract_waveform_f32(
            main_path, left, ffmpeg_command=ffmpeg_command, budget=budget,
            error_code="alignment_main_decode_failed",
        )
        if recheck_workspace is not None:
            recheck_workspace()
        _extract_waveform_f32(
            auxiliary_path, right, ffmpeg_command=ffmpeg_command, budget=budget,
            error_code="auxiliary_decode_failed",
        )
        if recheck_workspace is not None:
            recheck_workspace()
        result = run_bounded_child(
            [
                str(alignment_python),
                "-I",
                str(worker),
                "--waveform-localize",
                str(left),
                str(right),
                str(min_samples),
                str(AUDALIGN_FALLBACK_V6_EXCLUSION_SAMPLES),
            ],
            budget=budget,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if result.returncode != 0:
            raise AlignmentError("alignment_main_index_failed", "waveform localization worker failed")
        try:
            lag, code = json.loads(result.stdout)
        except (ValueError, TypeError) as error:
            raise AlignmentError(
                "alignment_main_index_failed", "invalid waveform localization result",
            ) from error
        max_main_samples = (
            main_duration_ticks // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE + AUDALIGN_FALLBACK_V6_SAMPLE_RATE_HZ
        )
        max_aux_samples = (
            auxiliary_duration_ticks // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE + AUDALIGN_FALLBACK_V6_SAMPLE_RATE_HZ
        )
        if (
            type(lag) is int
            and code == "localized"
            and -max_aux_samples < lag < max_main_samples
        ):
            return lag * AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE, code
        if lag is None and code in ("no_candidate", "insufficient_probes"):
            return None, code
        raise AlignmentError("alignment_main_index_failed", "invalid waveform localization result")
    finally:
        try:
            if recheck_workspace is not None:
                recheck_workspace()
        finally:
            left.unlink(missing_ok=True)
            right.unlink(missing_ok=True)


def verify_overlap_window(
    main_path: Path,
    auxiliary_path: Path,
    *,
    against_start_ticks: int,
    main_length_ticks: int,
    auxiliary_start_ticks: int,
    window_ticks: int,
    ffmpeg_command: str,
    alignment_python: Path,
    workspace: Path,
    budget: ChildBudget,
    recheck_workspace: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Run overlap-energy-normalized sliding Pearson verification on one fine window."""
    worker = Path(audalign.__file__).with_name("overlap_worker.py")
    main_f32 = workspace / "v6-verify-main.f32"
    aux_f32 = workspace / "v6-verify-aux.f32"
    edge_margin_samples = (
        AUDALIGN_FALLBACK_V6_INTERIOR_MARGIN_TICKS // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE
    )
    try:
        _extract_waveform_f32(
            main_path,
            main_f32,
            ffmpeg_command=ffmpeg_command,
            budget=budget,
            error_code="alignment_main_decode_failed",
            start_ticks=against_start_ticks,
            duration_ticks=main_length_ticks,
        )
        if recheck_workspace is not None:
            recheck_workspace()
        _extract_waveform_f32(
            auxiliary_path,
            aux_f32,
            ffmpeg_command=ffmpeg_command,
            budget=budget,
            error_code="auxiliary_decode_failed",
            start_ticks=auxiliary_start_ticks,
            duration_ticks=window_ticks,
        )
        if recheck_workspace is not None:
            recheck_workspace()
        result = run_bounded_child(
            [
                str(alignment_python),
                "-I",
                str(worker),
                "--verify",
                str(main_f32),
                str(aux_f32),
                str(AUDALIGN_FALLBACK_V6_EXCLUSION_SAMPLES),
                str(edge_margin_samples),
            ],
            budget=budget,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if result.returncode != 0:
            raise AlignmentError("worker_failed", "v6 window verification worker failed")
        try:
            payload = json.loads(result.stdout)
        except (ValueError, TypeError) as error:
            raise AlignmentError("worker_failed", "invalid v6 window verification payload") from error
        if not isinstance(payload, dict) or payload.get("status") not in {
            "verified", "ambiguous", "unmatched", "silent",
        }:
            raise AlignmentError("worker_failed", "invalid v6 window verification status")
        return payload
    finally:
        try:
            if recheck_workspace is not None:
                recheck_workspace()
        finally:
            main_f32.unlink(missing_ok=True)
            aux_f32.unlink(missing_ok=True)


def active_overlap_windows_v6(
    main: WaveformEnvelope,
    auxiliary: WaveformEnvelope,
    main_duration: int,
    auxiliary_duration: int,
    coarse_b: int,
) -> tuple[tuple[PlannedV6Window, ...], int]:
    """Plan 5 (or 3) disjoint speech-aware verification windows without aborting on quiet slices."""
    step = AUDALIGN_FALLBACK_BIN_TICKS
    lag = round(coarse_b / step)
    padding = AUDALIGN_FALLBACK_V6_PADDING_TICKS
    main_end = min(main_duration, main.decoded_duration_ticks or main_duration)
    auxiliary_end = min(auxiliary_duration, auxiliary.decoded_duration_ticks or auxiliary_duration)
    lower = (max(padding, coarse_b + step) + step - 1) // step
    upper = (min(main_end - padding, auxiliary_end + coarse_b - step)) // step
    if lower >= upper:
        return (), 0
    aux_lower = lower - lag
    aux_upper = upper - lag
    if aux_lower < 0:
        shift = -aux_lower
        lower += shift
        aux_lower = 0
    if aux_upper > len(auxiliary.mono):
        shift = aux_upper - len(auxiliary.mono)
        upper -= shift
        aux_upper = len(auxiliary.mono)
    if upper > len(main.mono):
        shift = upper - len(main.mono)
        upper = len(main.mono)
        aux_upper -= shift
    if lower >= upper or aux_lower >= aux_upper:
        return (), 0

    left = main.mono[lower:upper]
    right = auxiliary.mono[aux_lower:aux_upper]
    pair_len = min(len(left), len(right))
    if pair_len <= 0:
        return (), 0
    left, right = left[:pair_len], right[:pair_len]

    def reference(levels: tuple[float, ...]) -> float:
        ordered = sorted(levels)
        return ordered[(len(ordered) - 1) * 95 // 100] or ordered[-1]

    left_level, right_level = reference(left), reference(right)
    if min(left_level, right_level) < 1e-5:
        return (), 0
    levels = [min(1.0, a / left_level, b / right_level) for a, b in zip(left, right)]
    active = [index for index, level in enumerate(levels) if level >= 0.08]
    if not active:
        return (), 0
    start, end = active[0], active[-1] + 1
    start, end = max(0, start - 1), min(len(levels), end + 1)

    energy = [0.0]
    speech = [0]
    for level in levels:
        energy.append(energy[-1] + level * level)
        speech.append(speech[-1] + (level >= 0.08))

    for percents, min_active in (
        (AUDALIGN_FALLBACK_V6_PROBE_PERCENTS_5, 3),
        (AUDALIGN_FALLBACK_V6_PROBE_PERCENTS_3, 2),
    ):
        slices = len(percents)
        length = min(AUDALIGN_FALLBACK_MAX_PROBE_TICKS // step, (end - start) // slices)
        if length * step < AUDALIGN_FALLBACK_MIN_PROBE_TICKS:
            continue
        planned: list[PlannedV6Window] = []
        active_count = 0
        for idx, pct in enumerate(percents):
            first = start + idx * (end - start) // slices
            last = start + (idx + 1) * (end - start) // slices - length
            if last < first:
                planned = []
                break
            best = max(range(first, last + 1), key=lambda i: energy[i + length] - energy[i])
            is_active = 5 * (speech[best + length] - speech[best]) >= length
            if is_active:
                active_count += 1
            planned.append(PlannedV6Window(pct, (lower + best) * step, is_active))
        if len(planned) == slices and active_count >= min_active:
            return tuple(planned), length * step
    return (), 0


def uniform_overlap_windows_v6(
    main_duration: int,
    auxiliary_duration: int,
    coarse_b: int,
) -> tuple[tuple[PlannedV6Window, ...], int]:
    """Plan 5 (or 3) evenly-spaced disjoint verification windows without envelope decode."""
    step = AUDALIGN_FALLBACK_BIN_TICKS
    padding = AUDALIGN_FALLBACK_V6_PADDING_TICKS
    lower = ((max(padding, coarse_b + step) + step - 1) // step) * step
    upper = (min(main_duration - padding, auxiliary_duration + coarse_b - step) // step) * step
    span = upper - lower
    if span < 3 * AUDALIGN_FALLBACK_MIN_PROBE_TICKS:
        return (), 0
    for percents in (AUDALIGN_FALLBACK_V6_PROBE_PERCENTS_5, AUDALIGN_FALLBACK_V6_PROBE_PERCENTS_3):
        slices = len(percents)
        if span < slices * AUDALIGN_FALLBACK_MIN_PROBE_TICKS:
            continue
        length = (min(AUDALIGN_FALLBACK_MAX_PROBE_TICKS, span // slices) // step) * step
        if length < AUDALIGN_FALLBACK_MIN_PROBE_TICKS:
            continue
        planned: list[PlannedV6Window] = []
        for idx, pct in enumerate(percents):
            slice_start = lower + ((idx * span) // slices // step) * step
            slice_end = lower + (((idx + 1) * span) // slices // step) * step
            if slice_end - slice_start < length:
                planned = []
                break
            center_offset = (((slice_end - slice_start - length) // 2) // step) * step
            planned.append(PlannedV6Window(pct, slice_start + center_offset, True))
        if len(planned) == slices:
            return tuple(planned), length
    return (), 0
