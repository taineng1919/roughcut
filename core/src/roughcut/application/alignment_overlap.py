"""Bounded fallback localization and active-window planning."""

from __future__ import annotations

import json
from array import array
from collections.abc import Callable
from pathlib import Path

from roughcut.adapters import audalign
from roughcut.adapters.child_budget import ChildBudget, run_bounded_child
from roughcut.application.waveform_alignment import WaveformEnvelope
from roughcut.domain.alignment import (
    AUDALIGN_FALLBACK_BIN_TICKS,
    AUDALIGN_FALLBACK_MAX_PROBE_TICKS,
    AUDALIGN_FALLBACK_MIN_PROBE_TICKS,
    AUDALIGN_FALLBACK_PADDING_TICKS,
    AlignmentError,
)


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
