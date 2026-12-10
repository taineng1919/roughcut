from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest
from nle_test_fixtures import build_mixed_rate_timeline, build_timeline

from roughcut.adapters.fcp7_xml import write_fcp7_xml
from roughcut.domain.nle_handoff import NleHandoffError
from roughcut.domain.time import RationalRate


def test_fcp7_multicam_has_ordered_tracks_av_links_and_gaps(tmp_path: Path) -> None:
    timeline = build_timeline(tmp_path)
    first = write_fcp7_xml(timeline)
    second = write_fcp7_xml(timeline)
    root = ET.fromstring(first)
    sequence = root.find("sequence")
    assert sequence is not None
    assert root.attrib == {"version": "5"}
    assert first == second
    assert sequence.findtext("duration") == "750"

    video_tracks = sequence.findall("./media/video/track")
    audio_tracks = sequence.findall("./media/audio/track")
    assert len(video_tracks) == 2
    assert len(audio_tracks) == 2
    assert len(video_tracks[0].findall("clipitem")) == 3
    assert len(video_tracks[1].findall("clipitem")) == 3
    assert len(audio_tracks[0].findall("clipitem")) == 3
    assert len(audio_tracks[1].findall("clipitem")) == 3

    aux_video = video_tracks[1].findall("clipitem")
    assert [
        (int(item.findtext("start", "-1")), int(item.findtext("end", "-1"))) for item in aux_video
    ] == [
        (0, 250),
        (250, 375),
        (500, 750),
    ]
    assert all(item.find("file") is not None for item in aux_video)
    assert root.findall(".//generatoritem") == []
    assert b"black" not in first.lower()
    assert b"camera_" not in first.lower()
    assert b"mc-clip" not in first
    assert b"/renders/" not in first
    file_names = [
        item.findtext("name", "")
        for item in root.findall("./sequence/media/video/track/clipitem/file")
    ]
    assert not any(name.startswith("camera_") and name.endswith(".mp4") for name in file_names)
    assert b"parallel" not in first.lower()
    assert b"%20" in first
    assert b"%E5%8E%9F%E5%A7%8B%E7%B4%A0%E6%9D%90" in first

    video_items = {
        item.attrib["id"]: item for item in sequence.findall("./media/video/track/clipitem")
    }
    audio_items = {
        item.attrib["id"]: item for item in sequence.findall("./media/audio/track/clipitem")
    }
    for item in (*video_items.values(), *audio_items.values()):
        links = {link.findtext("linkclipref") for link in item.findall("link")}
        if item.attrib["id"].startswith("video-"):
            assert item.attrib["id"] in links
            assert item.attrib["id"].replace("video-", "audio-", 1) in links
        else:
            assert item.attrib["id"] in links
            assert item.attrib["id"].replace("audio-", "video-", 1) in links


def test_fcp7_single_camera_keeps_source_audio_video_relationship(tmp_path: Path) -> None:
    root = ET.fromstring(write_fcp7_xml(build_timeline(tmp_path, multicam=False)))
    assert len(root.findall("./sequence/media/video/track")) == 1
    assert len(root.findall("./sequence/media/audio/track")) == 1
    assert len(root.findall("./sequence/media/video/track/clipitem")) == 3
    assert len(root.findall("./sequence/media/audio/track/clipitem")) == 3
    assert root.findall(".//generatoritem") == []
    value = write_fcp7_xml(build_timeline(tmp_path, multicam=False))
    assert b"/renders/" not in value
    assert b"parallel" not in value.lower()
    assert b"mc-clip" not in value


@pytest.mark.parametrize(
    ("rate", "timebase", "ntsc"),
    [
        (RationalRate(25, 1), "25", "FALSE"),
        (RationalRate(24, 1), "24", "FALSE"),
        (RationalRate(30000, 1001), "30", "TRUE"),
        (RationalRate(24000, 1001), "24", "TRUE"),
    ],
)
def test_fcp7_rate_is_explicit_and_exact(
    tmp_path: Path,
    rate: RationalRate,
    timebase: str,
    ntsc: str,
) -> None:
    root = ET.fromstring(write_fcp7_xml(build_timeline(tmp_path, multicam=False, rate=rate)))
    sequence_rate = root.find("./sequence/rate")
    assert sequence_rate is not None
    assert sequence_rate.findtext("timebase") == timebase
    assert sequence_rate.findtext("ntsc") == ntsc


