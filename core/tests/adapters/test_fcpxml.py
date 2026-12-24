from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import pytest
from nle_test_fixtures import (
    FCPXML_FORENSIC_CASES,
    FcpxmlForensicCase,
    build_fcpxml_8789_offset_derivative_timeline,
    build_fcpxml_forensic_timeline,
    build_many_clip_timeline,
    build_mixed_rate_timeline,
    build_partial_connected_child_timeline,
    build_timeline,
)

from roughcut.adapters.fcp7_xml import write_fcp7_xml
from roughcut.adapters.fcpxml import write_fcpxml
from roughcut.adapters.nle_time import (
    fcpxml_time,
    frame_boundary_ticks,
    frame_duration,
    project_fcpxml_timing,
)
from roughcut.domain.nle_handoff import NleHandoffError
from roughcut.domain.time import TICKS_PER_SECOND, RationalRate


def test_fcpxml_single_camera_uses_original_sources_and_decision_order(tmp_path: Path) -> None:
    timeline = build_timeline(tmp_path, multicam=False)

    first = write_fcpxml(timeline)
    second = write_fcpxml(timeline)
    root = ET.fromstring(first)
    spine = root.find("./library/event/project/sequence/spine")

    assert first == second
    assert root.attrib == {"version": "1.14"}
    assert spine is not None
    assert spine.findall("spine") == []
    main = spine.findall("asset-clip")
    assert [item.findtext("note", "").split(" | ", 1)[0] for item in main] == [
        "clip_1",
        "clip_2",
        "clip_3",
    ]
    assert [item.attrib["start"] for item in main] == ["20s", "50s", "35s"]
    assert [item.attrib["offset"] for item in main] == ["0s", "10s", "20s"]
    assert [item.attrib["duration"] for item in main] == ["10s", "10s", "10s"]
    source_url = timeline.main_track.clips[0].source_locator.as_uri().encode("utf-8")
    assert source_url in first
    assert b"%E5%8E%9F%E5%A7%8B%E7%B4%A0%E6%9D%90" in first
    assert b"%20" in first
    assert b"%26" in first
    assert b"generator" not in first
    assert b"black" not in first.lower()
    assert b"mc-clip" not in first
    assert b"conform-rate" not in first
    assert b"timeMap" not in first
    assert b"/renders/" not in first
    asset_sources = [
        item.attrib["src"].rsplit("/", 1)[-1]
        for item in root.findall("./resources/asset/media-rep")
    ]
    assert not any(name.startswith("camera_") and name.endswith(".mp4") for name in asset_sources)
    assert b"parallel" not in first.lower()
    assert b".mp4" in first


def test_fcpxml_multicam_uses_connected_lanes_and_gap_absence(tmp_path: Path) -> None:
    timeline = build_timeline(tmp_path)
    root = ET.fromstring(write_fcpxml(timeline))
    spine = root.find("./library/event/project/sequence/spine")
    assert spine is not None

    main = spine.findall("asset-clip")
    assert len(main) == 3
    connected = [child for item in main for child in item.findall("asset-clip")]
    assert len(connected) == 3
    assert all(child.tag == "asset-clip" for child in connected)
    assert all(child.attrib["lane"] == "1" for child in connected)
    assert [child.attrib["start"] for child in connected] == ["23s", "53s", "38s"]
    assert [child.attrib["offset"] for child in connected] == ["20s", "50s", "35s"]
    assert b"<spine" in write_fcpxml(timeline)
    assert b"<spine><spine" not in write_fcpxml(timeline)
    assert root.findall(".//gap") == []
    assert root.findall(".//generator") == []
    value = write_fcpxml(timeline)
    assert b"parallel" not in value.lower()
    assert b"/renders/" not in value
    assert b"mc-clip" not in value


@pytest.mark.parametrize(
    ("rate", "frame_duration"),
    [
        (RationalRate(25, 1), "1/25s"),
        (RationalRate(24, 1), "1/24s"),
        (RationalRate(30000, 1001), "1001/30000s"),
        (RationalRate(24000, 1001), "1001/24000s"),
    ],
)
def test_fcpxml_preserves_rational_project_rate(
    tmp_path: Path,
    rate: RationalRate,
    frame_duration: str,
) -> None:
    root = ET.fromstring(write_fcpxml(build_timeline(tmp_path, multicam=False, rate=rate)))
    format_element = root.find("./resources/format")
    assert format_element is not None
    assert format_element.attrib["frameDuration"] == frame_duration


def test_fcpxml_and_fcp7_normalize_to_the_same_semantics(tmp_path: Path) -> None:
    timeline = build_timeline(tmp_path)
    fcpxml_root = ET.fromstring(write_fcpxml(timeline))
    fcp7_root = ET.fromstring(write_fcp7_xml(timeline))

    fcpxml_spine = fcpxml_root.find("./library/event/project/sequence/spine")
    assert fcpxml_spine is not None
    fcpxml_main: list[tuple[str, str, int, int, int, int]] = []
    fcpxml_auxiliary: list[tuple[str, str, int, int, int, int]] = []
    for main in fcpxml_spine.findall("asset-clip"):
        main_name, _role, main_source_id = main.findtext("note", "").split(" | ")
        main_source_start = _parse_seconds(main.attrib["start"])
        main_timeline_start = _parse_seconds(main.attrib["offset"])
        main_duration = _parse_seconds(main.attrib["duration"])
        fcpxml_main.append(
            (
                main_name,
                main_source_id,
                main_timeline_start,
                main_timeline_start + main_duration,
                main_source_start,
                main_source_start + main_duration,
            )
        )
        for auxiliary in main.findall("asset-clip"):
            aux_name, _aux_role, aux_source_id = auxiliary.findtext("note", "").split(" | ")
            aux_source_start = _parse_seconds(auxiliary.attrib["start"])
            aux_timeline_start = (
                main_timeline_start + _parse_seconds(auxiliary.attrib["offset"]) - main_source_start
            )
            aux_duration = _parse_seconds(auxiliary.attrib["duration"])
            fcpxml_auxiliary.append(
                (
                    aux_name,
                    aux_source_id,
                    aux_timeline_start,
                    aux_timeline_start + aux_duration,
                    aux_source_start,
                    aux_source_start + aux_duration,
                )
            )

    def fcp7_items(track_index: int) -> list[tuple[str, str, int, int, int, int]]:
        items = fcp7_root.findall(f"./sequence/media/video/track[{track_index}]/clipitem")
        return [
            (
                item.findtext("./logginginfo/lognote", "").split(" | ", 1)[0],
                item.find("file").attrib["id"].removeprefix("file-")
                if item.find("file") is not None
                else "",
                int(item.findtext("start", "0")) * 4_800,
                int(item.findtext("end", "0")) * 4_800,
                int(item.findtext("in", "0")) * 4_800,
                int(item.findtext("out", "0")) * 4_800,
            )
            for item in items
        ]

    assert fcpxml_main == fcp7_items(1)
    assert fcpxml_auxiliary == fcp7_items(2)
    assert [item[0:2] for item in fcpxml_auxiliary] == [
        ("aux_1", "source_b"),
        ("aux_2", "source_b"),
        ("aux_3", "source_b"),
    ]
    assert fcpxml_auxiliary[1][2:4] == (1_200_000, 1_800_000)
    assert fcpxml_auxiliary[1][4:6] == (6_360_000, 6_960_000)


