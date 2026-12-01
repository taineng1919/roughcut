"""Deterministic source-local overlap fixtures without private media."""

import os
from pathlib import Path
from random import Random

import pytest

from roughcut.adapters.child_budget import ChildBudget
from roughcut.application.alignment_overlap import localize_overlap
from roughcut.application.alignments import _Deadline
from roughcut.application.waveform_alignment import WaveformEnvelope
from roughcut.domain.time import TICKS_PER_SECOND


@pytest.fixture
def find_overlap(tmp_path):
    executable = os.environ.get("ROUGHCUT_TEST_AUDALIGN_PYTHON")
    if not executable:
        pytest.skip("set ROUGHCUT_TEST_AUDALIGN_PYTHON to the hash-locked Audalign interpreter")

    def correlate(main, auxiliary):
        return localize_overlap(
            WaveformEnvelope(tuple(main), (), ()), WaveformEnvelope(tuple(auxiliary), (), ()),
            Path(executable), tmp_path, ChildBudget(_Deadline(30), 536_870_912),
        )

    return correlate


def test_long_auxiliary_maps_both_main_rolls_and_preserves_late_start(find_overlap) -> None:
    # Distinct, repeating within each 20 ms energy cell but never across cells.
    rng = Random(1919)
    envelope = [rng.randrange(1, 30_000) for _ in range(3_000)]
    auxiliary = envelope[300:2700]
    # B = main time - auxiliary time, normalized independently for each roll.
    assert find_overlap(envelope[:1100], auxiliary)[0] == 6 * TICKS_PER_SECOND
    assert find_overlap(envelope[1900:], auxiliary)[0] == -32 * TICKS_PER_SECOND
    assert find_overlap(auxiliary, envelope[1900:])[0] == 32 * TICKS_PER_SECOND
    assert find_overlap(envelope[:1100], envelope[2200:]) == (None, "no_candidate")


def test_fft_localizes_minute_scale_rolls_without_dropping_bins(find_overlap):
    rng = Random(82)
    roll = [rng.random() for _ in range(67 * 60 * 50)]
    split = 36 * 60 * 50
    lead = 4 * 50
    auxiliary = [level * 0.1778 for level in roll[lead:-500]]
    assert find_overlap(roll[:split], auxiliary)[0] == 4 * TICKS_PER_SECOND
    assert find_overlap(roll[split:], auxiliary)[0] == (4 - 36 * 60) * TICKS_PER_SECOND


def test_short_overlap_below_half_the_shorter_source_and_ambiguity(find_overlap) -> None:
    rng = Random(40)
    envelope = [rng.randrange(1, 30_000) for _ in range(3_000)]
    assert find_overlap(envelope[:750], envelope[550:])[0] == 11 * TICKS_PER_SECOND
    assert find_overlap(envelope[:700], envelope[:700] * 2) == (
        None, "insufficient_probes",
    )


def test_weak_coarse_peak_between_unrelated_speech_envelopes_is_no_candidate(find_overlap) -> None:
    def envelope(seed: int) -> list[float]:
        rng = Random(seed)
        values: list[float] = []
        while len(values) < 3_000:
            values.extend([0.0] * rng.randrange(20, 101))
            level = rng.uniform(0.1, 1)
            values.extend(level * rng.uniform(0.25, 1) for _ in range(rng.randrange(40, 201)))
        return values[:3_000]

    assert find_overlap(envelope(1919), envelope(1)) == (
        None, "no_candidate",
    )
    assert find_overlap([0.0] * 3_000, envelope(1)) == (
        None, "insufficient_probes",
    )