@pytest.mark.parametrize(
    (
        "project_rate",
        "source_rate",
        "project_timebase",
        "project_ntsc",
        "source_timebase",
        "source_ntsc",
    ),
    [
        (RationalRate(25, 1), RationalRate(50, 1), "25", "FALSE", "50", "FALSE"),
        (
            RationalRate(30_000, 1_001),
            RationalRate(60_000, 1_001),
            "30",
            "TRUE",
            "60",
            "TRUE",
        ),
    ],
)
def test_fcp7_mixed_rate_separates_sequence_and_source_coordinates(
    tmp_path: Path,
    project_rate: RationalRate,
    source_rate: RationalRate,
    project_timebase: str,
    project_ntsc: str,
    source_timebase: str,
    source_ntsc: str,
) -> None:
    root = ET.fromstring(
        write_fcp7_xml(
            build_mixed_rate_timeline(
                tmp_path,
                project_rate=project_rate,
                source_rate=source_rate,
            )
        )
    )
    sequence = root.find("./sequence")
    clipitem = root.find("./sequence/media/video/track/clipitem")
    assert sequence is not None and clipitem is not None
    sequence_rate = sequence.find("rate")
    clip_rate = clipitem.find("rate")
    source_file = clipitem.find("file")
    assert sequence_rate is not None and clip_rate is not None and source_file is not None
    source_file_rate = source_file.find("rate")
    source_video_rate = source_file.find("./media/video/samplecharacteristics/rate")
    assert source_file_rate is not None and source_video_rate is not None
    assert sequence_rate.findtext("timebase") == project_timebase
    assert sequence_rate.findtext("ntsc") == project_ntsc
    assert clip_rate.findtext("timebase") == project_timebase
    assert clip_rate.findtext("ntsc") == project_ntsc
    assert source_file_rate.findtext("timebase") == source_timebase
    assert source_file_rate.findtext("ntsc") == source_ntsc
    assert source_video_rate.findtext("timebase") == source_timebase
    assert source_video_rate.findtext("ntsc") == source_ntsc
    assert sequence.findtext("duration") == "50"
    assert clipitem.findtext("duration") == "50"
    assert clipitem.findtext("start") == "0"
    assert clipitem.findtext("end") == "50"
    assert clipitem.findtext("in") == "5"
    assert clipitem.findtext("out") == "55"
    assert clipitem.findtext("mixedratesoffset") == "1"
    mixed_rates_offset = int(clipitem.findtext("mixedratesoffset", "0"))
    source_frames_per_sequence_frame = Fraction(
        source_rate.numerator * project_rate.denominator,
        source_rate.denominator * project_rate.numerator,
    )
    assert (
        int(clipitem.findtext("in", "-1")) * source_frames_per_sequence_frame + mixed_rates_offset
        == 11
    )
    assert (
        int(clipitem.findtext("out", "-1")) * source_frames_per_sequence_frame + mixed_rates_offset
        == 111
    )
    assert source_file.findtext("duration") == "4000"
    assert source_file.findtext("./media/video/samplecharacteristics/width") == "3840"
    assert source_file.findtext("./media/video/samplecharacteristics/height") == "2160"
    assert source_file.find("./media/audio/samplecharacteristics/channelcount") is None
    assert source_file.find("./media/audio/samplecharacteristics/depth") is None


def test_fcp7_rejects_vfr_video(tmp_path: Path) -> None:
    base = build_timeline(tmp_path, multicam=False)
    vfr_clips = tuple(replace(clip, source_is_vfr=True) for clip in base.main_track.clips)
    timeline = replace(base, tracks=(replace(base.main_track, items=vfr_clips),))

    with pytest.raises(NleHandoffError, match="variable-frame-rate"):
        write_fcp7_xml(timeline)