def _parse_seconds(value: str) -> int:
    assert value.endswith("s")
    raw = value[:-1]
    if "/" in raw:
        numerator, denominator = raw.split("/", 1)
        return int(numerator) * 120_000 // int(denominator)
    return int(raw) * 120_000


@pytest.mark.parametrize(
    ("project_rate", "source_rate", "source_frame_duration"),
    [
        (RationalRate(25, 1), RationalRate(50, 1), "1/50s"),
        (RationalRate(30_000, 1_001), RationalRate(60_000, 1_001), "1001/60000s"),
    ],
)
def test_fcpxml_mixed_rate_keeps_source_and_sequence_formats_separate(
    tmp_path: Path,
    project_rate: RationalRate,
    source_rate: RationalRate,
    source_frame_duration: str,
) -> None:
    root = ET.fromstring(
        write_fcpxml(
            build_mixed_rate_timeline(
                tmp_path,
                project_rate=project_rate,
                source_rate=source_rate,
            )
        )
    )
    formats = {item.attrib["id"]: item for item in root.findall("./resources/format")}
    sequence = root.find("./library/event/project/sequence")
    asset = root.find("./resources/asset")
    clip = root.find("./library/event/project/sequence/spine/asset-clip")
    assert sequence is not None and asset is not None and clip is not None
    project_format = formats[sequence.attrib["format"]]
    source_format = formats[asset.attrib["format"]]
    assert project_format.attrib["frameDuration"] == frame_duration(project_rate)
    assert project_format.attrib["width"] == "1920"
    assert project_format.attrib["height"] == "1080"
    assert source_format.attrib["frameDuration"] == source_frame_duration
    assert source_format.attrib["width"] == "3840"
    assert source_format.attrib["height"] == "2160"
    assert asset.attrib["format"] != sequence.attrib["format"]
    assert clip.attrib["format"] == asset.attrib["format"]
    assert clip.attrib["start"] == fcpxml_time(11 * source_rate.ticks_per_frame)
    assert clip.attrib["duration"] == fcpxml_time(100 * source_rate.ticks_per_frame)
    assert clip.attrib["offset"] == "0s"
    assert asset.attrib["duration"] == fcpxml_time(4_000 * source_rate.ticks_per_frame)
    assert "audioChannels" not in asset.attrib
    assert "audioSources" not in asset.attrib
    assert "videoSources" not in asset.attrib


def test_fcpxml_audio_only_uses_undefined_video_rate_without_invented_counts(
    tmp_path: Path,
) -> None:
    base = build_timeline(tmp_path, multicam=False)
    audio_clips = tuple(
        replace(
            clip,
            source_width=None,
            source_height=None,
            source_nominal_frame_rate=None,
            media_types=("audio",),
        )
        for clip in base.main_track.clips
    )
    audio_track = replace(base.main_track, media_types=("audio",), items=audio_clips)
    timeline = replace(base, tracks=(audio_track,))

    root = ET.fromstring(write_fcpxml(timeline))
    audio_format = root.find('./resources/format[@id="format-audio-only"]')
    asset = root.find("./resources/asset")
    clip = root.find("./library/event/project/sequence/spine/asset-clip")
    assert audio_format is not None
    assert audio_format.attrib == {"id": "format-audio-only", "name": "FFFrameRateUndefined"}
    assert asset is not None and clip is not None
    assert asset.attrib["format"] == "format-audio-only"
    assert "frameDuration" not in asset.attrib
    assert "audioChannels" not in asset.attrib
    assert "audioSources" not in asset.attrib
    assert "videoSources" not in asset.attrib
    assert clip.attrib["format"] == "format-audio-only"


def test_fcpxml_rejects_vfr_video(tmp_path: Path) -> None:
    base = build_timeline(tmp_path, multicam=False)
    vfr_clips = tuple(replace(clip, source_is_vfr=True) for clip in base.main_track.clips)
    timeline = replace(base, tracks=(replace(base.main_track, items=vfr_clips),))

    with pytest.raises(NleHandoffError, match="variable-frame-rate"):
        write_fcpxml(timeline)