def test_overlap_admission_rejects_weak_drift_and_one_frame_overrun(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from roughcut.application import alignments
    from roughcut.domain.alignment import AlignmentInterval

    deadline = alignments._Deadline(30)
    workspace = alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2)
    monkeypatch.setattr(alignments, "_extract_aux_excerpt", lambda *args, **kwargs: None)
    for native_offsets, accepted in (
        (["0.25", "0.25", "0.25"], True),
        (["0.25", "0.27", "0.25"], True),
        (["0.25", "0.271", "0.25"], False),
        (["0.25", "0.258", "0.2675"], True),
        (["0.25", None, None], False),
        (["0.25", "0.25", "ambiguous"], False),
    ):
        decisions = iter(native_offsets)

        def recognize(*args, decisions=decisions, **kwargs):
            offset = next(decisions)
            candidates = []
            if offset == "ambiguous":
                candidates = [
                    SimpleNamespace(offset_seconds="0.25", offset_ticks=30_000, peak_height=1.0),
                    SimpleNamespace(offset_seconds="0.30", offset_ticks=36_000, peak_height=0.95),
                ]
            elif offset is not None:
                candidates = [SimpleNamespace(offset_seconds=offset, peak_height=1.0)]
            return SimpleNamespace(candidates=candidates)

        monkeypatch.setattr(alignments, "run_audalign_correlation", recognize)
        b_ticks, evidence = alignments._verify_correlation_overlap(
            main_path=tmp_path / "main.wav", auxiliary_path=tmp_path / "aux.wav",
            windows=(120_000, 1_440_000, 2_760_000), window_ticks=1_200_000,
            coarse_b=0, alignment_python=tmp_path / "python", ffmpeg=None,
            workspace=tmp_path, deadline=deadline, child_budget=None,
            workspace_budget=workspace, check_sources=lambda: None,
        )
        assert (b_ticks == 0) is accepted
        if accepted:
            assert evidence["max_local_offset_error_ticks"] <= 2_400
        else:
            assert evidence["max_local_offset_error_ticks"] is None
        side = {"source_id": "src_main", "start_ticks": 0, "end_ticks": 120_000}
        interval = AlignmentInterval(
            interval_id="ali_test", auxiliary_camera_id="camera",
            classification="mapped" if accepted else "uncertain", main=side,
            auxiliary={**side, "source_id": "src_aux"} if accepted else None, evidence=evidence,
        )
        assert AlignmentInterval.from_dict(interval.to_dict()) == interval


@pytest.mark.parametrize("media_kind", ["wav", "50p_with_short_main_audio"])
def test_split_rolls_with_ffmpeg_and_managed_audalign(tmp_path, monkeypatch, media_kind):
    import subprocess

    from test_bbc_alignment_e2e import _write_wav

    from roughcut.adapters.alignment_store import AlignmentStore
    from roughcut.adapters.media_operation_store import MediaOperationStore
    from roughcut.application import alignments
    from roughcut.application.projects import create_project
    from roughcut.application.sources import add_source
    from roughcut.domain.alignment import AUDALIGN_TWO_STAGE_PROFILE_VERSION, AlignmentError
    from roughcut.domain.project import ImportMode

    ffmpeg = _managed_alignment_fixture(monkeypatch)

    rng = Random(1919)
    # Shared independently varying 10 ms energy cells with non-periodic PCM.
    waveform = [
        rng.randrange(-level, level)
        for level in (rng.randrange(2000, 30_000) for _ in range(3_700))
        for _ in range(80)
    ]
    slices = [(0, 15), (22, 37), (10, 26)]
    root = tmp_path / "project"
    project = create_project(root, "Split rolls", frame_rate=50)
    for number, (start, end) in enumerate(slices):
        wav = tmp_path / f"roll-{number}.wav"
        short_main = media_kind != "wav" and number == 0
        _write_wav(wav, waveform[start * 8_000:end * 8_000 - (1_200 if short_main else 0)])
        path = wav
        if media_kind != "wav":
            path = wav.with_suffix(".mov")
            subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                 f"color=size=160x90:rate=50:duration={end - start}", "-i", str(wav),
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                 "-ar", "48000", str(path)],
                check=True, capture_output=True,
            )
        project = add_source(root, path, ImportMode.LINKED, expected_revision=project.revision)
    first, second, auxiliary = (source.source_id for source in project.sources)
    kwargs = {
        "operation_id": "op_00000000000040008000000000000050",
        "alignment_id": "aln_split_50p",
        "expected_revision": project.revision,
        "main_camera": {"camera_id": "main", "ordered_source_ids": [first, second]},
        "auxiliary_cameras": [{
            "camera_id": "aux", "ordered_source_ids": [auxiliary], "source_pairs": [
                {"main_source_id": source, "auxiliary_source_id": auxiliary}
                for source in (first, second)
            ],
        }],
        "main_audio_stable": True,
        "max_temporary_disk_bytes": 536_870_912,
        "max_analysis_memory_bytes": 4_294_967_296,
        "max_runtime_seconds": 120,
    }
    outcome = alignments.run_align_multicam(root, **kwargs)
    assert outcome.record.status == "succeeded"
    artifact = outcome.artifact
    assert artifact is not None
    assert artifact.algorithm.verification_profile.version == AUDALIGN_TWO_STAGE_PROFILE_VERSION
    mapped = {interval.main["source_id"]: interval for interval in artifact.intervals if interval.classification == "mapped"}
    assert set(mapped) == {first, second}
    assert mapped[first].evidence["representative_b_ticks"] == 10 * TICKS_PER_SECOND
    assert mapped[second].evidence["representative_b_ticks"] == -12 * TICKS_PER_SECOND
    for interval in mapped.values():
        assert interval.evidence["support_probe_count"] == 3
        assert interval.evidence["max_local_offset_error_ticks"] <= 2_400
    assert artifact.summary.missing_ticks == 21 * TICKS_PER_SECOND
    assert alignments.run_align_multicam(root, **kwargs).readback

    if media_kind != "wav":
        extract = alignments._extract_aux_excerpt

        def fail_main_probe(path, *args, **kwargs):
            if path.name == "roll-0.mov":
                raise AlignmentError("auxiliary_decode_failed", "fixture decode error")
            return extract(path, *args, **kwargs)

        monkeypatch.setattr(alignments, "_extract_aux_excerpt", fail_main_probe)
        failed_id = "op_00000000000040008000000000000051"
        with pytest.raises(AlignmentError) as caught:
            alignments.run_align_multicam(root, **{
                **kwargs, "operation_id": failed_id, "alignment_id": "aln_failed_main_50p",
            })
        assert caught.value.code == "alignment_main_decode_failed"
        failed = MediaOperationStore(root, project.project_id).read(failed_id)
        assert failed is not None and failed.status == "failed"
        assert failed.error is not None and failed.error.code == "alignment_main_decode_failed"
        assert failed.result_ref is None
        assert AlignmentStore(root).read("aln_failed_main_50p") is None


