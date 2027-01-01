"""Pure FCP7 XML/xmeml v5 serialization for a validated handoff timeline."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from typing import cast

from roughcut.adapters.nle_clip_organization import coalesce_nle_clips
from roughcut.adapters.nle_time import (
    Fcp7FrameRange,
    fcp7_rate,
    fcp7_source_duration_ticks,
    project_fcp7_timing,
    ticks_to_exact_frame,
    ticks_to_frame_boundary,
)
from roughcut.domain.nle_handoff import (
    FCP7_XML_EXPORT_PROFILE,
    NleHandoffClip,
    NleHandoffError,
    NleHandoffTimeline,
    NleHandoffTrack,
    NlePathRewrite,
    format_clip_media_uri,
)
from roughcut.domain.time import RationalRate

FCP7_XML_VERSION = "5"


def write_fcp7_xml(
    timeline: NleHandoffTimeline,
    *,
    path_rewrite: NlePathRewrite | None = None,
) -> bytes:
    """Return deterministic xmeml v5 bytes without reading project state."""

    if FCP7_XML_EXPORT_PROFILE != "roughcut_fcp7_xml_xmeml_v5":
        raise ValueError("FCP7 XML export profile identity changed")
    timeline, clip_members = coalesce_nle_clips(timeline, route="fcp7_xml")
    rate = fcp7_rate(timeline.frame_rate)
    sources = _source_catalog(timeline)
    root = ET.Element("xmeml", {"version": FCP7_XML_VERSION})
    sequence = ET.SubElement(root, "sequence", {"id": f"sequence-{timeline.project_id}"})
    _text(sequence, "name", "Roughcut editable handoff")
    _text(
        sequence, "duration", ticks_to_frame_boundary(timeline.duration_ticks, timeline.frame_rate)
    )
    _add_rate(sequence, rate.timebase, rate.ntsc)
    timecode = ET.SubElement(sequence, "timecode")
    _add_rate(timecode, rate.timebase, rate.ntsc)
    _text(timecode, "string", "00:00:00:00")
    _text(timecode, "frame", 0)
    _text(timecode, "displayformat", "NDF")

    media = ET.SubElement(sequence, "media")
    video_tracks = [track for track in timeline.tracks if "video" in track.media_types]
    audio_tracks = [track for track in timeline.tracks if "audio" in track.media_types]
    video = ET.SubElement(media, "video") if video_tracks else None
    audio = ET.SubElement(media, "audio") if audio_tracks else None
    if video is not None:
        _add_video_format(video, timeline, rate.timebase, rate.ntsc)

    source_definitions: set[str] = set()
    group_indexes = _group_indexes(timeline)
    video_layout = [(track, "video", 1) for track in video_tracks]
    audio_layout = [
        (track, "audio", channel)
        for track in audio_tracks
        for channel in range(1, max(
            (clip.source_audio_channels or 1 for clip in track.clips if "audio" in clip.media_types),
            default=1,
        ) + 1)
    ]
    clip_links: dict[str, list[tuple[str, int, int, int]]] = {}
    for layout in (video_layout, audio_layout):
        for index, (track, media_type, channel) in enumerate(layout, start=1):
            for clip_index, clip in enumerate(_channel_clips(track, media_type, channel), start=1):
                clip_links.setdefault(clip.logical_clip_id, []).append(
                    (media_type, channel, index, clip_index)
                )
    timings = project_fcp7_timing(timeline)
    output_channels = max((channel for _, _, channel in audio_layout), default=0)
    if audio is not None and output_channels >= 2:
        _text(audio, "numOutputChannels", output_channels)
        outputs = ET.SubElement(audio, "outputs")
        for index in range(1, output_channels + 1):
            group = ET.SubElement(outputs, "group")
            _text(group, "index", index)
            _text(group, "numchannels", 1)
            _text(group, "downmix", 0)
            _text(ET.SubElement(group, "channel"), "index", index)
    for parent, layout in ((video, video_layout), (audio, audio_layout)):
        if parent is None:
            continue
        for track, media_type, channel in layout:
            output_track = ET.SubElement(parent, "track")
            _add_track_items(
                output_track, track, media_type=media_type, channel=channel,
                rate_timebase=rate.timebase, rate_ntsc=rate.ntsc,
                timeline=timeline, sources=sources, source_definitions=source_definitions,
                group_indexes=group_indexes, clip_links=clip_links, clip_members=clip_members,
                timings=timings, path_rewrite=path_rewrite,
            )
            if media_type == "audio":
                _text(output_track, "outputchannelindex", channel)

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="utf-8", short_empty_elements=True)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + cast(bytes, body) + b"\n"


def _add_track_items(
    parent: ET.Element,
    track: NleHandoffTrack,
    *,
    media_type: str,
    channel: int,
    rate_timebase: int,
    rate_ntsc: bool,
    timeline: NleHandoffTimeline,
    sources: dict[str, NleHandoffClip],
    source_definitions: set[str],
    group_indexes: dict[str, int],
    clip_links: dict[str, list[tuple[str, int, int, int]]],
    clip_members: dict[str, tuple[str, ...]],
    timings: dict[str, Fcp7FrameRange],
    path_rewrite: NlePathRewrite | None = None,
) -> None:
    for clip in _channel_clips(track, media_type, channel):
        frame_range = timings[clip.logical_clip_id]
        item_id = _item_id(media_type, clip.logical_clip_id, channel)
        item = ET.SubElement(parent, "clipitem", {"id": item_id})
        _text(item, "name", clip.source_display_name)
        _text(item, "duration", frame_range.timeline_out - frame_range.timeline_in)
        _add_rate(item, rate_timebase, rate_ntsc)
        _text(item, "enabled", "FALSE" if media_type == "audio" and track.role == "auxiliary" else "TRUE")
        _text(item, "in", frame_range.source_in)
        _text(item, "out", frame_range.source_out)
        _text(item, "start", frame_range.timeline_in)
        _text(item, "end", frame_range.timeline_out)
        if frame_range.mixed_rates_offset is not None:
            _text(item, "mixedratesoffset", frame_range.mixed_rates_offset)
        logginginfo = ET.SubElement(item, "logginginfo")
        _text(
            logginginfo, "lognote",
            f"{','.join(clip_members[clip.logical_clip_id])} | {clip.camera_id} | {clip.source_id}",
        )
        if clip.source_id not in source_definitions:
            _add_file_definition(
                item,
                sources[clip.source_id],
                timeline,
                path_rewrite=path_rewrite,
            )
            source_definitions.add(clip.source_id)
        else:
            ET.SubElement(item, "file", {"id": f"file-{clip.source_id}"})
        sourcetrack = ET.SubElement(item, "sourcetrack")
        _text(sourcetrack, "mediatype", media_type)
        _text(sourcetrack, "trackindex", 1 if clip.source_audio_channels == 1 else channel)
        _add_links(
            item,
            clip,
            group_index=group_indexes[clip.logical_clip_id],
            links=clip_links[clip.logical_clip_id],
        )


def _add_links(
    parent: ET.Element,
    clip: NleHandoffClip,
    *,
    group_index: int,
    links: list[tuple[str, int, int, int]],
) -> None:
    for media_type, channel, track_index, clip_index in links:
        link = ET.SubElement(parent, "link")
        _text(link, "linkclipref", _item_id(media_type, clip.logical_clip_id, channel))
        _text(link, "mediatype", media_type)
        _text(link, "trackindex", track_index)
        _text(link, "clipindex", clip_index)
        _text(link, "groupindex", group_index)


def _add_file_definition(
    parent: ET.Element,
    clip: NleHandoffClip,
    timeline: NleHandoffTimeline,
    *,
    path_rewrite: NlePathRewrite | None = None,
) -> None:
    file_element = ET.SubElement(parent, "file", {"id": f"file-{clip.source_id}"})
    _text(file_element, "name", clip.source_display_name)
    source_rate = _source_rate(clip, timeline)
    source_fcp7_rate = fcp7_rate(source_rate)
    _add_rate(file_element, source_fcp7_rate.timebase, source_fcp7_rate.ntsc)
    duration_frames = ticks_to_exact_frame(
        fcp7_source_duration_ticks(clip, source_rate), source_rate, field="source duration",
    )
    _text(file_element, "duration", duration_frames)
    _text(file_element, "pathurl", format_clip_media_uri(clip, path_rewrite=path_rewrite))
    if clip.source_timecode_origin_ticks and not source_fcp7_rate.ntsc:
        frame = ticks_to_exact_frame(
            clip.source_timecode_origin_ticks, source_rate, field="source timecode origin"
        )
        seconds, ff = divmod(frame, source_fcp7_rate.timebase)
        minutes, ss = divmod(seconds, 60)
        hh, mm = divmod(minutes, 60)
        timecode = ET.SubElement(file_element, "timecode")
        _add_rate(timecode, source_fcp7_rate.timebase, source_fcp7_rate.ntsc)
        _text(timecode, "string", f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}")
        _text(timecode, "frame", frame)
        _text(timecode, "displayformat", "NDF")
    media = ET.SubElement(file_element, "media")
    if "video" in clip.media_types:
        video = ET.SubElement(media, "video")
        characteristics = ET.SubElement(video, "samplecharacteristics")
        if clip.source_width is None or clip.source_height is None:
            raise _error("video Source dimensions are unavailable")
        _text(characteristics, "width", clip.source_width)
        _text(characteristics, "height", clip.source_height)
        _text(characteristics, "pixelaspectratio", "square")
        _text(characteristics, "fielddominance", "none")
        _add_rate(characteristics, source_fcp7_rate.timebase, source_fcp7_rate.ntsc)
    if "audio" in clip.media_types:
        audio = ET.SubElement(media, "audio")
        characteristics = ET.SubElement(audio, "samplecharacteristics")
        if clip.source_audio_sample_rate is not None:
            _text(characteristics, "samplerate", clip.source_audio_sample_rate)
        if clip.source_audio_channels is not None:
            _text(audio, "channelcount", clip.source_audio_channels)


def _add_video_format(
    parent: ET.Element,
    timeline: NleHandoffTimeline,
    rate_timebase: int,
    rate_ntsc: bool,
) -> None:
    format_element = ET.SubElement(parent, "format")
    characteristics = ET.SubElement(format_element, "samplecharacteristics")
    _text(characteristics, "width", timeline.video_width)
    _text(characteristics, "height", timeline.video_height)
    _text(characteristics, "pixelaspectratio", "square")
    _text(characteristics, "fielddominance", "none")
    _add_rate(characteristics, rate_timebase, rate_ntsc)


def _add_rate(parent: ET.Element, timebase: int, ntsc: bool) -> None:
    rate = ET.SubElement(parent, "rate")
    _text(rate, "timebase", timebase)
    _text(rate, "ntsc", "TRUE" if ntsc else "FALSE")


def _text(parent: ET.Element, tag: str, value: object) -> None:
    child = ET.SubElement(parent, tag)
    child.text = str(value)


def _source_rate(clip: NleHandoffClip, timeline: NleHandoffTimeline) -> RationalRate:
    if "video" in clip.media_types:
        if clip.source_is_vfr:
            raise _error("variable-frame-rate video Source is unsupported")
        if clip.source_nominal_frame_rate is None:
            raise _error("video Source nominal frame rate is unavailable")
        return clip.source_nominal_frame_rate
    return clip.source_nominal_frame_rate or timeline.frame_rate


def _error(message: str) -> NleHandoffError:
    return NleHandoffError("nle_export_rate_unsupported", f"Roughcut FCP7 XML {message}")


def _source_catalog(timeline: NleHandoffTimeline) -> dict[str, NleHandoffClip]:
    catalog: dict[str, NleHandoffClip] = {}
    for clip in _all_clips(timeline):
        catalog.setdefault(clip.source_id, clip)
    return catalog


def _all_clips(timeline: NleHandoffTimeline) -> Iterable[NleHandoffClip]:
    for track in timeline.tracks:
        yield from track.clips


def _group_indexes(timeline: NleHandoffTimeline) -> dict[str, int]:
    indexes: dict[str, int] = {}
    for index, clip in enumerate(_all_clips(timeline), start=1):
        indexes.setdefault(clip.logical_clip_id, index)
    return indexes


def _channel_clips(
    track: NleHandoffTrack, media_type: str, channel: int
) -> Iterable[NleHandoffClip]:
    return (
        clip for clip in track.clips
        if media_type in clip.media_types
        and (
            media_type == "video"
            or channel <= (clip.source_audio_channels or 1)
            # A second output track exists here because this logical track
            # also plays multichannel audio. Send known mono to both L and R.
            or (channel == 2 and clip.source_audio_channels == 1)
        )
    )


def _item_id(media_type: str, logical_clip_id: str, channel: int) -> str:
    prefix = media_type if channel == 1 else f"{media_type}-ch{channel}"
    value = f"{prefix}-{logical_clip_id}"
    if len(value) <= 128:
        return value
    digest = hashlib.sha256(logical_clip_id.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}-{digest}"