@pytest.mark.parametrize(
    ("project_rate", "source_rate", "expected_message"),
    [
        (RationalRate(24, 1), RationalRate(48, 1), "not representable"),
        (RationalRate(25, 1), RationalRate(100, 1), "zero frames"),
    ],
)
def test_fcp7_rejects_unrepresentable_mixed_rate_duration(
    tmp_path: Path,
    project_rate: RationalRate,
    source_rate: RationalRate,
    expected_message: str,
) -> None:
    base = build_timeline(
        tmp_path,
        multicam=False,
        rate=project_rate,
        source_rate=source_rate,
    )
    source_frame_ticks = source_rate.ticks_per_frame
    clip = replace(
        base.main_track.clips[0],
        source_in_ticks=0,
        source_out_ticks=source_frame_ticks,
        timeline_in_ticks=0,
        timeline_out_ticks=source_frame_ticks,
    )
    track = replace(base.main_track, items=(clip,))
    timeline = replace(base, duration_ticks=source_frame_ticks, tracks=(track,))

    with pytest.raises(NleHandoffError, match=expected_message):
        write_fcp7_xml(timeline)


def test_fcp7_rejects_non_source_frame_aligned_boundary_on_unprojected_rate(tmp_path: Path) -> None:
    base = build_timeline(
        tmp_path,
        multicam=False,
        rate=RationalRate(24, 1),
        source_rate=RationalRate(24, 1),
    )
    clip = base.main_track.clips[0]
    misaligned = replace(
        clip,
        source_in_ticks=clip.source_in_ticks + 1,
        source_out_ticks=clip.source_out_ticks + 1,
    )
    timeline = replace(
        base,
        duration_ticks=misaligned.timeline_out_ticks,
        tracks=(replace(base.main_track, items=(misaligned,)),),
    )

    with pytest.raises(NleHandoffError, match="not aligned to an exact source frame"):
        write_fcp7_xml(timeline)


def test_fcp7_25p_50p_quantizes_asr_non_integer_cuts_with_mixedratesoffset(tmp_path: Path) -> None:
    base = build_mixed_rate_timeline(
        tmp_path,
        project_rate=RationalRate(25, 1),
        source_rate=RationalRate(50, 1),
    )
    template = base.main_track.clips[0]
    # Real ASR millisecond durations from the Dec 10 incident: 5.620s, 5.925s, 1.235s.
    raw_clips = (
        replace(
            template,
            logical_clip_id="clip_1",
            source_in_ticks=12_360,
            source_out_ticks=12_360 + 674_400,
            timeline_in_ticks=0,
            timeline_out_ticks=674_400,
            source_duration_ticks=24_000_000,
            source_video_duration_ticks=24_000_000,
        ),
        replace(
            template,
            logical_clip_id="clip_2",
            source_in_ticks=1_201_500,
            source_out_ticks=1_201_500 + 711_000,
            timeline_in_ticks=674_400,
            timeline_out_ticks=1_385_400,
            source_duration_ticks=24_000_000,
            source_video_duration_ticks=24_000_000,
        ),
        replace(
            template,
            logical_clip_id="clip_3",
            source_in_ticks=2_400_900,
            source_out_ticks=2_400_900 + 148_200,
            timeline_in_ticks=1_385_400,
            timeline_out_ticks=1_533_600,
            source_duration_ticks=24_000_000,
            source_video_duration_ticks=24_000_000,
        ),
    )
    timeline = replace(
        base,
        duration_ticks=1_533_600,
        tracks=(replace(base.main_track, items=raw_clips),),
    )
    root = ET.fromstring(write_fcp7_xml(timeline))
    sequence = root.find("./sequence")
    assert sequence is not None
    clipitems = root.findall("./sequence/media/video/track/clipitem")
    assert len(clipitems) == 3
    prev_end = 0
    for item in clipitems:
        start = int(item.findtext("start", "-1"))
        end = int(item.findtext("end", "-1"))
        in_f = int(item.findtext("in", "-1"))
        out_f = int(item.findtext("out", "-1"))
        mro = int(item.findtext("mixedratesoffset", "-1"))
        assert start == prev_end
        assert end > start
        assert out_f - in_f == end - start
        assert mro in {0, 1}
        prev_end = end
    assert int(sequence.findtext("duration", "-1")) == prev_end
    # clip_1 source_in=12_360 -> nearest 50p frame is 5 (12_000 ticks) -> in=2, mixedratesoffset=1
    assert clipitems[0].findtext("in") == "2"
    assert clipitems[0].findtext("mixedratesoffset") == "1"