def _managed_alignment_fixture(monkeypatch):
    import shutil
    from types import SimpleNamespace

    from test_bbc_alignment_e2e import _runtime

    from roughcut.application import alignments

    executable = os.environ.get("ROUGHCUT_TEST_AUDALIGN_PYTHON")
    if not executable:
        pytest.skip("set ROUGHCUT_TEST_AUDALIGN_PYTHON to the hash-locked Audalign interpreter")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    assert ffmpeg and ffprobe
    runtime = _runtime(ffmpeg, ffprobe)
    runtime.binding.alignment_python = SimpleNamespace(
        interpreter=executable, provider="audalign", provider_version="1.3.1",
        to_dict=lambda: {"provider": "audalign", "interpreter": executable},
    )
    monkeypatch.setattr(alignments, "_load_persistent_runtime", lambda: runtime)
    monkeypatch.setattr(alignments, "validate_audalign_selection", lambda value: value)
    return ffmpeg


def _run_speech_rolls(tmp_path, monkeypatch, main_ranges, aux_ranges, *, fallback_only=False,
                      tail_silences=(), drift=False):
    import subprocess
    from array import array

    from test_bbc_alignment_e2e import _write_wav

    from roughcut.application import alignments
    from roughcut.application.projects import create_project
    from roughcut.application.sources import add_source
    from roughcut.domain.project import ImportMode

    ffmpeg = _managed_alignment_fixture(monkeypatch)
    rng = Random(7119)
    rate = 8_000
    length = max(stop for _, stop in (*main_ranges, *aux_ranges))
    pcm = array("h")
    # Irregular syllable envelopes on non-repeating broadband content.
    while len(pcm) < length * rate:
        pcm.extend([0] * rng.randint(0, 1120))
        level = rng.randint(2_000, 28_000)
        pcm.extend(rng.randint(-level, level) for _ in range(rng.randint(300, 2_240)))
    for start, end in tail_silences:
        pcm[start * rate:end * rate] = array("h", [0]) * ((end - start) * rate)
    root = tmp_path / "project"
    project = create_project(root, "Two-stage speech", frame_rate=50)
    for index, (start, end) in enumerate((*main_ranges, *aux_ranges)):
        path = tmp_path / f"audio-{index}.wav"
        _write_wav(path, pcm[start * rate:end * rate])
        if index >= len(main_ranges):
            processed = path.with_stem(path.stem + "-other-mic")
            filters = "highpass=f=600,lowpass=f=2500,volume=-15dB"
            if drift:
                filters += ",asetrate=7990,aresample=8000"
            subprocess.run(
                [ffmpeg, "-v", "error", "-i", str(path), "-af", filters, str(processed)],
                check=True, capture_output=True,
            )
            path = processed
        project = add_source(root, path, ImportMode.LINKED, expected_revision=project.revision)
    sources = [source.source_id for source in project.sources]
    main_ids, aux_ids = sources[:len(main_ranges)], sources[len(main_ranges):]
    outcome = alignments.run_align_multicam(
        root, operation_id="op_00000000000040008000000000000052", alignment_id="aln_real_speech",
        expected_revision=project.revision, main_audio_stable=True,
        main_camera={"camera_id": "main", "ordered_source_ids": main_ids},
        auxiliary_cameras=[{
            "camera_id": "aux", "ordered_source_ids": aux_ids,
            "source_pairs": [
                {"main_source_id": main, "auxiliary_source_id": auxiliary}
                for main in main_ids for auxiliary in aux_ids
            ],
        }],
        max_temporary_disk_bytes=(46 if fallback_only else 512) * 1024**2,
        max_analysis_memory_bytes=4_294_967_296, max_runtime_seconds=180,
    )
    assert outcome.record.status == "succeeded"
    assert outcome.artifact is not None
    return outcome.artifact, main_ids, aux_ids