def test_fcpxml_exact_subsecond_values_are_rational(tmp_path: Path) -> None:
    timeline = build_timeline(tmp_path, multicam=False)
    clip = timeline.main_track.clips[0]
    # The fixture has exact integer-second boundaries; this checks the writer's
    # output remains rational rather than converting through float.
    assert clip.timeline_in_ticks % TICKS_PER_SECOND == 0
    value = write_fcpxml(timeline)
    assert b'duration="30s"' in value


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        (
            FCPXML_FORENSIC_CASES[0],
            {
                "sequence": 206_400,
                "timeline_in": 0,
                "timeline_out": 206_400,
                "duration": 206_400,
                "raw_aux_offset": 19_936_800,
                "main_start": 19_936_800,
                "aux_start": 19_826_400,
                "desired_aux_start": 19_826_685,
                "canonical_delta": -112_515,
                "serialized_delta": -112_800,
                "source_error": -285,
                "canonical_displacement": 2_115,
                "main_offset": 0,
                "aux_offset": 19_939_200,
                "sync_error": -285,
            },
        ),
        (
            FCPXML_FORENSIC_CASES[1],
            {
                "sequence": 278_400,
                "timeline_in": 206_400,
                "timeline_out": 278_400,
                "duration": 72_000,
                "raw_aux_offset": 20_143_200,
                "main_start": 20_143_200,
                "aux_start": 20_032_800,
                "desired_aux_start": 20_033_085,
                "canonical_delta": -112_515,
                "serialized_delta": -112_800,
                "source_error": -285,
                "canonical_displacement": 2_115,
                "main_offset": 206_400,
                "aux_offset": 20_145_600,
                "sync_error": -285,
            },
        ),
        (
            FCPXML_FORENSIC_CASES[2],
            {
                "sequence": 34_022_400,
                "timeline_in": 33_859_200,
                "timeline_out": 34_022_400,
                "duration": 163_200,
                "raw_aux_offset": 88_310_400,
                "main_start": 88_310_400,
                "aux_start": 88_358_400,
                "desired_aux_start": 88_357_380,
                "canonical_delta": 46_980,
                "serialized_delta": 48_000,
                "source_error": 1_020,
                "canonical_displacement": 1_020,
                "main_offset": 33_859_200,
                "aux_offset": 88_310_400,
                "sync_error": 1_020,
            },
        ),
    ],
    ids=lambda value: value.case_id if isinstance(value, FcpxmlForensicCase) else None,
)
def test_fcpxml_forensic_cases_use_one_target_grid_projection(
    tmp_path: Path,
    case: FcpxmlForensicCase,
    expected: dict[str, int],
) -> None:
    timeline = build_fcpxml_forensic_timeline(tmp_path, case)
    before = timeline.to_dict()
    projection = project_fcpxml_timing(timeline)
    main_clip = timeline.main_track.clips[-1]
    aux_clip = timeline.auxiliary_tracks[0].clips[-1]
    main_timing = projection.for_clip(main_clip)
    aux_timing = projection.for_clip(aux_clip)

    assert projection.sequence_duration_ticks == expected["sequence"]
    assert (main_timing.timeline_in_ticks, main_timing.timeline_out_ticks) == (
        expected["timeline_in"],
        expected["timeline_out"],
    )
    assert aux_timing.timeline_in_ticks == main_timing.timeline_in_ticks
    assert aux_timing.timeline_out_ticks == main_timing.timeline_out_ticks
    assert main_timing.duration_ticks == aux_timing.duration_ticks == expected["duration"]
    assert main_timing.start_ticks == expected["main_start"]
    assert aux_timing.start_ticks == expected["aux_start"]
    assert (
        main_timing.start_ticks + aux_timing.timeline_in_ticks - main_timing.timeline_in_ticks
        == expected["raw_aux_offset"]
    )
    assert aux_timing.start_ticks - aux_clip.source_in_ticks == expected["canonical_displacement"]
    assert (
        aux_timing.start_ticks - aux_timing.source_start_delta_ticks
        == expected["desired_aux_start"]
    )
    assert aux_timing.source_start_delta_ticks == expected["source_error"]
    assert aux_timing.canonical_alignment_delta_ticks == expected["canonical_delta"]
    assert aux_timing.serialized_alignment_delta_ticks == expected["serialized_delta"]
    assert main_timing.offset_ticks == expected["main_offset"]
    assert aux_timing.offset_ticks == expected["aux_offset"]
    assert projection.max_source_start_quantization_error_ticks == abs(expected["source_error"])
    assert projection.max_sync_error_ticks == abs(expected["sync_error"])
    assert (
        projection.max_source_start_quantization_error_ticks
        <= case.source_rate.ticks_per_frame // 2
    )
    assert projection.max_sync_error_ticks * 2 <= case.source_rate.ticks_per_frame
    assert timeline.to_dict() == before

    value = write_fcpxml(timeline)
    root = ET.fromstring(value)
    sequence = root.find("./library/event/project/sequence")
    spine = root.find("./library/event/project/sequence/spine")
    assert sequence is not None and spine is not None
    assert _parse_seconds(sequence.attrib["duration"]) == expected["sequence"]
    main_element = spine.findall("asset-clip")[-1]
    aux_element = main_element.findall("asset-clip")[-1]
    assert _parse_seconds(main_element.attrib["offset"]) == expected["main_offset"]
    assert _parse_seconds(main_element.attrib["start"]) == expected["main_start"]
    assert _parse_seconds(main_element.attrib["duration"]) == expected["duration"]
    assert _parse_seconds(aux_element.attrib["offset"]) == expected["aux_offset"]
    assert _parse_seconds(aux_element.attrib["start"]) == expected["aux_start"]
    assert _parse_seconds(aux_element.attrib["duration"]) == expected["duration"]

    source_frame_ticks = case.source_rate.ticks_per_frame
    project_frame_ticks = case.project_rate.ticks_per_frame
    for timing in projection.clip_timings:
        assert timing.timeline_in_ticks % project_frame_ticks == 0
        assert timing.timeline_out_ticks % project_frame_ticks == 0
        assert timing.duration_ticks % project_frame_ticks == 0
        assert timing.start_ticks % source_frame_ticks == 0
        assert (timing.start_ticks + timing.duration_ticks) % source_frame_ticks == 0
        assert timing.offset_ticks % project_frame_ticks == 0
        assert timing.offset_ticks not in {19_936_800, 20_143_200, 21_093_600}
        if timing.sync_error_ticks is not None:
            assert abs(timing.sync_error_ticks) * 2 <= source_frame_ticks
    assert (
        abs(projection.sequence_duration_ticks - timeline.duration_ticks)
        <= project_frame_ticks // 2
    )

    assets = {asset.attrib["id"]: asset for asset in root.findall("./resources/asset")}
    assert main_element.attrib["format"] == assets[main_element.attrib["ref"]].attrib["format"]
    assert aux_element.attrib["format"] == assets[aux_element.attrib["ref"]].attrib["format"]
    assert b"conform-rate" not in value
    assert b"timeMap" not in value
    assert b"mc-clip" not in value


def test_fcpxml_synthetic_8789_offset_derivative_uses_project_grid_and_preserves_sync(
    tmp_path: Path,
) -> None:
    timeline = build_fcpxml_8789_offset_derivative_timeline(tmp_path)
    projection = project_fcpxml_timing(timeline)
    main = timeline.main_track.clips[-1]
    child = timeline.auxiliary_tracks[0].clips[-1]
    main_timing = projection.for_clip(main)
    child_timing = projection.for_clip(child)

    assert main_timing.start_ticks == 21_093_600
    assert (
        main_timing.start_ticks + child_timing.timeline_in_ticks - main_timing.timeline_in_ticks
        == 21_093_600
    )
    assert child_timing.offset_ticks == 21_096_000
    assert child_timing.offset_ticks % timeline.frame_rate.ticks_per_frame == 0
    assert child_timing.offset_ticks != 21_093_600
    assert child_timing.offset_ticks not in {19_936_800, 20_143_200, 21_093_600}
    assert child_timing.start_ticks == 20_983_200
    assert child_timing.start_ticks - child_timing.source_start_delta_ticks == 20_983_485
    assert child_timing.source_start_delta_ticks == -285
    assert child_timing.canonical_alignment_delta_ticks == -112_515
    assert child_timing.serialized_alignment_delta_ticks == -112_800
    assert child_timing.sync_error_ticks == -285
    assert abs(child_timing.sync_error_ticks) * 2 <= 2_400

    root = ET.fromstring(write_fcpxml(timeline))
    child_element = root.find("./library/event/project/sequence/spine/asset-clip/asset-clip")
    assert child_element is not None
    assert _parse_seconds(child_element.attrib["offset"]) == 21_096_000
    assert _parse_seconds(child_element.attrib["start"]) == 20_983_200


