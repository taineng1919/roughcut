"""Real synthetic 50p media and file-local XML readback."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest
from nle_synthetic_media import make_50p_movie
from nle_test_fixtures import build_partial_connected_child_timeline, build_timeline

from roughcut.adapters.fcp7_xml import write_fcp7_xml
from roughcut.adapters.fcpxml import write_fcpxml
from roughcut.adapters.ffprobe import probe_media
from roughcut.adapters.source_timecode import inspect_source_timecode
from roughcut.domain.nle_handoff import NleHandoffClip, NleHandoffError, NleHandoffGap
from roughcut.domain.time import TICKS_PER_SECOND, RationalRate

FRAME = 2_400


def _synthetic_timeline(tmp_path: Path, *, export_locators: Path | None = None):
    rate = RationalRate(50, 1)
    timeline = build_partial_connected_child_timeline(tmp_path)
    main, aux = timeline.main_track.clips[0], timeline.auxiliary_tracks[0].clips[0]
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None
    clips = []
    for index, original in enumerate((main, aux)):
        name = ("main.mov", "auxiliary.mov")[index]
        path = tmp_path / name
        make_50p_movie(path, auxiliary=index == 1)
        probe = probe_media(path, ffprobe_command=ffprobe)
        assert probe.duration_ticks == 607_200
        assert probe.video_duration_ticks == 600_000
        assert probe.audio_channels == 2
        origin = inspect_source_timecode(path, rate, ("video", "audio")).require_origin()
        assert origin == 432_004_800
        clips.append(replace(
            original, source_locator=(export_locators or tmp_path) / name,
            source_display_name=path.stem, source_nominal_frame_rate=rate, source_width=160,
            source_height=90, source_duration_ticks=probe.duration_ticks,
            source_video_duration_ticks=probe.video_duration_ticks, source_audio_channels=2,
            source_timecode_origin_ticks=origin,
            source_in_ticks=(11 * FRAME + 400) if index == 0 else (91 * FRAME + 1_600),
            source_out_ticks=(111 * FRAME + 400) if index == 0 else (151 * FRAME + 1_600),
            timeline_in_ticks=0 if index == 0 else 20 * FRAME,
            timeline_out_ticks=100 * FRAME if index == 0 else 80 * FRAME,
            alignment_residual_ticks=0 if index == 0 else 1_200,
        ))
    child = clips[1]
    aux_track = timeline.auxiliary_tracks[0]

    def gap(name: str, start: int, end: int) -> NleHandoffGap:
        return NleHandoffGap(name, start, end, aux_track.camera_id, aux_track.track_id)

    return replace(
        timeline, project_id="project_50p_synthetic", frame_rate=rate, duration_ticks=100 * FRAME,
        tracks=(
            replace(timeline.main_track, items=(clips[0],)),
            replace(aux_track, items=(gap("head", 0, 20 * FRAME), child, gap("tail", 80 * FRAME, 100 * FRAME))),
        ),
    )


def _parse_time(value: str) -> int:
    return int(Fraction(value.removesuffix("s")) * TICKS_PER_SECOND)


def test_50p_clip_coordinates_stereo_and_dtd(tmp_path: Path) -> None:
    samples = os.environ.get("ROUGHCUT_TEST_SAMPLE_OUT")
    timeline = _synthetic_timeline(
        tmp_path, export_locators=Path("/roughcut-synthetic-fixture") if samples else None,
    )
    fcp7_bytes, fcpxml_bytes = write_fcp7_xml(timeline), write_fcpxml(timeline)
    fcp7, modern = ET.fromstring(fcp7_bytes), ET.fromstring(fcpxml_bytes)
    assert fcp7.findtext("./sequence/duration") == "100"
    assert fcp7.findtext("./sequence/rate/timebase") == "50"
    assert {item.text for item in fcp7.findall(".//file/timecode/frame")} == {"180002"}
    assert {item.text for item in fcp7.findall(".//file/duration")} == {"250"}
    audio_tracks = fcp7.findall("./sequence/media/audio/track")
    assert len(audio_tracks) == 4
    assert [track.findtext("outputchannelindex") for track in audio_tracks] == ["1", "2", "1", "2"]
    assert [track.findtext("clipitem/sourcetrack/trackindex") for track in audio_tracks] == ["1", "2", "1", "2"]
    assert [track.findtext("clipitem/enabled") for track in audio_tracks] == ["TRUE", "TRUE", "FALSE", "FALSE"]
    assert [item.findtext("enabled") for item in fcp7.findall("./sequence/media/video/track/clipitem")] == ["TRUE", "TRUE"]

    parent = modern.find("./library/event/project/sequence/spine/asset-clip")
    assert parent is not None
    connected = parent.find("asset-clip")
    assert connected is not None
    assert parent.find("audio-channel-source").attrib == {"srcCh": "1, 2", "outCh": "L, R"}
    assert connected.find("audio-channel-source").attrib["enabled"] == "0"
    assert connected.get("srcEnable", "all") == "all"
    origin = 432_004_800
    readback = []
    for item, modern_item in zip(
        fcp7.findall("./sequence/media/video/track/clipitem"), (parent, connected), strict=True,
    ):
        fcp7_range = [int(item.findtext(key)) for key in ("start", "end", "in", "out")]
        duration = _parse_time(modern_item.attrib["duration"]) // FRAME
        source = (_parse_time(modern_item.attrib["start"]) - origin) // FRAME
        offset = _parse_time(modern_item.attrib["offset"])
        position = (offset if modern_item is parent else offset - _parse_time(parent.attrib["start"])) // FRAME
        assert fcp7_range == [position, position + duration, source, source + duration]
        assert fcp7_range[3] - fcp7_range[2] == fcp7_range[1] - fcp7_range[0]
        readback.append(fcp7_range)
    assert readback == [[0, 100, 11, 111], [20, 80, 92, 152]]
    assert abs((92 - (11 + 20)) * FRAME - (60 * FRAME + 1_200)) == 1_200

    dtd = os.environ.get("ROUGHCUT_TEST_FCPXML_DTD")
    if dtd:
        subprocess.run(["xmllint", "--nonet", "--noout", "--dtdvalid", dtd, "-"], input=fcpxml_bytes, check=True)
    if samples:
        folder = Path(samples)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "50p-synthetic.xml").write_bytes(fcp7_bytes)
        (folder / "50p-synthetic.fcpxml").write_bytes(fcpxml_bytes)
        (folder / "frame-readback.json").write_text(json.dumps({
            "project_fps": 50, "source_fps": 50, "tmcd_fps": 25,
            "video_frame_count": 250, "alignment_residual_ticks": 1200,
            "quantization_sync_error_ticks": 1200,
            "readback_fields": ["timeline_in", "timeline_out", "source_in", "source_out"],
            "FCP7_and_FCPXML": readback,
        }, indent=2) + "\n")


@pytest.mark.parametrize("writer", [write_fcp7_xml, write_fcpxml])
def test_50p_rejects_combined_sync_over_budget(tmp_path: Path, writer) -> None:
    timeline = _synthetic_timeline(tmp_path)
    track = timeline.auxiliary_tracks[0]
    child = track.clips[0]
    timeline = replace(timeline, tracks=(
        timeline.main_track,
        replace(track, items=tuple(
            replace(item, alignment_residual_ticks=1_201) if isinstance(item, NleHandoffClip) else item
            for item in track.items
        )),
    ))
    with pytest.raises(NleHandoffError) as caught:
        writer(timeline)
    assert caught.value.details == {
        "source_id": child.source_id, "clip_id": child.logical_clip_id,
        "field": "combined_sync_error_ticks", "actual": 2_401, "expected": 2_400,
    }


@pytest.mark.parametrize("writer", [write_fcp7_xml, write_fcpxml])
def test_50p_audio_tail_does_not_extend_playable_video(tmp_path: Path, writer) -> None:
    timeline = _synthetic_timeline(tmp_path)
    clip = replace(
        timeline.main_track.clips[0],
        source_in_ticks=599_400, source_out_ticks=601_800, timeline_out_ticks=FRAME,
    )
    timeline = replace(
        timeline, duration_ticks=FRAME, tracks=(replace(timeline.main_track, items=(clip,)),),
    )
    with pytest.raises(NleHandoffError) as caught:
        writer(timeline)
    assert caught.value.details == {
        "source_id": clip.source_id, "clip_id": clip.logical_clip_id,
        "field": "source_out_ticks", "actual": 602_400, "expected": 600_000,
    }


@pytest.mark.parametrize("project_fps,source_fps", [(25, 50), (50, 25)])
def test_25_50_mixed_rate_integral_single_camera_readback(
    tmp_path: Path, project_fps: int, source_fps: int
) -> None:
    base = build_timeline(tmp_path, multicam=False, rate=RationalRate(25, 1))
    clip = replace(base.main_track.clips[0], source_nominal_frame_rate=RationalRate(source_fps, 1))
    timeline = replace(
        base, frame_rate=RationalRate(project_fps, 1), duration_ticks=clip.timeline_out_ticks,
        tracks=(replace(base.main_track, items=(clip,)),),
    )
    legacy = ET.fromstring(write_fcp7_xml(timeline)).find("./sequence/media/video/track/clipitem")
    modern = ET.fromstring(write_fcpxml(timeline)).find("./library/event/project/sequence/spine/asset-clip")
    assert legacy is not None and modern is not None
    source_start = Fraction(legacy.findtext("in")) / project_fps
    source_start += Fraction(int(legacy.findtext("mixedratesoffset", "0")), source_fps)
    assert Fraction(modern.attrib["start"].removesuffix("s")) == source_start
    assert Fraction(modern.attrib["duration"].removesuffix("s")) == Fraction(
        int(legacy.findtext("end")) - int(legacy.findtext("start")), project_fps
    )