def test_v1_stays_primary_for_regular_cross_microphone_pair(tmp_path, monkeypatch):
    from roughcut.application import alignments
    from roughcut.domain.alignment import AUDALIGN_CORRELATION_PROFILE_VERSION

    def fallback(*args, **kwargs):
        pytest.fail("the normal v1 pair must not decode fallback envelopes")

    monkeypatch.setattr(alignments, "stream_source_envelope", fallback)
    artifact, _, _ = _run_speech_rolls(tmp_path, monkeypatch, [(0, 70)], [(7, 67)])
    mapped = [item for item in artifact.intervals if item.classification == "mapped"]
    assert len(mapped) == 1
    evidence = mapped[0].evidence
    assert evidence["verification_profile"]["version"] == AUDALIGN_CORRELATION_PROFILE_VERSION
    assert abs(evidence["representative_b_ticks"] - 7 * TICKS_PER_SECOND) <= 2_400
    assert [p["auxiliary_start_ticks"] for p in evidence["probe_records"]] == [
        12 * TICKS_PER_SECOND, 30 * TICKS_PER_SECOND, 45 * TICKS_PER_SECOND,
    ]


@pytest.mark.parametrize("reverse", [False, True])
def test_asymmetric_cross_microphone_fallback_uses_active_long_windows(tmp_path, monkeypatch, reverse):
    from roughcut.domain.alignment import AUDALIGN_TWO_STAGE_PROFILE_VERSION

    divided, continuous = [(0, 80), (175, 260)], [(40, 215)]
    main_ranges, aux_ranges = (continuous, divided) if reverse else (divided, continuous)
    artifact, main_ids, aux_ids = _run_speech_rolls(
        tmp_path, monkeypatch, main_ranges, aux_ranges, fallback_only=reverse,
        tail_silences=[(75, 80), (210, 215)],
    )
    mapped = {
        (item.main["source_id"], item.auxiliary["source_id"]): item
        for item in artifact.intervals if item.classification == "mapped"
    }
    assert len(mapped) == 2
    for index in range(2):
        main_index, aux_index = (0, index) if reverse else (index, 0)
        evidence = mapped[main_ids[main_index], aux_ids[aux_index]].evidence
        expected = (aux_ranges[aux_index][0] - main_ranges[main_index][0]) * TICKS_PER_SECOND
        assert evidence["verification_profile"]["version"] == AUDALIGN_TWO_STAGE_PROFILE_VERSION
        assert abs(evidence["representative_b_ticks"] - expected) <= 2_400
        assert evidence["max_local_offset_error_ticks"] <= 2_400
        assert len(evidence["probe_records"]) == 3
        assert all(
            10 * TICKS_PER_SECOND <= probe["auxiliary_end_ticks"] - probe["auxiliary_start_ticks"]
            <= 15 * TICKS_PER_SECOND for probe in evidence["probe_records"]
        )