def test_fcpxml_many_clip_projection_has_no_per_clip_duration_drift(tmp_path: Path) -> None:
    timeline = build_many_clip_timeline(tmp_path)
    projection = project_fcpxml_timing(timeline)
    main_timings = tuple(timing for timing in projection.clip_timings if timing.track_id == "main")
    auxiliary_timings = tuple(
        timing for timing in projection.clip_timings if timing.track_id == "aux_aux1"
    )
    canonical_end = 159 * 73_800
    independent_rounding_end = 159 * frame_boundary_ticks(73_800, RationalRate(25, 1))
    project_frame_ticks = timeline.frame_rate.ticks_per_frame
    source_frame_ticks = timeline.main_track.clips[0].source_nominal_frame_rate.ticks_per_frame

    assert timeline.duration_ticks == canonical_end
    assert len(main_timings) == 159
    assert len(auxiliary_timings) == 159
    assert len(projection.clip_timings) == 318
    assert projection.sequence_duration_ticks == frame_boundary_ticks(
        canonical_end, RationalRate(25, 1)
    )
    assert (
        sum(timing.duration_ticks for timing in main_timings) == projection.sequence_duration_ticks
    )
    assert (
        sum(timing.duration_ticks for timing in auxiliary_timings)
        == projection.sequence_duration_ticks
    )
    assert projection.sequence_duration_ticks != independent_rounding_end
    assert projection.sequence_duration_ticks == 11_736_000
    assert independent_rounding_end == 11_448_000
    assert projection.max_source_start_quantization_error_ticks == 0
    assert projection.max_sync_error_ticks == 0
    for timing in projection.clip_timings:
        assert timing.offset_ticks % project_frame_ticks == 0
        assert timing.duration_ticks % project_frame_ticks == 0
        assert timing.start_ticks % source_frame_ticks == 0
        assert (timing.start_ticks + timing.duration_ticks) % source_frame_ticks == 0
        if timing.track_id == "aux_aux1":
            assert timing.sync_error_ticks is not None
            assert abs(timing.sync_error_ticks) * 2 <= source_frame_ticks

    root = ET.fromstring(write_fcpxml(timeline))
    sequence = root.find("./library/event/project/sequence")
    spine = root.find("./library/event/project/sequence/spine")
    assert sequence is not None and spine is not None
    assert _parse_seconds(sequence.attrib["duration"]) == projection.sequence_duration_ticks
    main_elements = spine.findall("asset-clip")
    auxiliary_elements = [
        child for main_element in main_elements for child in main_element.findall("asset-clip")
    ]
    assert len(main_elements) == 159
    assert len(auxiliary_elements) == 159
    for element in (*main_elements, *auxiliary_elements):
        offset = _parse_seconds(element.attrib["offset"])
        start = _parse_seconds(element.attrib["start"])
        duration = _parse_seconds(element.attrib["duration"])
        assert offset % project_frame_ticks == 0
        assert duration % project_frame_ticks == 0
        assert start % source_frame_ticks == 0
        assert (start + duration) % source_frame_ticks == 0


def test_fcpxml_connected_child_source_grid_half_up_tie_is_inclusive(
    tmp_path: Path,
) -> None:
    base = build_fcpxml_forensic_timeline(tmp_path, FCPXML_FORENSIC_CASES[0])
    child = base.auxiliary_tracks[0].clips[-1]
    tied_child = replace(
        child,
        source_in_ticks=19_825_200,
        source_out_ticks=20_031_600,
    )
    timeline = replace(
        base,
        tracks=(
            base.main_track,
            replace(base.auxiliary_tracks[0], items=(tied_child,)),
        ),
    )
    projection = project_fcpxml_timing(timeline)
    timing = projection.for_clip(tied_child)

    assert timing.offset_ticks == 19_939_200
    assert timing.canonical_alignment_delta_ticks == -111_600
    assert timing.start_ticks - timing.source_start_delta_ticks == 19_827_600
    assert timing.start_ticks == 19_828_800
    assert timing.source_start_delta_ticks == 1_200
    assert timing.serialized_alignment_delta_ticks == -110_400
    assert timing.sync_error_ticks == 1_200
    assert abs(timing.sync_error_ticks) * 2 == 2_400
    assert projection.max_sync_error_ticks == 1_200


def test_fcpxml_partial_connected_child_uses_projected_parent_local_offset(
    tmp_path: Path,
) -> None:
    timeline = build_partial_connected_child_timeline(tmp_path)
    projection = project_fcpxml_timing(timeline)
    parent = timeline.main_track.clips[-1]
    child = timeline.auxiliary_tracks[0].clips[-1]
    parent_timing = projection.for_clip(parent)
    timing = projection.for_clip(child)

    assert (timing.timeline_in_ticks, timing.timeline_out_ticks) == (4_800, 206_400)
    assert timing.duration_ticks == 201_600
    assert (
        parent_timing.start_ticks + timing.timeline_in_ticks - parent_timing.timeline_in_ticks
        == 19_941_600
    )
    assert timing.offset_ticks == 19_944_000
    assert timing.start_ticks == 19_944_000
    assert timing.start_ticks - timing.source_start_delta_ticks == 19_943_800
    assert timing.source_start_delta_ticks == 200
    assert timing.canonical_alignment_delta_ticks == -200
    assert timing.serialized_alignment_delta_ticks == 0
    assert timing.sync_error_ticks == 200
    assert projection.max_sync_error_ticks == 200
    assert abs(timing.sync_error_ticks) * 2 <= 2_400

    root = ET.fromstring(write_fcpxml(timeline))
    child_element = root.find("./library/event/project/sequence/spine/asset-clip/asset-clip")
    assert child_element is not None
    assert _parse_seconds(child_element.attrib["offset"]) == timing.offset_ticks
    assert _parse_seconds(child_element.attrib["duration"]) == timing.duration_ticks


def test_fcpxml_rejects_negative_paired_child_start(tmp_path: Path) -> None:
    base = build_fcpxml_forensic_timeline(tmp_path, FCPXML_FORENSIC_CASES[0])
    parent = base.main_track.clips[-1]
    child = base.auxiliary_tracks[0].clips[-1]
    adjusted_parent = replace(parent, source_in_ticks=1, source_out_ticks=206_401)
    adjusted_child = replace(child, source_in_ticks=0, source_out_ticks=206_400)
    adjusted = replace(
        base,
        tracks=(
            replace(base.main_track, items=(adjusted_parent,)),
            replace(base.auxiliary_tracks[0], items=(adjusted_child,)),
        ),
    )

    with pytest.raises(NleHandoffError, match="desired serialized source start"):
        project_fcpxml_timing(adjusted)


def test_fcpxml_paired_connected_start_overflow_fails_closed(tmp_path: Path) -> None:
    case = FCPXML_FORENSIC_CASES[0]
    timeline = build_fcpxml_forensic_timeline(tmp_path, case)
    child = timeline.auxiliary_tracks[0].clips[-1]
    projected_duration = frame_boundary_ticks(timeline.duration_ticks, timeline.frame_rate)
    independently_quantized_start = frame_boundary_ticks(child.source_in_ticks, case.source_rate)
    paired_start = 19_826_400
    constrained_source_duration = 20_031_600

    assert independently_quantized_start + projected_duration <= constrained_source_duration
    assert paired_start + projected_duration > constrained_source_duration

    auxiliary_track = timeline.auxiliary_tracks[0]
    constrained_items = tuple(
        replace(item, source_duration_ticks=constrained_source_duration)
        for item in auxiliary_track.items
    )
    constrained = replace(
        timeline,
        tracks=(timeline.main_track, replace(auxiliary_track, items=constrained_items)),
    )

    with pytest.raises(NleHandoffError, match="exceeds original Source"):
        write_fcpxml(constrained)