def test_fcp7_25p_25p_multicam_anchors_auxiliary_within_half_frame_budget(tmp_path: Path) -> None:
    base = build_timeline(
        tmp_path,
        multicam=True,
        rate=RationalRate(25, 1),
        source_rate=RationalRate(25, 1),
    )
    main_template = base.main_track.clips[0]
    aux_template = base.auxiliary_tracks[0].clips[0]
    # Main 122,280 ticks & aux 122,520 ticks sit on opposite sides of the 122,400 midpoint.
    # Unanchored quantization would diverge by 4,560 ticks (> 2,400 half-frame budget);
    # parent-anchored FCP7 projection keeps sync error at -240 ticks.
    main_clip = replace(
        main_template,
        logical_clip_id="clip_main_1",
        source_in_ticks=122_280,
        source_out_ticks=122_280 + 240_000,
        timeline_in_ticks=0,
        timeline_out_ticks=240_000,
        source_duration_ticks=2_400_000,
        source_video_duration_ticks=2_400_000,
    )
    aux_clip = replace(
        aux_template,
        logical_clip_id="clip_aux_1",
        source_in_ticks=122_520,
        source_out_ticks=122_520 + 240_000,
        timeline_in_ticks=0,
        timeline_out_ticks=240_000,
        source_duration_ticks=2_400_000,
        source_video_duration_ticks=2_400_000,
    )
    timeline = replace(
        base,
        duration_ticks=240_000,
        tracks=(
            replace(base.main_track, items=(main_clip,)),
            replace(base.auxiliary_tracks[0], items=(aux_clip,)),
        ),
    )
    root = ET.fromstring(write_fcp7_xml(timeline))
    v_tracks = root.findall("./sequence/media/video/track")
    assert len(v_tracks) == 2
    main_item = v_tracks[0].find("clipitem")
    aux_item = v_tracks[1].find("clipitem")
    assert main_item is not None and aux_item is not None
    assert main_item.findtext("in") == "25"
    assert aux_item.findtext("in") == "25"
    assert main_item.findtext("mixedratesoffset") is None
    assert aux_item.findtext("mixedratesoffset") is None