@pytest.mark.parametrize("drift", [False, True], ids=["no-overlap", "large-drift"])
def test_fallback_keeps_unrelated_or_drifting_audio_off_the_timeline(tmp_path, monkeypatch, drift):
    artifact, _, _ = _run_speech_rolls(
        tmp_path, monkeypatch, [(0, 75)], [(0, 70)] if drift else [(90, 160)],
        fallback_only=drift, drift=drift,
    )
    assert artifact.summary.mapped_ticks == 0
    if drift:
        assert artifact.summary.uncertain_ticks == 75 * TICKS_PER_SECOND
    else:
        assert artifact.summary.missing_ticks == 75 * TICKS_PER_SECOND


def test_v4_runtime_memory_budget_error_fails_closed_without_fallback(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from roughcut.adapters.audalign import AudalignMemoryBudgetError
    from roughcut.application import alignments

    main_path = tmp_path / "main.wav"
    aux_path = tmp_path / "aux.wav"
    main_path.write_bytes(b"main")
    aux_path.write_bytes(b"aux")
    main_source = SimpleNamespace(probe=SimpleNamespace(duration_ticks=60 * TICKS_PER_SECOND))
    aux_source = SimpleNamespace(probe=SimpleNamespace(duration_ticks=60 * TICKS_PER_SECOND))
    pair = SimpleNamespace(main_source_id="src_main", auxiliary_source_id="src_aux")
    camera = SimpleNamespace(camera_id="aux_cam", ordered_source_ids=("src_aux",), source_pairs=(pair,))
    main_group = SimpleNamespace(ordered_source_ids=("src_main",))
    pair_group = SimpleNamespace(camera=camera, pairs=(pair,))

    monkeypatch.setattr(alignments, "_resolve_source_path", lambda _r, s: main_path if s is main_source else aux_path)
    monkeypatch.setattr(alignments, "_assert_source_matches_frozen", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        alignments,
        "_correlate_v1_pair",
        lambda *args, **kwargs: (_ for _ in ()).throw(AudalignMemoryBudgetError("oom")),
    )

    def forbidden_envelope(_source_id: str):
        pytest.fail("runtime memory budget error must fail closed without entering v4 fallback")

    with pytest.raises(AudalignMemoryBudgetError, match="oom"):
        alignments._process_correlation_camera(
            root=tmp_path,
            sources={"src_main": main_source, "src_aux": aux_source},  # type: ignore[dict-item]
            main_group=main_group,  # type: ignore[arg-type]
            pair_group=pair_group,  # type: ignore[arg-type]
            main_wavs={"src_main": tmp_path / "main.wav"},
            alignment_python=tmp_path / "python",
            ffmpeg=SimpleNamespace(command="ffmpeg"),  # type: ignore[arg-type]
            workspace=tmp_path,
            deadline=_Deadline(30),
            child_budget=ChildBudget(_Deadline(30), 536_870_912),
            workspace_budget=alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2),
            frozen_identity={},
            get_envelope=forbidden_envelope,
        )


