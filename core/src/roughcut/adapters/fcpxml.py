"""Pure FCPXML 1.14 serialization for a validated NLE handoff timeline."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterable
from typing import cast

from roughcut.adapters.nle_clip_organization import coalesce_nle_clips
from roughcut.adapters.nle_time import (
    FcpxmlClipTiming,
    fcpxml_time,
    frame_duration,
    project_fcpxml_timing,
)
from roughcut.domain.nle_handoff import (
    FCPXML_EXPORT_PROFILE,
    NleHandoffClip,
    NleHandoffError,
    NleHandoffTimeline,
    NlePathRewrite,
    format_clip_media_uri,
)
from roughcut.domain.time import RationalRate

FCPXML_VERSION = "1.14"
FCPXML_DAVINCI_VERSION = "1.10"
FCPXML_AUDIO_ONLY_FORMAT_ID = "format-audio-only"
FCPXML_CUSTOM_FORMAT_NAME = "FFVideoFormatRateUndefined"

_DAVINCI_STANDARD_FPS_TAGS: dict[tuple[int, int], str] = {
    (24_000, 1_001): "2398",
    (24, 1): "24",
    (25, 1): "25",
    (30_000, 1_001): "2997",
    (30, 1): "30",
    (50, 1): "50",
    (60_000, 1_001): "5994",
    (60, 1): "60",
}
_DAVINCI_PREDEFINED_PREFIXES: dict[tuple[int, int], str] = {
    (1280, 720): "FFVideoFormat720p",
    (1920, 1080): "FFVideoFormat1080p",
    (2048, 1080): "FFVideoFormat2048x1080p",
    (3840, 2160): "FFVideoFormat3840x2160p",
    (4096, 2160): "FFVideoFormat4096x2160p",
}


def write_fcpxml(
    timeline: NleHandoffTimeline,
    *,
    fcpxml_version: str = FCPXML_VERSION,
    mixed_rate_mode: bool = False,
    path_rewrite: NlePathRewrite | None = None,
) -> bytes:
    """Return deterministic FCPXML bytes without reading project state."""

    if FCPXML_EXPORT_PROFILE != "roughcut_fcpxml_1_14":
        raise ValueError("FCPXML export profile identity changed")
    if fcpxml_version not in {FCPXML_VERSION, FCPXML_DAVINCI_VERSION}:
        raise _error(f"unsupported FCPXML version {fcpxml_version!r}")
    timeline, clip_members = coalesce_nle_clips(
        timeline, route="fcpxml", mixed_rate_mode=mixed_rate_mode,
    )
    is_davinci = fcpxml_version == FCPXML_DAVINCI_VERSION
    sources = _source_catalog(timeline, exclude_placeholders=is_davinci)
    timing = project_fcpxml_timing(timeline, mixed_rate_mode=mixed_rate_mode)
    project_format_id = _project_format_id(timeline)
    source_formats = _source_format_catalog(sources)
    root = ET.Element("fcpxml", {"version": fcpxml_version})
    resources = ET.SubElement(root, "resources")
    project_format_attrs = {
        "id": project_format_id,
        "name": (
            _davinci_format_name(timeline.video_width, timeline.video_height, timeline.frame_rate)
            if is_davinci
            else _format_name(timeline)
        ),
        "frameDuration": frame_duration(timeline.frame_rate),
        "width": str(timeline.video_width),
        "height": str(timeline.video_height),
    }
    if not is_davinci:
        project_format_attrs["colorSpace"] = "1-1-1 (Rec. 709)"
    ET.SubElement(resources, "format", project_format_attrs)
    for format_key in sorted(source_formats):
        source_width, source_height, numerator, denominator = format_key
        source_rate = RationalRate(numerator, denominator)
        ET.SubElement(
            resources,
            "format",
            {
                "id": source_formats[format_key],
                "name": (
                    _davinci_format_name(source_width, source_height, source_rate)
                    if is_davinci
                    else _source_format_name(source_width, source_height, source_rate)
                ),
                "frameDuration": frame_duration(source_rate),
                "width": str(source_width),
                "height": str(source_height),
            },
        )
    if any(
        "audio" in clip.media_types and "video" not in clip.media_types for clip in sources.values()
    ):
        ET.SubElement(
            resources,
            "format",
            {"id": FCPXML_AUDIO_ONLY_FORMAT_ID, "name": "FFFrameRateUndefined"},
        )
    for source_id in sorted(sources):
        clip = sources[source_id]
        media_types = set(clip.media_types)
        attributes = {
            "id": f"asset-{source_id}",
            "name": clip.source_display_name,
        }
        if not is_davinci:
            attributes["uid"] = source_id
        attributes["start"] = fcpxml_time(clip.source_timecode_origin_ticks)
        attributes["duration"] = fcpxml_time(clip.playable_source_duration_ticks)
        if is_davinci:
            if "video" in media_types:
                attributes["hasVideo"] = "1"
            if "audio" in media_types:
                attributes["hasAudio"] = "1"
        else:
            attributes["hasVideo"] = "1" if "video" in media_types else "0"
            attributes["hasAudio"] = "1" if "audio" in media_types else "0"
        if "video" in media_types:
            attributes["format"] = source_formats[_source_format_key(clip)]
        elif "audio" in media_types:
            attributes["format"] = FCPXML_AUDIO_ONLY_FORMAT_ID
        if "audio" in media_types and clip.source_audio_sample_rate is not None:
            attributes["audioRate"] = str(clip.source_audio_sample_rate)
        if "audio" in media_types and clip.source_audio_channels is not None:
            attributes["audioSources"] = "1"
            attributes["audioChannels"] = str(clip.source_audio_channels)
        asset = ET.SubElement(resources, "asset", attributes)
        ET.SubElement(
            asset,
            "media-rep",
            {
                "kind": "original-media",
                "src": format_clip_media_uri(clip, path_rewrite=path_rewrite),
            },
        )

    library = ET.SubElement(root, "library")
    event = ET.SubElement(library, "event", {"name": "Roughcut NLE handoff"})
    project = ET.SubElement(event, "project", {"name": "Roughcut editable handoff"})
    sequence_attrs = {
        "format": project_format_id,
        "duration": fcpxml_time(timing.sequence_duration_ticks),
        "tcStart": "0s",
        "tcFormat": "NDF",
    }
    if is_davinci:
        sequence_attrs["audioLayout"] = "stereo"
        sequence_attrs["audioRate"] = _davinci_audio_rate(timeline.audio_sample_rate)
    sequence = ET.SubElement(project, "sequence", sequence_attrs)
    spine = ET.SubElement(sequence, "spine")
    main_clips = timeline.main_track.clips
    for main_clip in main_clips:
        main_timing = timing.for_clip(main_clip)
        if is_davinci and main_clip.is_placeholder:
            gap_element = _placeholder_gap(
                main_clip,
                timing=main_timing,
                timeline_frame_rate=timeline.frame_rate,
                logical_clip_ids=clip_members[main_clip.logical_clip_id],
            )
            marker_element = gap_element.find("marker")
            insert_index = len(gap_element) if marker_element is None else list(gap_element).index(marker_element)
            for lane, track in enumerate(timeline.auxiliary_tracks, start=1):
                for auxiliary_clip in track.clips:
                    if auxiliary_clip.is_placeholder or not _contained_by(auxiliary_clip, main_clip):
                        continue
                    aux_timing = timing.for_clip(auxiliary_clip)
                    gap_element.insert(
                        insert_index,
                        _asset_clip(
                            auxiliary_clip,
                            timing=aux_timing,
                            format_id=_clip_format_id(auxiliary_clip, source_formats),
                            include_lane=True,
                            lane=lane,
                            parent_origin_ticks=0,
                            offset_override_ticks=aux_timing.timeline_in_ticks - main_timing.timeline_in_ticks,
                            logical_clip_ids=clip_members[auxiliary_clip.logical_clip_id],
                            is_davinci=True,
                        ),
                    )
                    insert_index += 1
            spine.append(gap_element)
            continue

        main_element = _asset_clip(
            main_clip,
            timing=main_timing,
            format_id=_clip_format_id(main_clip, source_formats),
            include_lane=False,
            logical_clip_ids=clip_members[main_clip.logical_clip_id],
            is_davinci=is_davinci,
        )
        spine.append(main_element)
        for lane, track in enumerate(timeline.auxiliary_tracks, start=1):
            for auxiliary_clip in track.clips:
                if is_davinci and auxiliary_clip.is_placeholder:
                    continue
                if _contained_by(auxiliary_clip, main_clip):
                    main_element.append(
                        _asset_clip(
                            auxiliary_clip,
                            timing=timing.for_clip(auxiliary_clip),
                            format_id=_clip_format_id(auxiliary_clip, source_formats),
                            include_lane=True,
                            lane=lane,
                            parent_origin_ticks=main_clip.source_timecode_origin_ticks,
                            logical_clip_ids=clip_members[auxiliary_clip.logical_clip_id],
                            is_davinci=is_davinci,
                        )
                    )
        _add_audio_channels(main_element, main_clip, mute=False)

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="utf-8", short_empty_elements=True)
    return (
        b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + cast(bytes, body) + b"\n"
    )


def _asset_clip(
    clip: NleHandoffClip,
    *,
    timing: FcpxmlClipTiming,
    format_id: str,
    include_lane: bool,
    logical_clip_ids: tuple[str, ...],
    lane: int | None = None,
    parent_origin_ticks: int = 0,
    offset_override_ticks: int | None = None,
    is_davinci: bool = False,
) -> ET.Element:
    offset_ticks = (
        timing.offset_ticks + parent_origin_ticks
        if offset_override_ticks is None
        else offset_override_ticks
    )
    attributes = {
        "name": clip.source_display_name,
        "ref": f"asset-{clip.source_id}",
        "format": format_id,
        "offset": fcpxml_time(offset_ticks),
        "start": fcpxml_time(timing.start_ticks + clip.source_timecode_origin_ticks),
        "duration": fcpxml_time(timing.duration_ticks),
    }
    if is_davinci:
        attributes["tcFormat"] = "DF" if clip.source_timecode_is_drop_frame else "NDF"
    if include_lane:
        if lane is None or lane < 1:
            raise ValueError("connected FCPXML clip requires a positive lane")
        attributes["lane"] = str(lane)
    if "audio" in clip.media_types and not is_davinci:
        attributes["audioRole"] = "dialogue"
    element = ET.Element("asset-clip", attributes)
    note = ET.SubElement(element, "note")
    note.text = f"{','.join(logical_clip_ids)} | {clip.camera_id} | {clip.source_id}"
    if include_lane:
        if is_davinci:
            if "audio" in clip.media_types:
                ET.SubElement(element, "adjust-volume", {"amount": "-96dB"})
        else:
            _add_audio_channels(element, clip, mute=True)
    return element


def _placeholder_gap(
    clip: NleHandoffClip,
    *,
    timing: FcpxmlClipTiming,
    timeline_frame_rate: RationalRate,
    logical_clip_ids: tuple[str, ...],
) -> ET.Element:
    raw_label = clip.placeholder_display_text or clip.source_display_name
    full_label = _single_line_label(raw_label) or clip.source_display_name
    short_label = _single_line_label(raw_label, max_len=60) or clip.source_display_name
    gap = ET.Element(
        "gap",
        {
            "name": f"【占位】{short_label}",
            "offset": fcpxml_time(timing.timeline_in_ticks),
            "start": "0s",
            "duration": fcpxml_time(timing.duration_ticks),
        },
    )
    ET.SubElement(
        gap,
        "marker",
        {
            "start": "0s",
            "duration": frame_duration(timeline_frame_rate),
            "value": f"【占位】{full_label} | {','.join(logical_clip_ids)}",
        },
    )
    return gap


def _single_line_label(text: str, *, max_len: int | None = None) -> str:
    collapsed = " ".join(text.split())
    if max_len is not None and len(collapsed) > max_len:
        return collapsed[: max_len - 1].rstrip() + "…"
    return collapsed


def _davinci_format_name(width: int, height: int, rate: RationalRate) -> str:
    fps_tag = _DAVINCI_STANDARD_FPS_TAGS.get((rate.numerator, rate.denominator))
    prefix = _DAVINCI_PREDEFINED_PREFIXES.get((width, height))
    if fps_tag is not None and prefix is not None:
        return f"{prefix}{fps_tag}"
    return FCPXML_CUSTOM_FORMAT_NAME


def _davinci_audio_rate(sample_rate: int) -> str:
    if sample_rate % 1000 == 0:
        return f"{sample_rate // 1000}k"
    return f"{sample_rate / 1000:g}k"


def _add_audio_channels(element: ET.Element, clip: NleHandoffClip, *, mute: bool) -> None:
    if "audio" not in clip.media_types or (not mute and clip.source_audio_channels != 2):
        return
    count = clip.source_audio_channels or 1
    attributes = {"srcCh": ", ".join(str(index) for index in range(1, count + 1))}
    if count == 2:
        attributes["outCh"] = "L, R"
    if mute:
        attributes["enabled"] = "0"
    ET.SubElement(element, "audio-channel-source", attributes)


def _source_catalog(
    timeline: NleHandoffTimeline, *, exclude_placeholders: bool = False
) -> dict[str, NleHandoffClip]:
    catalog: dict[str, NleHandoffClip] = {}
    for clip in _all_clips(timeline):
        if exclude_placeholders and clip.is_placeholder:
            continue
        catalog.setdefault(clip.source_id, clip)
    return catalog


def _clip_format_id(
    clip: NleHandoffClip,
    source_formats: dict[tuple[int, int, int, int], str],
) -> str:
    if "video" in clip.media_types:
        return source_formats[_source_format_key(clip)]
    return FCPXML_AUDIO_ONLY_FORMAT_ID


def _source_format_catalog(
    sources: dict[str, NleHandoffClip],
) -> dict[tuple[int, int, int, int], str]:
    keys = {_source_format_key(clip) for clip in sources.values() if "video" in clip.media_types}
    return {key: _source_format_id(key) for key in sorted(keys)}


def _source_format_key(clip: NleHandoffClip) -> tuple[int, int, int, int]:
    if clip.source_is_vfr:
        raise _error("variable-frame-rate video Source is unsupported")
    if (
        clip.source_width is None
        or clip.source_height is None
        or clip.source_nominal_frame_rate is None
    ):
        raise _error("video Source format metadata is unavailable")
    return (
        clip.source_width,
        clip.source_height,
        clip.source_nominal_frame_rate.numerator,
        clip.source_nominal_frame_rate.denominator,
    )


def _source_format_id(key: tuple[int, int, int, int]) -> str:
    width, height, numerator, denominator = key
    return f"format-source-{width}x{height}-{numerator}-{denominator}"


def _source_format_name(width: int, height: int, rate: RationalRate) -> str:
    return f"RoughcutSourceFormat{width}x{height}-{rate.numerator}_{rate.denominator}"


def _error(message: str) -> NleHandoffError:
    return NleHandoffError("nle_export_rate_unsupported", f"Roughcut FCPXML {message}")


def _all_clips(timeline: NleHandoffTimeline) -> Iterable[NleHandoffClip]:
    for track in timeline.tracks:
        yield from track.clips


def _contained_by(clip: NleHandoffClip, parent: NleHandoffClip) -> bool:
    return (
        parent.timeline_in_ticks <= clip.timeline_in_ticks
        and clip.timeline_out_ticks <= parent.timeline_out_ticks
    )


def _project_format_id(timeline: NleHandoffTimeline) -> str:
    return (
        f"format-{timeline.video_width}x{timeline.video_height}-"
        f"{timeline.frame_rate.numerator}-{timeline.frame_rate.denominator}"
    )


def _format_name(timeline: NleHandoffTimeline) -> str:
    return (
        f"RoughcutFormat{timeline.video_width}x{timeline.video_height}-"
        f"{timeline.frame_rate.numerator}_{timeline.frame_rate.denominator}"
    )
