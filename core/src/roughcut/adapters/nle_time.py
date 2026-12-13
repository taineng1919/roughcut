"""Exact time conversion helpers shared by the two NLE writers."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from itertools import pairwise

from roughcut.domain.nle_handoff import (
    NleHandoffClip,
    NleHandoffError,
    NleHandoffTimeline,
)
from roughcut.domain.time import TICKS_PER_SECOND, RationalRate


@dataclass(frozen=True)
class Fcp7Rate:
    timebase: int
    ntsc: bool


@dataclass(frozen=True)
class Fcp7FrameRange:
    """xmeml frame values split between source and sequence coordinates."""

    source_in: int
    source_out: int
    timeline_in: int
    timeline_out: int
    mixed_rates_offset: int | None


@dataclass(frozen=True)
class FcpxmlClipTiming:
    """One FCPXML target-grid timing tuple for a handoff clip.

    ``source_start_delta_ticks`` is the serialized source start minus the
    projection's desired source start. For connected children, the desired
    start is the Project-grid offset plus the canonical Alignment delta.
    """

    track_id: str
    logical_clip_id: str
    timeline_in_ticks: int
    timeline_out_ticks: int
    offset_ticks: int
    start_ticks: int
    duration_ticks: int
    source_start_delta_ticks: int
    canonical_alignment_delta_ticks: int | None = None
    serialized_alignment_delta_ticks: int | None = None
    sync_error_ticks: int | None = None


@dataclass(frozen=True)
class FcpxmlTimingProjection:
    """Deterministic FCPXML timing projection, separate from Core truth."""

    sequence_duration_ticks: int
    main_boundaries: tuple[int, ...]
    clip_timings: tuple[FcpxmlClipTiming, ...]
    max_source_start_quantization_error_ticks: int
    max_sync_error_ticks: int

    def for_clip(self, clip: NleHandoffClip) -> FcpxmlClipTiming:
        matches = tuple(
            timing
            for timing in self.clip_timings
            if timing.track_id == clip.track_id and timing.logical_clip_id == clip.logical_clip_id
        )
        if len(matches) != 1:
            raise _integrity_error(
                f"timing projection does not uniquely contain clip {clip.logical_clip_id!r}"
            )
        return matches[0]


def _error(message: str) -> NleHandoffError:
    return NleHandoffError("nle_export_rate_unsupported", f"Roughcut NLE time {message}")


def rational_seconds(ticks: int) -> Fraction:
    if isinstance(ticks, bool) or not isinstance(ticks, int) or ticks < 0:
        raise ValueError("ticks must be a non-negative integer")
    return Fraction(ticks, TICKS_PER_SECOND)


def fcpxml_time(ticks: int) -> str:
    value = rational_seconds(ticks)
    if value.denominator == 1:
        return f"{value.numerator}s"
    return f"{value.numerator}/{value.denominator}s"


def frame_duration(rate: RationalRate) -> str:
    value = Fraction(rate.denominator, rate.numerator)
    if value.denominator == 1:
        return f"{value.numerator}s"
    return f"{value.numerator}/{value.denominator}s"


def fcp7_rate(rate: RationalRate) -> Fcp7Rate:
    normalized = Fraction(rate.numerator, rate.denominator)
    if normalized.denominator == 1:
        return Fcp7Rate(normalized.numerator, False)
    if normalized.denominator == 1001 and normalized.numerator % 1000 == 0:
        return Fcp7Rate(normalized.numerator // 1000, True)
    raise _error(f"cannot represent frame rate {rate.numerator}/{rate.denominator}")


def _round_half_up(numerator: int, denominator: int) -> int:
    if numerator < 0 or denominator <= 0:
        raise ValueError("rounding inputs must be non-negative")
    quotient, remainder = divmod(numerator, denominator)
    return quotient + int(remainder * 2 >= denominator)


def ticks_to_frame_boundary(ticks: int, rate: RationalRate) -> int:
    try:
        ticks_per_frame = rate.ticks_per_frame
    except ValueError as error:
        raise _error(
            f"frame rate {rate.numerator}/{rate.denominator} is not tick-representable"
        ) from error
    return _round_half_up(ticks, ticks_per_frame)


def frame_boundary_ticks(ticks: int, rate: RationalRate) -> int:
    """Round absolute ticks to a frame boundary and return ticks again."""

    if isinstance(ticks, bool) or not isinstance(ticks, int) or ticks < 0:
        raise _error("frame-boundary input must be a non-negative integer")
    try:
        ticks_per_frame = rate.ticks_per_frame
    except ValueError as error:
        raise _error(
            f"frame rate {rate.numerator}/{rate.denominator} is not tick-representable"
        ) from error
    return ticks_to_frame_boundary(ticks, rate) * ticks_per_frame


def ticks_to_exact_frame(ticks: int, rate: RationalRate, *, field: str) -> int:
    """Convert a source boundary only when it names an exact source frame."""

    if isinstance(ticks, bool) or not isinstance(ticks, int) or ticks < 0:
        raise _error(f"{field} must be a non-negative integer tick value")
    try:
        ticks_per_frame = rate.ticks_per_frame
    except ValueError as error:
        raise _error(f"{field} uses a frame rate that is not tick-representable") from error
    frame, remainder = divmod(ticks, ticks_per_frame)
    if remainder:
        raise _error(f"{field} is not aligned to an exact source frame")
    return frame


def _integrity_error(message: str) -> NleHandoffError:
    return NleHandoffError("nle_export_integrity_error", f"Roughcut NLE time {message}")


def _clip_error(
    clip: NleHandoffClip, field: str, actual: object, expected: object, *,
    code: str = "nle_export_rate_unsupported", message: str | None = None,
) -> NleHandoffError:
    return NleHandoffError(
        code,
        f"Roughcut NLE clip {clip.logical_clip_id!r} ({clip.source_id!r}) {message or field}: "
        f"got {actual}, expected {expected}",
        details={
            "source_id": clip.source_id, "clip_id": clip.logical_clip_id,
            "field": field, "actual": actual, "expected": expected,
        },
    )


def _validate_sync(
    clip: NleHandoffClip,
    sync_error: int,
    *,
    project_rate: RationalRate,
    source_rate: RationalRate | None,
    parent_rate: RationalRate | None,
) -> None:
    if source_rate is None:
        return
    same_50p = project_rate.ticks_per_frame == source_rate.ticks_per_frame == 2400 and (
        parent_rate is None or parent_rate.ticks_per_frame == 2400
    )
    limit = source_rate.ticks_per_frame // 2
    if not same_50p and {project_rate.ticks_per_frame, source_rate.ticks_per_frame} == {2400, 4800}:
        limit = min(limit, project_rate.ticks_per_frame // 2)
    if abs(sync_error) > limit:
        raise _clip_error(clip, "quantization_sync_error_ticks", abs(sync_error), limit)
    if same_50p and clip.alignment_residual_ticks + abs(sync_error) > 2400:
        raise _clip_error(
            clip, "combined_sync_error_ticks", clip.alignment_residual_ticks + abs(sync_error), 2400
        )


def _source_rate_for_fcpxml(clip: NleHandoffClip) -> RationalRate | None:
    if "video" not in clip.media_types:
        return None
    if clip.source_is_vfr:
        raise _clip_error(clip, "source_is_vfr", True, False, message="variable-frame-rate video Source is unsupported")
    if clip.source_nominal_frame_rate is None:
        raise _clip_error(clip, "source_nominal_frame_rate", None, "verified CFR rate")
    try:
        source_ticks_per_frame = clip.source_nominal_frame_rate.ticks_per_frame
    except ValueError as error:
        raise _error("video Source frame rate is not tick-representable") from error
    if source_ticks_per_frame <= 0:
        raise _error("video Source frame rate is not tick-representable")
    return clip.source_nominal_frame_rate


def _serialize_source_start(
    clip: NleHandoffClip,
    *,
    desired_start_ticks: int | None = None,
    audio_grid: RationalRate | None = None,
) -> tuple[int, int, RationalRate | None]:
    desired = clip.source_in_ticks if desired_start_ticks is None else desired_start_ticks
    if isinstance(desired, bool) or not isinstance(desired, int) or desired < 0:
        raise _clip_error(
            clip, "source_in_ticks", desired, "non-negative integer ticks",
            message="desired serialized source start must be a non-negative integer tick value",
        )
    source_rate = _source_rate_for_fcpxml(clip) or audio_grid
    if source_rate is None:
        return desired, 0, None
    serialized = frame_boundary_ticks(desired, source_rate)
    return serialized, serialized - desired, source_rate


def _round_half_up_signed(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("rounding denominator must be positive")
    if numerator >= 0:
        return _round_half_up(numerator, denominator)
    return -_round_half_up(-numerator, denominator)


def _solve_mixed_rate_source_start(
    clip: NleHandoffClip,
    *,
    desired_start_ticks: int,
    duration_ticks: int,
    project_rate: RationalRate,
    audio_grid: RationalRate | None,
    is_child: bool,
    parent_rate: RationalRate | None = None,
) -> tuple[int, int, RationalRate | None]:
    """Jointly solve source frame grid, playable range, and sync error for mixed-rate FCPXML 1.10."""
    if isinstance(desired_start_ticks, bool) or not isinstance(desired_start_ticks, int):
        raise _clip_error(
            clip, "source_in_ticks", desired_start_ticks, "integer ticks",
            message="desired serialized source start must be an integer tick value",
        )
    source_rate = _source_rate_for_fcpxml(clip) or audio_grid
    if source_rate is None:
        if desired_start_ticks < 0:
            sync_error = -desired_start_ticks
            if not is_child or sync_error > project_rate.ticks_per_frame // 2:
                raise _clip_error(
                    clip, "source_in_ticks", desired_start_ticks, "non-negative integer ticks",
                    message="desired serialized source start must be a non-negative integer tick value",
                )
            serialized = 0
        else:
            serialized = desired_start_ticks
        if serialized + duration_ticks > clip.playable_source_duration_ticks:
            raise _clip_error(
                clip, "source_out_ticks", serialized + duration_ticks,
                clip.playable_source_duration_ticks, code="nle_export_integrity_error",
                message="serialized range exceeds original Source duration",
            )
        return serialized, serialized - desired_start_ticks, None

    step = source_rate.ticks_per_frame
    nearest = _round_half_up_signed(desired_start_ticks, step)
    candidates = sorted(
        {frame for frame in (nearest, nearest - 1, nearest + 1, 0) if frame >= 0},
        key=lambda frame: (abs(frame * step - desired_start_ticks), 0 if frame == nearest else 1, frame),
    )
    overrun_error: NleHandoffError | None = None
    budget_error: NleHandoffError | None = None
    for frame in candidates:
        serialized = frame * step
        delta = serialized - desired_start_ticks
        if is_child:
            try:
                _validate_sync(
                    clip,
                    delta,
                    project_rate=project_rate,
                    source_rate=source_rate,
                    parent_rate=parent_rate,
                )
            except NleHandoffError as error:
                if budget_error is None:
                    budget_error = error
                continue
        elif abs(delta) > step:
            if budget_error is None:
                budget_error = _clip_error(
                    clip, "source_in_ticks", serialized, f"{desired_start_ticks} ± {step} ticks",
                )
            continue
        if serialized + duration_ticks > clip.playable_source_duration_ticks:
            if overrun_error is None:
                overrun_error = _clip_error(
                    clip, "source_out_ticks", serialized + duration_ticks,
                    clip.playable_source_duration_ticks, code="nle_export_integrity_error",
                    message="serialized range exceeds original Source duration",
                )
            continue
        return serialized, delta, source_rate
    if overrun_error is not None:
        raise overrun_error
    assert budget_error is not None
    raise budget_error


def _validate_serialized_source_range(
    clip: NleHandoffClip,
    *,
    source_start_ticks: int,
    duration_ticks: int,
    source_rate: RationalRate | None,
    mixed_rate_mode: bool = False,
    project_rate: RationalRate | None = None,
) -> None:
    if source_start_ticks < 0:
        raise _integrity_error("serialized source start is negative")
    source_end_ticks = source_start_ticks + duration_ticks
    if source_end_ticks > clip.playable_source_duration_ticks:
        raise _clip_error(
            clip, "source_out_ticks", source_end_ticks,
            clip.playable_source_duration_ticks, code="nle_export_integrity_error",
            message="serialized range exceeds original Source duration",
        )
    if mixed_rate_mode:
        if project_rate is not None and duration_ticks % project_rate.ticks_per_frame:
            raise _error("serialized timeline clip duration is not aligned to the project frame grid")
        if source_rate is not None and source_start_ticks % source_rate.ticks_per_frame:
            raise _error("serialized video source start is not aligned to its source frame grid")
    elif source_rate is not None:
        ticks_per_frame = source_rate.ticks_per_frame
        if source_start_ticks % ticks_per_frame or source_end_ticks % ticks_per_frame:
            raise _error("serialized video source range is not aligned to its source frame grid")


def _make_fcpxml_clip_timing(
    clip: NleHandoffClip,
    *,
    timeline_in_ticks: int,
    timeline_out_ticks: int,
    offset_ticks: int,
    serialized_source: tuple[int, int, RationalRate | None] | None = None,
    canonical_alignment_delta_ticks: int | None = None,
    serialized_alignment_delta_ticks: int | None = None,
    sync_error_ticks: int | None = None,
    enforce_50p_source_budget: bool = False,
    mixed_rate_mode: bool = False,
    project_rate: RationalRate | None = None,
) -> FcpxmlClipTiming:
    duration_ticks = timeline_out_ticks - timeline_in_ticks
    if duration_ticks <= 0:
        raise _clip_error(clip, "timeline_duration_ticks", duration_ticks, "> 0 ticks", message="timeline clip quantizes to zero frames")
    source_start_ticks, source_delta_ticks, source_rate = (
        _serialize_source_start(clip) if serialized_source is None else serialized_source
    )
    _validate_serialized_source_range(
        clip,
        source_start_ticks=source_start_ticks,
        duration_ticks=duration_ticks,
        source_rate=source_rate,
        mixed_rate_mode=mixed_rate_mode,
        project_rate=project_rate,
    )
    if enforce_50p_source_budget and source_rate is not None and source_rate.ticks_per_frame == 2400:
        for field, actual, selected in (
            ("source_in_ticks", source_start_ticks, clip.source_in_ticks),
            ("source_out_ticks", source_start_ticks + duration_ticks, clip.source_out_ticks),
        ):
            if abs(actual - selected) > 2400:
                raise _clip_error(clip, field, actual, f"{selected} ± 2400 ticks")
    return FcpxmlClipTiming(
        track_id=clip.track_id,
        logical_clip_id=clip.logical_clip_id,
        timeline_in_ticks=timeline_in_ticks,
        timeline_out_ticks=timeline_out_ticks,
        offset_ticks=offset_ticks,
        start_ticks=source_start_ticks,
        duration_ticks=duration_ticks,
        source_start_delta_ticks=source_delta_ticks,
        canonical_alignment_delta_ticks=canonical_alignment_delta_ticks,
        serialized_alignment_delta_ticks=serialized_alignment_delta_ticks,
        sync_error_ticks=sync_error_ticks,
    )


def project_fcpxml_timing(
    timeline: NleHandoffTimeline,
    *,
    mixed_rate_mode: bool = False,
) -> FcpxmlTimingProjection:
    """Project canonical timing onto FCPXML's legal target frame grids.

    Main timeline boundaries are quantized once as an absolute vector. Every
    duration is then a difference of projected boundaries. Main source starts
    are quantized on their SourceAsset grid; connected children first project
    their offset onto the Project grid, then quantize ``offset + canonical
    alignment delta`` on the child SourceAsset grid.
    """

    main_clips = timeline.main_track.clips
    if not main_clips:
        raise _integrity_error("the main track has no clips")
    canonical_boundaries = [0]
    previous = 0
    for clip in main_clips:
        if clip.timeline_in_ticks != previous:
            raise _integrity_error("main timeline boundaries are not contiguous")
        canonical_boundaries.append(clip.timeline_out_ticks)
        previous = clip.timeline_out_ticks
    if previous != timeline.duration_ticks:
        raise _integrity_error("main timeline does not end at the sequence duration")

    projected_boundaries = tuple(
        frame_boundary_ticks(boundary, timeline.frame_rate) for boundary in canonical_boundaries
    )
    if projected_boundaries[0] != 0:
        raise _integrity_error("the projected sequence does not start at zero")
    for clip, (start, end) in zip(main_clips, pairwise(projected_boundaries), strict=True):
        if end <= start:
            raise _clip_error(clip, "timeline_duration_ticks", end - start, "> 0 ticks", message="timeline clip quantizes to zero frames")
    sequence_duration_ticks = projected_boundaries[-1]
    if sequence_duration_ticks <= 0:
        raise _error("the projected sequence duration is not positive")

    boundary_cache = dict(zip(canonical_boundaries, projected_boundaries))

    def projected_boundary(ticks: int) -> int:
        value = boundary_cache.get(ticks)
        if value is None:
            value = frame_boundary_ticks(ticks, timeline.frame_rate)
            boundary_cache[ticks] = value
        return value

    audio_grid = timeline.frame_rate if timeline.frame_rate.ticks_per_frame == 2400 else None
    timings: list[FcpxmlClipTiming] = []
    main_timing_by_key: dict[tuple[str, str], FcpxmlClipTiming] = {}
    for index, clip in enumerate(main_clips):
        tl_in = projected_boundaries[index]
        tl_out = projected_boundaries[index + 1]
        if mixed_rate_mode:
            serialized = _solve_mixed_rate_source_start(
                clip,
                desired_start_ticks=clip.source_in_ticks,
                duration_ticks=tl_out - tl_in,
                project_rate=timeline.frame_rate,
                audio_grid=audio_grid,
                is_child=False,
            )
        else:
            serialized = _serialize_source_start(clip, audio_grid=audio_grid)
        timing = _make_fcpxml_clip_timing(
            clip,
            timeline_in_ticks=tl_in,
            timeline_out_ticks=tl_out,
            offset_ticks=tl_in,
            enforce_50p_source_budget=(not mixed_rate_mode and timeline.frame_rate.ticks_per_frame == 2400),
            serialized_source=serialized,
            mixed_rate_mode=mixed_rate_mode,
            project_rate=timeline.frame_rate,
        )
        timings.append(timing)
        main_timing_by_key[(clip.track_id, clip.logical_clip_id)] = timing

    for track in timeline.auxiliary_tracks:
        previous_projected_end = 0
        for item in track.items:
            item_start = projected_boundary(item.timeline_in_ticks)
            item_end = projected_boundary(item.timeline_out_ticks)
            if item_start != previous_projected_end:
                raise _integrity_error(
                    f"auxiliary track {track.track_id!r} has a gap or overlap after target-grid projection"
                )
            if item_end < item_start:
                raise _error("an auxiliary timeline item has an inverted target range")
            if isinstance(item, NleHandoffClip) and item_end == item_start:
                raise _clip_error(item, "timeline_duration_ticks", 0, "> 0 ticks", message="timeline clip quantizes to zero frames")
            previous_projected_end = item_end
            if not isinstance(item, NleHandoffClip):
                continue

            parents = [
                parent
                for parent in main_clips
                if parent.timeline_in_ticks <= item.timeline_in_ticks
                and item.timeline_out_ticks <= parent.timeline_out_ticks
            ]
            if len(parents) != 1:
                raise _integrity_error(
                    f"auxiliary clip {item.logical_clip_id!r} has no unique main parent"
                )
            parent = parents[0]
            parent_timing = main_timing_by_key[(parent.track_id, parent.logical_clip_id)]
            if (
                item_start < parent_timing.timeline_in_ticks
                or item_end > parent_timing.timeline_out_ticks
            ):
                raise _integrity_error(
                    f"auxiliary clip {item.logical_clip_id!r} escapes its projected main parent"
                )
            # The parent-local anchor is a representation coordinate, not a
            # second alignment truth. Final Cut requires this connected offset
            # on the Project edit grid even when the parent asset is source-rate.
            raw_offset_ticks = (
                parent_timing.start_ticks + item_start - parent_timing.timeline_in_ticks
            )
            parent_origin_ticks = parent.source_timecode_origin_ticks
            if mixed_rate_mode:
                offset_ticks = raw_offset_ticks
            else:
                absolute_offset_ticks = frame_boundary_ticks(
                    parent_origin_ticks + raw_offset_ticks,
                    timeline.frame_rate,
                )
                if absolute_offset_ticks < parent_origin_ticks + parent_timing.start_ticks:
                    absolute_offset_ticks += timeline.frame_rate.ticks_per_frame
                ticks_to_exact_frame(
                    absolute_offset_ticks,
                    timeline.frame_rate,
                    field="connected child offset",
                )
                offset_ticks = absolute_offset_ticks - parent_origin_ticks
            if (
                offset_ticks < parent_timing.start_ticks
                or offset_ticks >= parent_timing.start_ticks + parent_timing.duration_ticks
            ):
                raise _clip_error(
                    item,
                    "connected child offset",
                    parent_origin_ticks + offset_ticks,
                    f"[{parent_origin_ticks + parent_timing.start_ticks}, "
                    f"{parent_origin_ticks + parent_timing.start_ticks + parent_timing.duration_ticks})",
                )

            canonical_main_at_child = (
                parent.source_in_ticks + item.timeline_in_ticks - parent.timeline_in_ticks
            )
            canonical_delta = item.source_in_ticks - canonical_main_at_child
            # Keep the exact Alignment delta while solving the two serialized
            # coordinates together; rounding offset alone would move the child.
            desired_child_start = offset_ticks + canonical_delta
            if mixed_rate_mode:
                serialized_source = _solve_mixed_rate_source_start(
                    item,
                    desired_start_ticks=desired_child_start,
                    duration_ticks=item_end - item_start,
                    project_rate=timeline.frame_rate,
                    audio_grid=audio_grid,
                    is_child=True,
                    parent_rate=parent.source_nominal_frame_rate,
                )
                serialized_delta = serialized_source[0] - offset_ticks
                sync_error = serialized_delta - canonical_delta
            else:
                serialized_source = _serialize_source_start(
                    item,
                    desired_start_ticks=desired_child_start,
                    audio_grid=audio_grid,
                )
                serialized_delta = serialized_source[0] - offset_ticks
                sync_error = serialized_delta - canonical_delta
                source_rate = serialized_source[2]
                _validate_sync(
                    item, sync_error, project_rate=timeline.frame_rate, source_rate=source_rate,
                    parent_rate=parent.source_nominal_frame_rate,
                )
            timing = _make_fcpxml_clip_timing(
                item,
                timeline_in_ticks=item_start,
                timeline_out_ticks=item_end,
                offset_ticks=offset_ticks,
                serialized_source=serialized_source,
                canonical_alignment_delta_ticks=canonical_delta,
                serialized_alignment_delta_ticks=serialized_delta,
                sync_error_ticks=sync_error,
                enforce_50p_source_budget=(not mixed_rate_mode and timeline.frame_rate.ticks_per_frame == 2400),
                mixed_rate_mode=mixed_rate_mode,
                project_rate=timeline.frame_rate,
            )
            timings.append(timing)

        if previous_projected_end != sequence_duration_ticks:
            raise _integrity_error(
                f"auxiliary track {track.track_id!r} does not cover the projected sequence"
            )

    return FcpxmlTimingProjection(
        sequence_duration_ticks=sequence_duration_ticks,
        main_boundaries=projected_boundaries,
        clip_timings=tuple(timings),
        max_source_start_quantization_error_ticks=max(
            (abs(timing.source_start_delta_ticks) for timing in timings),
            default=0,
        ),
        max_sync_error_ticks=max(
            (
                abs(timing.sync_error_ticks)
                for timing in timings
                if timing.sync_error_ticks is not None
            ),
            default=0,
        ),
    )


def fcp7_source_duration_ticks(clip: NleHandoffClip, rate: RationalRate) -> int:
    """Use only complete frames when expressing a 25p/50p audio-only file extent."""
    duration = clip.playable_source_duration_ticks
    if rate.ticks_per_frame in {2_400, 4_800} and "video" not in clip.media_types:
        return duration - duration % rate.ticks_per_frame
    return duration


def _can_project_fcp7_25p(timeline: NleHandoffTimeline) -> bool:
    try:
        project_step = timeline.frame_rate.ticks_per_frame
    except ValueError:
        return False
    if project_step != 4_800:
        return False
    for track in timeline.tracks:
        for clip in track.clips:
            if "video" in clip.media_types:
                if clip.source_is_vfr or clip.source_nominal_frame_rate is None:
                    return False
                try:
                    source_step = clip.source_nominal_frame_rate.ticks_per_frame
                except ValueError:
                    return False
                if source_step not in {2_400, 4_800}:
                    return False
            elif clip.source_nominal_frame_rate is not None:
                try:
                    source_step = clip.source_nominal_frame_rate.ticks_per_frame
                except ValueError:
                    return False
                if source_step not in {2_400, 4_800}:
                    return False
    return True


def _project_fcp7_25p_timing(timeline: NleHandoffTimeline) -> dict[str, Fcp7FrameRange]:
    """Project 25p (25p/25p and 25p/50p) timelines onto FCP7 frame grids.

    Main boundaries are quantized once on the 25p sequence grid. Auxiliary clips
    live on independent FCP7 tracks (not FCPXML connected offsets), so their
    desired source start is anchored to the parent's serialized FCP7 placement
    plus the canonical alignment delta before quantizing onto the auxiliary
    source grid.
    """
    rate = timeline.frame_rate
    main_clips = timeline.main_track.clips
    if not main_clips:
        raise _integrity_error("the main track has no clips")
    canonical_boundaries = [0]
    previous = 0
    for clip in main_clips:
        if clip.timeline_in_ticks != previous:
            raise _integrity_error("main timeline boundaries are not contiguous")
        canonical_boundaries.append(clip.timeline_out_ticks)
        previous = clip.timeline_out_ticks
    if previous != timeline.duration_ticks:
        raise _integrity_error("main timeline does not end at the sequence duration")

    projected_boundaries = tuple(
        frame_boundary_ticks(boundary, rate) for boundary in canonical_boundaries
    )
    if projected_boundaries[0] != 0:
        raise _integrity_error("the projected sequence does not start at zero")
    for clip, (start, end) in zip(main_clips, pairwise(projected_boundaries), strict=True):
        if end <= start:
            raise _clip_error(
                clip,
                "timeline_duration_ticks",
                end - start,
                "> 0 ticks",
                message="timeline clip quantizes to zero frames",
            )
    sequence_duration_ticks = projected_boundaries[-1]
    if sequence_duration_ticks <= 0:
        raise _error("the projected sequence duration is not positive")

    boundary_cache = dict(zip(canonical_boundaries, projected_boundaries))

    def projected_boundary(ticks: int) -> int:
        value = boundary_cache.get(ticks)
        if value is None:
            value = frame_boundary_ticks(ticks, rate)
            boundary_cache[ticks] = value
        return value

    result: dict[str, Fcp7FrameRange] = {}
    main_projected: dict[str, tuple[int, int, int]] = {}
    for index, clip in enumerate(main_clips):
        timeline_in_ticks = projected_boundaries[index]
        timeline_out_ticks = projected_boundaries[index + 1]
        duration_ticks = timeline_out_ticks - timeline_in_ticks
        source_rate = _source_rate_for_fcpxml(clip) or rate
        source_start_ticks, _, _ = _serialize_source_start(clip, audio_grid=rate)
        source_duration_ticks = fcp7_source_duration_ticks(clip, source_rate)
        if source_start_ticks + duration_ticks > source_duration_ticks:
            raise _clip_error(
                clip,
                "source_out_ticks",
                source_start_ticks + duration_ticks,
                source_duration_ticks,
                code="nle_export_integrity_error",
                message="serialized range exceeds original Source duration",
            )
        try:
            result[clip.logical_clip_id] = fcp7_frame_range(
                source_in_ticks=source_start_ticks,
                source_out_ticks=source_start_ticks + duration_ticks,
                timeline_in_ticks=timeline_in_ticks,
                timeline_out_ticks=timeline_out_ticks,
                source_duration_ticks=source_duration_ticks,
                sequence_rate=rate,
                source_rate=source_rate,
            )
        except NleHandoffError as error:
            raise _clip_error(
                clip,
                "frame_range",
                [source_start_ticks, source_start_ticks + duration_ticks],
                str(error),
            ) from error
        main_projected[clip.logical_clip_id] = (
            timeline_in_ticks,
            timeline_out_ticks,
            source_start_ticks,
        )

    for track in timeline.auxiliary_tracks:
        previous_projected_end = 0
        for item in track.items:
            item_start = projected_boundary(item.timeline_in_ticks)
            item_end = projected_boundary(item.timeline_out_ticks)
            if item_start != previous_projected_end:
                raise _integrity_error(
                    f"auxiliary track {track.track_id!r} has a gap or overlap after target-grid projection"
                )
            if item_end < item_start:
                raise _error("an auxiliary timeline item has an inverted target range")
            if isinstance(item, NleHandoffClip) and item_end == item_start:
                raise _clip_error(
                    item,
                    "timeline_duration_ticks",
                    0,
                    "> 0 ticks",
                    message="timeline clip quantizes to zero frames",
                )
            previous_projected_end = item_end
            if not isinstance(item, NleHandoffClip):
                continue

            parents = [
                parent
                for parent in main_clips
                if parent.timeline_in_ticks <= item.timeline_in_ticks
                and item.timeline_out_ticks <= parent.timeline_out_ticks
            ]
            if len(parents) != 1:
                raise _integrity_error(
                    f"auxiliary clip {item.logical_clip_id!r} has no unique main parent"
                )
            parent = parents[0]
            parent_tl_in, parent_tl_out, parent_src_start = main_projected[parent.logical_clip_id]
            if item_start < parent_tl_in or item_end > parent_tl_out:
                raise _integrity_error(
                    f"auxiliary clip {item.logical_clip_id!r} escapes its projected main parent"
                )

            canonical_main_at_item = (
                parent.source_in_ticks + item.timeline_in_ticks - parent.timeline_in_ticks
            )
            canonical_delta = item.source_in_ticks - canonical_main_at_item
            parent_serialized_at_item = parent_src_start + (item_start - parent_tl_in)
            desired_aux_start = parent_serialized_at_item + canonical_delta
            aux_source_rate = _source_rate_for_fcpxml(item) or rate
            aux_start_ticks, _, _ = _serialize_source_start(
                item,
                desired_start_ticks=desired_aux_start,
                audio_grid=rate,
            )
            duration_ticks = item_end - item_start
            source_duration_ticks = fcp7_source_duration_ticks(item, aux_source_rate)
            if aux_start_ticks + duration_ticks > source_duration_ticks:
                raise _clip_error(
                    item,
                    "source_out_ticks",
                    aux_start_ticks + duration_ticks,
                    source_duration_ticks,
                    code="nle_export_integrity_error",
                    message="serialized range exceeds original Source duration",
                )
            try:
                result[item.logical_clip_id] = fcp7_frame_range(
                    source_in_ticks=aux_start_ticks,
                    source_out_ticks=aux_start_ticks + duration_ticks,
                    timeline_in_ticks=item_start,
                    timeline_out_ticks=item_end,
                    source_duration_ticks=source_duration_ticks,
                    sequence_rate=rate,
                    source_rate=aux_source_rate,
                )
            except NleHandoffError as error:
                raise _clip_error(
                    item,
                    "frame_range",
                    [aux_start_ticks, aux_start_ticks + duration_ticks],
                    str(error),
                ) from error

        if previous_projected_end != sequence_duration_ticks:
            raise _integrity_error(
                f"auxiliary track {track.track_id!r} does not cover the projected sequence"
            )

    return result


def project_fcp7_timing(timeline: NleHandoffTimeline) -> dict[str, Fcp7FrameRange]:
    """Project the exact frame fields both the FCP7 writer and merge guard use."""
    rate = timeline.frame_rate
    try:
        project_step = rate.ticks_per_frame
    except ValueError:
        project_step = None
    shared = (
        project_fcpxml_timing(timeline)
        if project_step == 2400 and all(
            clip.source_nominal_frame_rate is None
            or clip.source_nominal_frame_rate.ticks_per_frame == project_step
            for track in timeline.tracks for clip in track.clips
        )
        else None
    )
    if shared is not None:
        result: dict[str, Fcp7FrameRange] = {}
        for track in timeline.tracks:
            for clip in track.clips:
                timing = shared.for_clip(clip)
                start = timing.start_ticks // project_step
                result[clip.logical_clip_id] = Fcp7FrameRange(
                    start, start + timing.duration_ticks // project_step,
                    timing.timeline_in_ticks // project_step,
                    timing.timeline_out_ticks // project_step, None,
                )
    elif _can_project_fcp7_25p(timeline):
        result = _project_fcp7_25p_timing(timeline)
    else:
        result = {}
        for track in timeline.tracks:
            for clip in track.clips:
                source_rate = _source_rate_for_fcpxml(clip) or rate
                try:
                    result[clip.logical_clip_id] = fcp7_frame_range(
                        source_in_ticks=clip.source_in_ticks, source_out_ticks=clip.source_out_ticks,
                        timeline_in_ticks=clip.timeline_in_ticks, timeline_out_ticks=clip.timeline_out_ticks,
                        source_duration_ticks=fcp7_source_duration_ticks(clip, source_rate),
                        sequence_rate=rate, source_rate=source_rate,
                    )
                except NleHandoffError as error:
                    raise _clip_error(
                        clip, "frame_range", [clip.source_in_ticks, clip.source_out_ticks], str(error)
                    ) from error

    if project_step in {2400, 4800}:
        for track in timeline.auxiliary_tracks:
            for clip in track.clips:
                parent = next(
                    item for item in timeline.main_track.clips
                    if item.timeline_in_ticks <= clip.timeline_in_ticks
                    and clip.timeline_out_ticks <= item.timeline_out_ticks
                )
                source_rate = clip.source_nominal_frame_rate or rate
                parent_rate = parent.source_nominal_frame_rate or rate
                source_step = source_rate.ticks_per_frame
                parent_step = parent_rate.ticks_per_frame
                offsets = []
                for item, source_grid in ((clip, source_step), (parent, parent_step)):
                    frames = result[item.logical_clip_id]
                    offsets.append(
                        (frames.source_in - frames.timeline_in) * project_step
                        + (frames.mixed_rates_offset or 0) * source_grid
                        - (item.source_in_ticks - item.timeline_in_ticks)
                    )
                if {project_step, source_step, parent_step} <= {2400, 4800}:
                    _validate_sync(
                        clip, offsets[0] - offsets[1], project_rate=rate,
                        source_rate=source_rate,
                        parent_rate=parent_rate,
                    )
    return result


def fcp7_frame_range(
    *,
    source_in_ticks: int,
    source_out_ticks: int,
    timeline_in_ticks: int,
    timeline_out_ticks: int,
    source_duration_ticks: int,
    sequence_rate: RationalRate,
    source_rate: RationalRate,
) -> Fcp7FrameRange:
    """Map exact source boundaries to xmeml's sequence-rate in/out fields.

    Apple documents ``clipitem`` in/out points in sequence-rate units and uses
    ``mixedratesoffset`` to preserve the source-frame residual for mixed-rate
    footage.  Timeline start/end and clipitem duration stay on the sequence
    grid; the associated file's duration and rate stay on the source grid.
    """

    timeline_start = ticks_to_frame_boundary(timeline_in_ticks, sequence_rate)
    timeline_end = ticks_to_frame_boundary(timeline_out_ticks, sequence_rate)
    if timeline_end <= timeline_start:
        raise _error("a timeline clip quantizes to zero frames")

    source_start = ticks_to_exact_frame(
        source_in_ticks,
        source_rate,
        field="source in point",
    )
    source_end = ticks_to_exact_frame(
        source_out_ticks,
        source_rate,
        field="source out point",
    )
    source_duration = ticks_to_exact_frame(
        source_duration_ticks,
        source_rate,
        field="source duration",
    )
    if source_end <= source_start:
        raise _error("a source clip has a non-positive frame range")
    if source_end > source_duration:
        raise _error("a source clip exceeds the source duration")

    timeline_duration = timeline_end - timeline_start
    expected_timeline_duration = Fraction(
        (source_end - source_start) * sequence_rate.numerator * source_rate.denominator,
        source_rate.numerator * sequence_rate.denominator,
    )
    if (
        expected_timeline_duration.denominator != 1
        or expected_timeline_duration.numerator != timeline_duration
    ):
        raise _error("mixed-rate source duration is not representable on the sequence grid")

    source_frames_per_sequence_frame = Fraction(
        source_rate.numerator * sequence_rate.denominator,
        source_rate.denominator * sequence_rate.numerator,
    )
    sequence_source_position = Fraction(source_start, 1) / source_frames_per_sequence_frame
    sequence_source_start = (
        sequence_source_position.numerator // sequence_source_position.denominator
    )
    mixed_residual = (
        Fraction(source_start, 1) - sequence_source_start * source_frames_per_sequence_frame
    )
    if mixed_residual.denominator != 1:
        raise _error("mixed-rate source in point needs a fractional mixedratesoffset")
    sequence_source_end = sequence_source_start + timeline_duration
    if sequence_source_end * source_frames_per_sequence_frame + mixed_residual != source_end:
        raise _error("mixed-rate source range cannot preserve both source boundaries")

    rates_match = Fraction(source_rate.numerator, source_rate.denominator) == Fraction(
        sequence_rate.numerator,
        sequence_rate.denominator,
    )
    return Fcp7FrameRange(
        source_in=sequence_source_start,
        source_out=sequence_source_end,
        timeline_in=timeline_start,
        timeline_out=timeline_end,
        mixed_rates_offset=None if rates_match else mixed_residual.numerator,
    )