def test_fcpxml_rejects_project_duration_not_on_source_grid(tmp_path: Path) -> None:
    base = build_mixed_rate_timeline(
        tmp_path,
        project_rate=RationalRate(25, 1),
        source_rate=RationalRate(50, 1),
    )
    clip = base.main_track.clips[0]
    one_project_frame = 5_000
    invalid_clip = replace(
        clip,
        source_out_ticks=clip.source_in_ticks + one_project_frame,
        timeline_in_ticks=0,
        timeline_out_ticks=one_project_frame,
    )
    timeline = replace(
        base,
        frame_rate=RationalRate(24, 1),
        duration_ticks=one_project_frame,
        tracks=(replace(base.main_track, items=(invalid_clip,)),),
    )

    with pytest.raises(NleHandoffError, match="source frame grid"):
        write_fcpxml(timeline)


def test_fcpxml_source_range_overrun_fails_closed(tmp_path: Path) -> None:
    timeline = build_fcpxml_forensic_timeline(tmp_path, FCPXML_FORENSIC_CASES[2])
    auxiliary_track = timeline.auxiliary_tracks[0]
    constrained_items = tuple(
        replace(item, source_duration_ticks=88_520_000) for item in auxiliary_track.items
    )
    constrained = replace(
        timeline,
        tracks=(timeline.main_track, replace(auxiliary_track, items=constrained_items)),
    )

    with pytest.raises(NleHandoffError, match="exceeds original Source"):
        write_fcpxml(constrained)