def test_fcp7_25p_50p_multicam_independent_aux_tracks_with_nonzero_timecode_and_partial_coverage(
    tmp_path: Path,
) -> None:
    from roughcut.domain.nle_handoff import NleHandoffGap

    base = build_timeline(
        tmp_path,
        multicam=True,
        rate=RationalRate(25, 1),
        source_rate=RationalRate(50, 1),
    )
    main_template = base.main_track.clips[0]
    aux_template = base.auxiliary_tracks[0].clips[0]
    # Odd 50p source origin + non-integer ASR cut + partial auxiliary coverage (first half mapped, second half gap).
    main_clip = replace(
        main_template,
        logical_clip_id="clip_m1",
        source_in_ticks=12_360,
        source_out_ticks=12_360 + 242_400,
        timeline_in_ticks=0,
        timeline_out_ticks=242_400,
        source_duration_ticks=4_800_000,
        source_video_duration_ticks=4_800_000,
        source_timecode_origin_ticks=432_002_400,  # odd 50p frame origin
    )
    aux_clip = replace(
        aux_template,
        logical_clip_id="clip_a1",
        source_in_ticks=49_800,
        source_out_ticks=49_800 + 122_400,
        timeline_in_ticks=0,
        timeline_out_ticks=122_400,
        source_duration_ticks=4_800_000,
        source_video_duration_ticks=4_800_000,
        source_timecode_origin_ticks=432_000_000,
    )
    aux_gap = NleHandoffGap(
        gap_id="gap_1",
        timeline_in_ticks=122_400,
        timeline_out_ticks=242_400,
        camera_id=aux_clip.camera_id,
        track_id=aux_clip.track_id,
    )
    timeline = replace(
        base,
        duration_ticks=242_400,
        tracks=(
            replace(base.main_track, items=(main_clip,)),
            replace(base.auxiliary_tracks[0], items=(aux_clip, aux_gap)),
        ),
    )
    root = ET.fromstring(write_fcp7_xml(timeline))
    v_tracks = root.findall("./sequence/media/video/track")
    assert len(v_tracks) == 2
    main_item = v_tracks[0].find("clipitem")
    aux_item = v_tracks[1].find("clipitem")
    assert main_item is not None and aux_item is not None
    # Verify actual FCP7 serialized sync error <= 1,200 ticks (half 50p source frame)
    main_src_ticks = int(main_item.findtext("in", "0")) * 4800 + int(main_item.findtext("mixedratesoffset", "0")) * 2400
    aux_src_ticks = int(aux_item.findtext("in", "0")) * 4800 + int(aux_item.findtext("mixedratesoffset", "0")) * 2400
    canonical_delta = aux_clip.source_in_ticks - main_clip.source_in_ticks
    serialized_delta = aux_src_ticks - main_src_ticks
    assert abs(serialized_delta - canonical_delta) <= 1_200
    assert main_item.findtext("./file/timecode/frame") == str(432_002_400 // 2400)
    assert aux_item.findtext("start") == "0"
    assert aux_item.findtext("end") == "26"
    assert main_item.findtext("end") == "51"
    # Auxiliary audio track stays disabled
    a_tracks = root.findall("./sequence/media/audio/track")
    aux_audio_items = [item for track in a_tracks for item in track.findall("clipitem") if "clip_a1" in item.attrib["id"]]
    assert aux_audio_items and all(item.findtext("enabled") == "FALSE" for item in aux_audio_items)


def test_fcp7_25p_audio_only_floors_duration_to_complete_frames(tmp_path: Path) -> None:
    base = build_timeline(
        tmp_path,
        multicam=False,
        rate=RationalRate(25, 1),
        source_rate=RationalRate(25, 1),
    )
    clip = replace(
        base.main_track.clips[0],
        media_types=("audio",),
        source_nominal_frame_rate=None,
        source_width=None,
        source_height=None,
        source_audio_channels=2,
        source_audio_sample_rate=48_000,
        source_in_ticks=1_000,
        source_out_ticks=121_000,
        timeline_in_ticks=0,
        timeline_out_ticks=120_000,
        source_duration_ticks=602_000,  # 125 frames + 2000 residual ticks
        source_video_duration_ticks=None,
    )
    timeline = replace(
        base,
        duration_ticks=120_000,
        tracks=(replace(base.main_track, media_types=("audio",), items=(clip,)),),
    )
    root = ET.fromstring(write_fcp7_xml(timeline))
    file_el = root.find(".//file")
    assert file_el is not None
    assert file_el.findtext("duration") == "125"


def test_fcp7_25p_50p_coalesces_contiguous_asr_cuts_preserving_mixedratesoffset(
    tmp_path: Path,
) -> None:
    base = build_mixed_rate_timeline(
        tmp_path,
        project_rate=RationalRate(25, 1),
        source_rate=RationalRate(50, 1),
    )
    template = base.main_track.clips[0]
    # Two contiguous non-integer ASR cuts from the same 50p source starting at odd 50p frame 5 (12,000 ticks).
    clip_a = replace(
        template,
        logical_clip_id="clip_a",
        source_in_ticks=12_300,
        source_out_ticks=12_300 + 240_000,
        timeline_in_ticks=0,
        timeline_out_ticks=240_000,
        source_duration_ticks=4_800_000,
        source_video_duration_ticks=4_800_000,
    )
    clip_b = replace(
        template,
        logical_clip_id="clip_b",
        source_in_ticks=12_300 + 240_000,
        source_out_ticks=12_300 + 480_000,
        timeline_in_ticks=240_000,
        timeline_out_ticks=480_000,
        source_duration_ticks=4_800_000,
        source_video_duration_ticks=4_800_000,
    )
    timeline = replace(
        base,
        duration_ticks=480_000,
        tracks=(replace(base.main_track, items=(clip_a, clip_b)),),
    )
    root = ET.fromstring(write_fcp7_xml(timeline))
    clipitems = root.findall("./sequence/media/video/track/clipitem")
    assert len(clipitems) == 1
    item = clipitems[0]
    assert item.findtext("start") == "0"
    assert item.findtext("end") == "100"
    assert item.findtext("in") == "2"
    assert item.findtext("out") == "102"
    assert item.findtext("mixedratesoffset") == "1"
    assert item.findtext("./logginginfo/lognote", "").startswith("clip_a,clip_b |")


def test_fcp7_rejects_unrepresentable_vendor_rate(tmp_path: Path) -> None:
    timeline = build_timeline(tmp_path, multicam=False, rate=RationalRate(100, 3))
    with pytest.raises(NleHandoffError, match="cannot represent frame rate"):
        write_fcp7_xml(timeline)


def test_fcp7_mixed_mono_and_stereo_route_each_source_channel(tmp_path: Path) -> None:
    timeline = build_timeline(tmp_path, multicam=False)
    main = timeline.main_track
    stereo, mono, _ = main.clips
    stereo = replace(stereo, source_audio_channels=2)
    mono = replace(
        mono,
        source_id="source_mono",
        source_locator=tmp_path / "mono.mov",
        source_audio_channels=1,
    )
    timeline = replace(
        timeline,
        duration_ticks=mono.timeline_out_ticks,
        tracks=(replace(main, items=(stereo, mono)),),
    )

    root = ET.fromstring(write_fcp7_xml(timeline))
    tracks = root.findall("./sequence/media/audio/track")
    assert [track.findtext("outputchannelindex") for track in tracks] == ["1", "2"]
    assert [
        [clip.findtext("sourcetrack/trackindex") for clip in track.findall("clipitem")]
        for track in tracks
    ] == [["1", "1"], ["2", "1"]]
    assert {
        link.findtext("linkclipref") for link in tracks[1].findall("clipitem[2]/link")
    } == {"video-clip_2", "audio-clip_2", "audio-ch2-clip_2"}
    assert root.findtext(".//file[@id='file-source_mono']/media/audio/channelcount") == "1"


@pytest.mark.parametrize("include_25p_video", [False, True])
def test_fcp7_50p_fractional_audio_tail_matches_fcpxml_clip_frames(
    tmp_path: Path, include_25p_video: bool,
) -> None:
    from roughcut.adapters.fcpxml import write_fcpxml

    timeline = build_timeline(tmp_path, multicam=False, rate=RationalRate(50, 1))
    main = timeline.main_track
    audio = replace(
        main.clips[0],
        source_locator=tmp_path / "audio.wav",
        source_duration_ticks=241_200,
        source_in_ticks=2_400,
        source_out_ticks=240_000,
        timeline_out_ticks=237_600,
        source_nominal_frame_rate=None,
        source_width=None,
        source_height=None,
        media_types=("audio",),
    )
    items = (audio,)
    media_types = ("audio",)
    if include_25p_video:
        video = main.clips[1]
        video_duration = video.timeline_out_ticks - video.timeline_in_ticks
        video = replace(
            video,
            source_id="source_video",
            source_nominal_frame_rate=RationalRate(25, 1),
            timeline_in_ticks=audio.timeline_out_ticks,
            timeline_out_ticks=audio.timeline_out_ticks + video_duration,
        )
        items = (audio, video)
        media_types = ("video", "audio")
    timeline = replace(
        timeline,
        duration_ticks=items[-1].timeline_out_ticks,
        tracks=(replace(main, items=items, media_types=media_types),),
    )
    fcp7 = ET.fromstring(write_fcp7_xml(timeline)).find(".//audio/track/clipitem")
    fcpxml = ET.fromstring(write_fcpxml(timeline)).find(".//spine/asset-clip")
    assert fcp7 is not None and fcpxml is not None
    assert fcp7.findtext("file/duration") == "100"
    start = int(fcp7.findtext("in", "-1"))
    end = int(fcp7.findtext("out", "-1"))
    assert start == Fraction(fcpxml.attrib["start"].removesuffix("s")) * 50 == 1
    assert end - start == Fraction(fcpxml.attrib["duration"].removesuffix("s")) * 50 == 99
    assert end == 100