@pytest.mark.parametrize("aux_envelope_missing", [False, True])
def test_v1_worker_failed_is_preserved_when_fallback_finds_no_candidate(
    tmp_path, monkeypatch, aux_envelope_missing: bool
):
    from types import SimpleNamespace

    from roughcut.application import alignments
    from roughcut.domain.alignment import (
        ALIGNMENT_TICKS_PER_SECOND,
        AUDALIGN_CORRELATION_ALGORITHM_NAME,
        AUDALIGN_CORRELATION_PROFILE_NAME,
        AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
        AUDALIGN_TWO_STAGE_ALGORITHM_VERSION,
        AUDALIGN_TWO_STAGE_PROFILE_VERSION,
        AlignmentAlgorithm,
        AlignmentCameraGroup,
        AlignmentSourceBasis,
        AlignmentSourceFingerprint,
        AlignmentSummary,
        AlignmentVerificationProfile,
        MulticamAlignmentArtifact,
    )

    main_path = tmp_path / "main.wav"
    aux_path = tmp_path / "aux.wav"
    main_path.write_bytes(b"main")
    aux_path.write_bytes(b"aux")
    duration = 60 * TICKS_PER_SECOND
    main_source = SimpleNamespace(probe=SimpleNamespace(duration_ticks=duration))
    aux_source = SimpleNamespace(probe=SimpleNamespace(duration_ticks=duration))
    pair = SimpleNamespace(main_source_id="src_main", auxiliary_source_id="src_aux")
    camera = SimpleNamespace(camera_id="aux_cam", ordered_source_ids=("src_aux",), source_pairs=(pair,))
    main_group = AlignmentCameraGroup(camera_id="main", ordered_source_ids=("src_main",))
    pair_group = SimpleNamespace(camera=camera, pairs=(pair,))

    monkeypatch.setattr(alignments, "_resolve_source_path", lambda _r, s: main_path if s is main_source else aux_path)
    monkeypatch.setattr(alignments, "_assert_source_matches_frozen", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        alignments,
        "_correlate_v1_pair",
        lambda *args, **kwargs: (
            None,
            alignments._build_correlation_evidence(
                code="worker_failed",
                probe_records=[
                    {
                        "percentage": 20,
                        "auxiliary_start_ticks": 120_000,
                        "auxiliary_end_ticks": 1_920_000,
                        "native_offset_seconds": None,
                        "derived_b_ticks": None,
                    }
                ],
            ),
        ),
    )
    monkeypatch.setattr(
        alignments,
        "localize_overlap",
        lambda *args, **kwargs: (None, "no_candidate"),
    )

    envelope = WaveformEnvelope((0.5,) * 100, (), (), decoded_duration_ticks=duration)
    cam_result, intervals = alignments._process_correlation_camera(
        root=tmp_path,
        sources={"src_main": main_source, "src_aux": aux_source},  # type: ignore[dict-item]
        main_group=main_group,
        pair_group=pair_group,  # type: ignore[arg-type]
        main_wavs={"src_main": tmp_path / "main.wav"},
        alignment_python=tmp_path / "python",
        ffmpeg=SimpleNamespace(command="ffmpeg"),  # type: ignore[arg-type]
        workspace=tmp_path,
        deadline=_Deadline(30),
        child_budget=ChildBudget(_Deadline(30), 536_870_912),
        workspace_budget=alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2),
        frozen_identity={},
        get_envelope=lambda source_id: None if (aux_envelope_missing and source_id == "src_aux") else envelope,
    )
    error_codes = {err.code for err in cam_result.errors if err.source_id == "src_aux"}
    assert "auxiliary_recognition_failed" in error_codes
    if aux_envelope_missing:
        assert "auxiliary_decode_failed" in error_codes
    assert [item.classification for item in intervals] == ["uncertain"]
    assert intervals[0].evidence["code"] == "worker_failed"

    # Verify v4 MulticamAlignmentArtifact accepts and round-trips v1 failure evidence on uncertain intervals.
    digest = "a" * 64
    artifact = MulticamAlignmentArtifact(
        alignment_id="aln_v4_worker_failed",
        project_id="proj_test",
        producer_operation_id="op_00000000000040008000000000000099",
        created_at=alignments._now(),
        request_hash=digest,
        input_hash=digest,
        algorithm=AlignmentAlgorithm(
            name=AUDALIGN_CORRELATION_ALGORITHM_NAME,
            version=AUDALIGN_TWO_STAGE_ALGORITHM_VERSION,
            upstream_commit=AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
            accuracy=None,
            num_processors=None,
            mapping_model="fixed_offset_equal_speed",
            ticks_per_second=ALIGNMENT_TICKS_PER_SECOND,
            verification_profile=AlignmentVerificationProfile(
                name=AUDALIGN_CORRELATION_PROFILE_NAME,
                version=AUDALIGN_TWO_STAGE_PROFILE_VERSION,
            ),
        ),
        main_camera=main_group,
        auxiliary_cameras=(cam_result,),
        source_basis=(
            AlignmentSourceBasis("aux_cam", "src_aux", AlignmentSourceFingerprint(3, 1, digest), duration),
            AlignmentSourceBasis("main", "src_main", AlignmentSourceFingerprint(4, 1, digest), duration),
        ),
        intervals=tuple(intervals),
        summary=AlignmentSummary(
            total_main_ticks=duration,
            camera_count=1,
            mapped_ticks=cam_result.mapped_ticks,
            missing_ticks=cam_result.missing_ticks,
            uncertain_ticks=cam_result.uncertain_ticks,
            conflict_ticks=cam_result.conflict_ticks,
        ),
    )
    assert MulticamAlignmentArtifact.from_dict(artifact.to_dict()) == artifact