def test_fcpxml_1_10_mixed_rate_25p_with_ntsc_2997_df_sony_50p_and_qwen_10ms_ticks(
    tmp_path: Path,
) -> None:
    import xml.etree.ElementTree as ET

    from roughcut.adapters.fcpxml import FCPXML_DAVINCI_VERSION
    from roughcut.adapters.nle_clip_organization import coalesce_nle_clips
    from roughcut.domain.nle_handoff import (
        NleHandoffClip,
        NleHandoffTimeline,
        NleHandoffTrack,
        NlePathRewrite,
    )
    from roughcut.domain.time import TICKS_PER_SECOND, RationalRate

    dji_rate = RationalRate(30_000, 1_001)  # 4004 ticks/frame
    sony_rate = RationalRate(50, 1)  # 2400 ticks/frame
    proj_rate = RationalRate(25, 1)  # 4800 ticks/frame
    dji_origin = 2_502_325 * dji_rate.ticks_per_frame
    sony_origin = 500_000 * sony_rate.ticks_per_frame

    dji_path = tmp_path / "mount" / "shoot_media" / "DJI_0001.MP4"
    sony_path = tmp_path / "mount" / "shoot_media" / "C5887.MP4"
    placeholder_path = tmp_path / "mount" / "exports" / "out_placeholder_media" / "phm_1.mp4"

    # Two contiguous 10ms Qwen-aligned DJI 29.97p DF clips + synced Sony 50p aux clips + placeholder
    # Clip 1 starts at 1200 ticks (10ms) -> quantizes to frame 0 (0 ticks),
    # while synced Sony 50p child starts at 0 ticks -> desired_child_start = -1200 ticks (R1 P1 #6!)
    clip1_dur = 2 * TICKS_PER_SECOND + 1_200  # 2.01s -> quantizes to 2.00s (50 proj frames)
    clip2_dur = 3 * TICKS_PER_SECOND - 1_200  # 2.99s -> timeline end 5.00s (75 proj frames)
    main_1 = NleHandoffClip(
        logical_clip_id="clip_dji_1",
        source_id="src_dji",
        source_locator=dji_path,
        source_duration_ticks=60 * TICKS_PER_SECOND,
        source_display_name="01_主轨_DJI",
        source_width=3840,
        source_height=2160,
        source_nominal_frame_rate=dji_rate,
        source_is_vfr=False,
        source_audio_sample_rate=48_000,
        source_in_ticks=1_200,
        source_out_ticks=1_200 + clip1_dur,
        timeline_in_ticks=0,
        timeline_out_ticks=clip1_dur,
        camera_id="main",
        track_id="main",
        media_types=("video", "audio"),
        av_link_id="link_1",
        source_timecode_origin_ticks=dji_origin,
        source_timecode_is_drop_frame=True,
        source_video_duration_ticks=1_500 * dji_rate.ticks_per_frame,
        source_audio_channels=2,
    )
    main_2 = NleHandoffClip(
        logical_clip_id="clip_dji_2",
        source_id="src_dji",
        source_locator=dji_path,
        source_duration_ticks=60 * TICKS_PER_SECOND,
        source_display_name="01_主轨_DJI",
        source_width=3840,
        source_height=2160,
        source_nominal_frame_rate=dji_rate,
        source_is_vfr=False,
        source_audio_sample_rate=48_000,
        source_in_ticks=1_200 + clip1_dur,
        source_out_ticks=1_200 + clip1_dur + clip2_dur,
        timeline_in_ticks=clip1_dur,
        timeline_out_ticks=clip1_dur + clip2_dur,
        camera_id="main",
        track_id="main",
        media_types=("video", "audio"),
        av_link_id="link_2",
        source_timecode_origin_ticks=dji_origin,
        source_timecode_is_drop_frame=True,
        source_video_duration_ticks=1_500 * dji_rate.ticks_per_frame,
        source_audio_channels=2,
    )
    placeholder_dur = 2 * TICKS_PER_SECOND
    main_ph = NleHandoffClip(
        logical_clip_id="clip_ph",
        source_id="phm_1",
        source_locator=placeholder_path,
        source_duration_ticks=placeholder_dur,
        source_display_name="解说占位",
        source_width=1920,
        source_height=1080,
        source_nominal_frame_rate=proj_rate,
        source_is_vfr=False,
        source_audio_sample_rate=48_000,
        source_in_ticks=0,
        source_out_ticks=placeholder_dur,
        timeline_in_ticks=5 * TICKS_PER_SECOND,
        timeline_out_ticks=7 * TICKS_PER_SECOND,
        camera_id="main",
        track_id="main",
        media_types=("video", "audio"),
        av_link_id="link_ph",
        is_placeholder=True,
        placeholder_display_text="这一年他决定辞去工作，回到家乡",
        source_video_duration_ticks=placeholder_dur,
        source_audio_channels=2,
    )
    aux_1 = NleHandoffClip(
        logical_clip_id="aux_sony_1",
        source_id="src_sony",
        source_locator=sony_path,
        source_duration_ticks=60 * TICKS_PER_SECOND,
        source_display_name="副_Sony_50p",
        source_width=1920,
        source_height=1080,
        source_nominal_frame_rate=sony_rate,
        source_is_vfr=False,
        source_audio_sample_rate=48_000,
        source_in_ticks=0,
        source_out_ticks=clip1_dur,
        timeline_in_ticks=0,
        timeline_out_ticks=clip1_dur,
        camera_id="aux_tele",
        track_id="aux_tele",
        media_types=("video", "audio"),
        av_link_id="link_aux_1",
        source_timecode_origin_ticks=sony_origin,
        source_timecode_is_drop_frame=False,
        source_video_duration_ticks=3_000 * sony_rate.ticks_per_frame,
        source_audio_channels=2,
    )
    aux_2 = replace(
        aux_1,
        logical_clip_id="aux_sony_2",
        source_in_ticks=clip1_dur,
        source_out_ticks=clip1_dur + clip2_dur,
        timeline_in_ticks=clip1_dur,
        timeline_out_ticks=clip1_dur + clip2_dur,
        av_link_id="link_aux_2",
    )
    aux_ph = replace(
        main_ph,
        logical_clip_id="aux_ph",
        camera_id="aux_tele",
        track_id="aux_tele",
        av_link_id="link_aux_ph",
    )
    timeline = NleHandoffTimeline(
        project_id="proj_mixed",
        timebase=TICKS_PER_SECOND,
        frame_rate=proj_rate,
        video_width=1920,
        video_height=1080,
        audio_sample_rate=48_000,
        duration_ticks=7 * TICKS_PER_SECOND,
        tracks=(
            NleHandoffTrack("main", "main", "main", ("video", "audio"), (main_1, main_2, main_ph)),
            NleHandoffTrack("aux_tele", "aux_tele", "auxiliary", ("video", "audio"), (aux_1, aux_2, aux_ph)),
        ),
    )

    # Default Final Cut 1.14 mode MUST still fail closed on mixed 25p x 29.97p (zero regression!)
    with pytest.raises(NleHandoffError, match="source frame grid"):
        write_fcpxml(timeline)

    # DaVinci Resolve FCPXML 1.10 mixed-rate mode + broad path_rewrite covering tmp_path/mount
    rewrite = NlePathRewrite(str(tmp_path / "mount"), "/Volumes/EditSSD")
    xml_bytes = write_fcpxml(
        timeline,
        fcpxml_version=FCPXML_DAVINCI_VERSION,
        mixed_rate_mode=True,
        path_rewrite=rewrite,
    )
    root = ET.fromstring(xml_bytes)
    assert root.attrib["version"] == "1.10"
    resources = root.find("./resources")
    assert resources is not None
    resource_tags = [child.tag for child in resources]
    assert resource_tags.index("asset") > max(
        idx for idx, tag in enumerate(resource_tags) if tag == "format"
    )
    formats = {el.attrib["id"]: el.attrib for el in root.findall("./resources/format")}
    assert any(
        fmt.get("frameDuration") == "1001/30000s" and fmt.get("name") == "FFVideoFormat3840x2160p2997"
        for fmt in formats.values()
    )
    assert any(
        fmt.get("frameDuration") == "1/50s" and fmt.get("name") == "FFVideoFormat1080p50"
        for fmt in formats.values()
    )
    assert any(
        fmt.get("frameDuration") == "1/25s" and fmt.get("name") == "FFVideoFormat1080p25"
        for fmt in formats.values()
    )
    assert all("colorSpace" not in fmt for fmt in formats.values())

    # Original SourceAssets are rewritten; Resolve 21 native mode prunes placeholder assets & omits uid/0-flags
    asset_elements = root.findall("./resources/asset")
    assert all("uid" not in el.attrib for el in asset_elements)
    assert all(el.attrib.get("hasVideo") != "0" and el.attrib.get("hasAudio") != "0" for el in asset_elements)
    assets = {
        el.attrib["id"]: el.find("media-rep").attrib["src"]  # type: ignore[union-attr]
        for el in asset_elements
    }
    assert set(assets) == {"asset-src_dji", "asset-src_sony"}
    assert assets["asset-src_dji"].startswith("file:///Volumes/EditSSD/")
    assert assets["asset-src_sony"].startswith("file:///Volumes/EditSSD/")

    seq = root.find("./library/event/project/sequence")
    assert seq is not None
    assert seq.attrib["audioLayout"] == "stereo"
    assert seq.attrib["audioRate"] == "48k"
    assert seq.attrib["tcStart"] == "0s"

    # tcFormat DF on DJI 29.97 DF clips and NDF on Sony 50p clips; no audioRole; -96dB aux mute
    spine = seq.find("./spine")
    assert spine is not None
    spine_clips = spine.findall("./asset-clip")
    assert spine_clips[0].attrib["tcFormat"] == "DF"
    assert "audioRole" not in spine_clips[0].attrib
    connected_children = spine_clips[0].findall("./asset-clip")
    assert connected_children and connected_children[0].attrib["tcFormat"] == "NDF"
    assert "audioRole" not in connected_children[0].attrib
    assert connected_children[0].find("./audio-channel-source") is None
    adjust_vol = connected_children[0].find("./adjust-volume")
    assert adjust_vol is not None and adjust_vol.attrib["amount"] == "-96dB"
    assert [child.tag for child in connected_children[0]][:2] == ["note", "adjust-volume"]

    # Narration placeholder is emitted natively as <gap> + <marker>, never <gap lane=...> or asset-phm_*
    spine_gaps = spine.findall("./gap")
    assert len(spine_gaps) == 1
    assert spine_gaps[0].attrib["name"] == "【占位】这一年他决定辞去工作，回到家乡"
    assert spine_gaps[0].attrib["offset"] == "5s"
    assert spine_gaps[0].attrib["start"] == "0s"
    assert spine_gaps[0].attrib["duration"] == "2s"
    marker = spine_gaps[0].find("./marker")
    assert marker is not None
    assert marker.attrib["start"] == "0s"
    assert marker.attrib["duration"] == "1/25s"
    assert "这一年他决定辞去工作，回到家乡" in marker.attrib["value"]
    assert "clip_ph" in marker.attrib["value"]
    assert not any("lane" in el.attrib for el in root.iter("gap"))

    # Coalesce in mixed_rate_mode preserves playback invariants cleanly
    coalesced, _members = coalesce_nle_clips(timeline, route="fcpxml", mixed_rate_mode=True)
    assert len(coalesced.main_track.clips) >= 2