def test_verify_correlation_overlap_uses_input_seek_for_15s_aux_windows(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from roughcut.application import alignments
    from roughcut.domain.alignment import (
        AUDALIGN_CORRELATION_PROBE_TICKS,
        AUDALIGN_FALLBACK_PADDING_TICKS,
    )

    recorded_commands: list[list[str]] = []

    def fake_run_bounded_child(command, *args, **kwargs):
        recorded_commands.append(list(command))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_wave_open(path, *args, **kwargs):
        duration = (
            AUDALIGN_CORRELATION_PROBE_TICKS + 2 * AUDALIGN_FALLBACK_PADDING_TICKS
            if str(path).endswith("overlap-main.wav")
            else AUDALIGN_CORRELATION_PROBE_TICKS
        )
        return _FakeWaveContext(duration)

    monkeypatch.setattr(alignments, "run_bounded_child", fake_run_bounded_child)
    monkeypatch.setattr(alignments.wave, "open", fake_wave_open)
    monkeypatch.setattr(
        alignments,
        "run_audalign_correlation",
        lambda *args, **kwargs: SimpleNamespace(
            candidates=[SimpleNamespace(offset_seconds="0.25", peak_height=1.0)]
        ),
    )

    alignments._verify_correlation_overlap(
        main_path=tmp_path / "main.wav",
        auxiliary_path=tmp_path / "aux.wav",
        windows=(120_000, 2_400_000, 4_800_000),
        window_ticks=AUDALIGN_CORRELATION_PROBE_TICKS,
        coarse_b=0,
        alignment_python=tmp_path / "python",
        ffmpeg=SimpleNamespace(command="ffmpeg"),
        workspace=tmp_path,
        deadline=_Deadline(30),
        child_budget=ChildBudget(_Deadline(30), 536_870_912),
        workspace_budget=alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2),
        check_sources=lambda: None,
    )
    assert len(recorded_commands) == 6
    for command in recorded_commands:
        assert command.index("-ss") < command.index("-i"), command


class _FakeWaveContext:
    def __init__(self, duration_ticks: int) -> None:
        from roughcut.application.alignments import (
            ALIGNMENT_TICKS_PER_SECOND,
            ANALYSIS_SAMPLE_RATE_HZ,
        )

        self._rate = ANALYSIS_SAMPLE_RATE_HZ
        self._frames = (duration_ticks * ANALYSIS_SAMPLE_RATE_HZ) // ALIGNMENT_TICKS_PER_SECOND

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def getnchannels(self) -> int:
        return 1

    def getsampwidth(self) -> int:
        return 2

    def getframerate(self) -> int:
        return self._rate

    def getnframes(self) -> int:
        return self._frames


def test_localize_overlap_rechecks_workspace_before_cleanup(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from roughcut.application import alignment_overlap
    from roughcut.domain.alignment import AlignmentError

    seen_files_during_recheck: list[tuple[bool, bool]] = []

    def fake_recheck() -> None:
        seen_files_during_recheck.append((
            (tmp_path / "coarse-main.f32").exists(),
            (tmp_path / "coarse-auxiliary.f32").exists(),
        ))
        raise AlignmentError("alignment_disk_budget_exceeded", "disk budget exceeded")

    monkeypatch.setattr(
        alignment_overlap,
        "run_bounded_child",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="[0, \"localized\"]", stderr=""),
    )

    envelope = WaveformEnvelope((0.5,) * 20, (), ())
    with pytest.raises(AlignmentError, match="disk budget exceeded"):
        localize_overlap(
            envelope,
            envelope,
            tmp_path / "python",
            tmp_path,
            ChildBudget(_Deadline(30), 536_870_912),
            recheck_workspace=fake_recheck,
        )
    assert seen_files_during_recheck == [(True, True)]
    assert not (tmp_path / "coarse-main.f32").exists()
    assert not (tmp_path / "coarse-auxiliary.f32").exists()