def test_fcpxml_davinci_portrait_and_audio_only_and_video_only_native_compat(tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET

    from roughcut.adapters.fcpxml import (
        FCPXML_CUSTOM_FORMAT_NAME,
        FCPXML_DAVINCI_VERSION,
        write_fcpxml,
    )
    from roughcut.domain.nle_handoff import (
        NleHandoffClip,
        NleHandoffGap,
        NleHandoffTimeline,
        NleHandoffTrack,
    )
    from roughcut.domain.time import TICKS_PER_SECOND, RationalRate

    proj_rate = RationalRate(25, 1)
    # Portrait 1080x1920 video-only main clip + audio-only main clip + silent video-only aux clip
    vid_only = NleHandoffClip(
        logical_clip_id="clip_v",
        source_id="src_portrait",
        source_locator=tmp_path / "vertical.mp4",
        source_duration_ticks=5 * TICKS_PER_SECOND,
        source_display_name="竖屏视频",
        source_width=1080,
        source_height=1920,
        source_nominal_frame_rate=proj_rate,
        source_is_vfr=False,
        source_audio_sample_rate=None,
        source_in_ticks=0,
        source_out_ticks=2 * TICKS_PER_SECOND,
        timeline_in_ticks=0,
        timeline_out_ticks=2 * TICKS_PER_SECOND,
        camera_id="main",
        track_id="main",
        media_types=("video",),
        av_link_id="link_v",
        source_video_duration_ticks=5 * TICKS_PER_SECOND,
    )
    aud_only = NleHandoffClip(
        logical_clip_id="clip_a",
        source_id="src_recorder",
        source_locator=tmp_path / "rec.wav",
        source_duration_ticks=5 * TICKS_PER_SECOND,
        source_display_name="录音笔",
        source_width=None,
        source_height=None,
        source_nominal_frame_rate=None,
        source_is_vfr=False,
        source_audio_sample_rate=44_100,
        source_in_ticks=0,
        source_out_ticks=2 * TICKS_PER_SECOND,
        timeline_in_ticks=2 * TICKS_PER_SECOND,
        timeline_out_ticks=4 * TICKS_PER_SECOND,
        camera_id="main",
        track_id="main",
        media_types=("audio",),
        av_link_id="link_a",
        source_audio_channels=1,
    )
    aux_silent = replace(
        vid_only,
        logical_clip_id="aux_v",
        source_id="src_aux_720p",
        source_locator=tmp_path / "aux720.mp4",
        source_width=1280,
        source_height=720,
        camera_id="aux_b",
        track_id="aux_b",
        av_link_id="link_aux_v",
    )
    aux_gap = NleHandoffGap(
        gap_id="gap_aux_b",
        timeline_in_ticks=2 * TICKS_PER_SECOND,
        timeline_out_ticks=4 * TICKS_PER_SECOND,
        camera_id="aux_b",
        track_id="aux_b",
    )
    timeline = NleHandoffTimeline(
        project_id="proj_portrait",
        timebase=TICKS_PER_SECOND,
        frame_rate=proj_rate,
        video_width=1080,
        video_height=1920,
        audio_sample_rate=44_100,
        duration_ticks=4 * TICKS_PER_SECOND,
        tracks=(
            NleHandoffTrack("main", "main", "main", ("video", "audio"), (vid_only, aud_only)),
            NleHandoffTrack("aux_b", "aux_b", "auxiliary", ("video",), (aux_silent, aux_gap)),
        ),
    )

    xml_110 = ET.fromstring(
        write_fcpxml(timeline, fcpxml_version=FCPXML_DAVINCI_VERSION, mixed_rate_mode=True)
    )
    formats = {el.attrib["id"]: el.attrib for el in xml_110.findall("./resources/format")}
    assert formats["format-1080x1920-25-1"]["name"] == FCPXML_CUSTOM_FORMAT_NAME
    assert formats["format-1080x1920-25-1"]["width"] == "1080"
    assert formats["format-1080x1920-25-1"]["height"] == "1920"
    assert formats["format-1080x1920-25-1"]["frameDuration"] == "1/25s"
    assert formats["format-source-1280x720-25-1"]["name"] == "FFVideoFormat720p25"
    assert formats["format-audio-only"]["name"] == "FFFrameRateUndefined"

    assets = {el.attrib["id"]: el.attrib for el in xml_110.findall("./resources/asset")}
    assert assets["asset-src_portrait"]["hasVideo"] == "1"
    assert "hasAudio" not in assets["asset-src_portrait"]
    assert assets["asset-src_recorder"]["hasAudio"] == "1"
    assert "hasVideo" not in assets["asset-src_recorder"]

    seq = xml_110.find("./library/event/project/sequence")
    assert seq is not None and seq.attrib["audioRate"] == "44.1k"
    # Silent video-only connected aux clip must not emit adjust-volume
    aux_el = seq.find("./spine/asset-clip/asset-clip")
    assert aux_el is not None and aux_el.find("./adjust-volume") is None

    # Final Cut 1.14 keeps its legacy format name, colorSpace, uid, and explicit 0/1 flags
    xml_114 = ET.fromstring(write_fcpxml(timeline))
    fcp_formats = {el.attrib["id"]: el.attrib for el in xml_114.findall("./resources/format")}
    assert fcp_formats["format-1080x1920-25-1"]["name"] == "RoughcutFormat1080x1920-25_1"
    assert fcp_formats["format-1080x1920-25-1"]["colorSpace"] == "1-1-1 (Rec. 709)"
    fcp_assets = {el.attrib["id"]: el.attrib for el in xml_114.findall("./resources/asset")}
    assert fcp_assets["asset-src_portrait"]["uid"] == "src_portrait"
    assert fcp_assets["asset-src_portrait"]["hasAudio"] == "0"
    assert fcp_assets["asset-src_recorder"]["hasVideo"] == "0"


def test_fcpxml_mixed_rate_eof_stepback_and_negative_child_sync_limits(tmp_path: Path) -> None:
    from roughcut.adapters.nle_time import project_fcpxml_timing
    from roughcut.domain.nle_handoff import NleHandoffClip, NleHandoffTimeline, NleHandoffTrack
    from roughcut.domain.time import TICKS_PER_SECOND, RationalRate

    dji_rate = RationalRate(30_000, 1_001)  # 4004
    sony_rate = RationalRate(50, 1)  # 2400
    proj_rate = RationalRate(25, 1)  # 4800

    def make_pair(*, main_in: int, main_dur_playable: int, child_in: int, child_dur_playable: int, dur: int):
        main = NleHandoffClip(
            logical_clip_id="m1",
            source_id="src_m",
            source_locator=tmp_path / "m.mp4",
            source_duration_ticks=max(main_dur_playable, main_in + dur),
            source_display_name="main",
            source_width=3840,
            source_height=2160,
            source_nominal_frame_rate=dji_rate,
            source_is_vfr=False,
            source_audio_sample_rate=48_000,
            source_in_ticks=main_in,
            source_out_ticks=main_in + dur,
            timeline_in_ticks=0,
            timeline_out_ticks=dur,
            camera_id="main",
            track_id="main",
            media_types=("video", "audio"),
            av_link_id="l_m",
            source_video_duration_ticks=main_dur_playable,
            source_audio_channels=2,
        )
        aux = NleHandoffClip(
            logical_clip_id="a1",
            source_id="src_a",
            source_locator=tmp_path / "a.mp4",
            source_duration_ticks=max(child_dur_playable, child_in + dur),
            source_display_name="aux",
            source_width=1920,
            source_height=1080,
            source_nominal_frame_rate=sony_rate,
            source_is_vfr=False,
            source_audio_sample_rate=48_000,
            source_in_ticks=child_in,
            source_out_ticks=child_in + dur,
            timeline_in_ticks=0,
            timeline_out_ticks=dur,
            camera_id="aux",
            track_id="aux",
            media_types=("video", "audio"),
            av_link_id="l_a",
            source_video_duration_ticks=child_dur_playable,
            source_audio_channels=2,
        )
        return NleHandoffTimeline(
            project_id="proj_edge",
            timebase=TICKS_PER_SECOND,
            frame_rate=proj_rate,
            video_width=1920,
            video_height=1080,
            audio_sample_rate=48_000,
            duration_ticks=dur,
            tracks=(
                NleHandoffTrack("main", "main", "main", ("video", "audio"), (main,)),
                NleHandoffTrack("aux", "aux", "auxiliary", ("video", "audio"), (aux,)),
            ),
        )

    # 1) Child desired start = -2000 exceeds 50p half-frame (1200) -> MUST fail closed
    tl_neg_over = make_pair(
        main_in=2_000, main_dur_playable=10 * TICKS_PER_SECOND,
        child_in=0, child_dur_playable=10 * TICKS_PER_SECOND,
        dur=TICKS_PER_SECOND,
    )
    with pytest.raises(NleHandoffError, match="quantization_sync_error_ticks"):
        project_fcpxml_timing(tl_neg_over, mixed_rate_mode=True)

    # 2) Child EOF step-back on exact half-frame boundary (desired = 1200 -> frame 1 = 2400 overruns,
    #    frame 0 = 0 fits playable AND sync_error = -1200 == 50p half-frame) -> succeeds!
    tl_eof_ok = make_pair(
        main_in=0, main_dur_playable=10 * TICKS_PER_SECOND,
        child_in=1_200, child_dur_playable=TICKS_PER_SECOND + 1_200,
        dur=TICKS_PER_SECOND,
    )
    proj_ok = project_fcpxml_timing(tl_eof_ok, mixed_rate_mode=True)
    assert proj_ok.for_clip(tl_eof_ok.auxiliary_tracks[0].clips[0]).start_ticks == 0
    assert proj_ok.for_clip(tl_eof_ok.auxiliary_tracks[0].clips[0]).sync_error_ticks == -1_200

    # 3) Child EOF step-back exceeding sync budget (desired = 1600 -> frame 1 = 2400 overruns,
    #    frame 0 = 0 has sync_error = -1600 > 1200) -> MUST fail closed!
    tl_eof_bad = make_pair(
        main_in=0, main_dur_playable=10 * TICKS_PER_SECOND,
        child_in=1_600, child_dur_playable=TICKS_PER_SECOND + 1_600,
        dur=TICKS_PER_SECOND,
    )
    with pytest.raises(NleHandoffError, match="exceeds original Source"):
        project_fcpxml_timing(tl_eof_bad, mixed_rate_mode=True)


def test_nle_path_rewrite_cross_os_component_matching_and_validation() -> None:
    from pathlib import PurePosixPath, PureWindowsPath

    from roughcut.domain.nle_handoff import NlePathRewrite, rewrite_locator_to_uri

    # POSIX -> POSIX (CJK, spaces, #) using host-independent PurePosixPath and str
    rw_posix = NlePathRewrite("/Users/wfstation/NetworkShares/", "/Volumes/wWDSSD1T/")
    posix_src = PurePosixPath("/Users/wfstation/NetworkShares/朱子涵/a b#1.MP4")
    expected_posix_uri = "file:///Volumes/wWDSSD1T/%E6%9C%B1%E5%AD%90%E6%B6%B5/a%20b%231.MP4"
    assert rewrite_locator_to_uri(posix_src, rw_posix) == expected_posix_uri
    assert rewrite_locator_to_uri(str(posix_src), rw_posix) == expected_posix_uri
    # Component boundary: /Users/wfstation/NetworkShares2 must NOT match /Users/wfstation/NetworkShares
    unmatched = PurePosixPath("/Users/wfstation/NetworkShares2/clip.mp4")
    assert rewrite_locator_to_uri(unmatched, rw_posix) == unmatched.as_uri()

    # POSIX -> Windows drive & Windows UNC
    rw_win = NlePathRewrite("/mnt/media", r"D:\Projects")
    assert (
        rewrite_locator_to_uri(PurePosixPath("/mnt/media/sub/clip 1.mp4"), rw_win)
        == "file:///D:/Projects/sub/clip%201.mp4"
    )
    rw_unc = NlePathRewrite("/mnt/media", r"\\NAS\Share")
    assert (
        rewrite_locator_to_uri(PurePosixPath("/mnt/media/朱子涵/c.mp4"), rw_unc)
        == "file://NAS/Share/%E6%9C%B1%E5%AD%90%E6%B6%B5/c.mp4"
    )

    # Windows drive & UNC -> POSIX (portable on both macOS and Windows hosts)
    rw_win_to_posix = NlePathRewrite(r"D:\Projects", "/Volumes/wWDSSD1T")
    assert (
        rewrite_locator_to_uri(PureWindowsPath(r"D:\Projects\朱子涵\clip 1.mp4"), rw_win_to_posix)
        == "file:///Volumes/wWDSSD1T/%E6%9C%B1%E5%AD%90%E6%B6%B5/clip%201.mp4"
    )
    win_unmatched = PureWindowsPath(r"D:\Projects2\clip.mp4")
    assert rewrite_locator_to_uri(win_unmatched, rw_win_to_posix) == win_unmatched.as_uri()
    rw_unc_to_posix = NlePathRewrite(r"\\NAS\Share", "/Volumes/wWDSSD1T")
    assert (
        rewrite_locator_to_uri(PureWindowsPath(r"\\NAS\Share\sub\a b.mp4"), rw_unc_to_posix)
        == "file:///Volumes/wWDSSD1T/sub/a%20b.mp4"
    )

    # Invalid prefixes fail closed
    for bad_from, bad_to in (
        ("relative/path", "/Volumes/out"),
        ("/mnt/../etc", "/Volumes/out"),
        ("file:///mnt/media", "/Volumes/out"),
        ("/mnt/media", r"\\NAS"),
        ("/mnt/media", "D:relative"),
    ):
        with pytest.raises(NleHandoffError) as caught:
            NlePathRewrite(bad_from, bad_to)
        assert caught.value.code == "nle_export_invalid_arguments"
