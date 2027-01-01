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
    for native_offsets, expected_b in (
        (["0.25", "0.25", "0.25"], 0),
        (["0.25", "0.27", "0.25"], 0),
        (["0.25", "0.272", "0.25"], None),
        (["0.25", "0.258", "0.2675"], 960),
        (["0.25", None, None], None),
        (["0.25", "0.25", "ambiguous"], None),
    ):
        accepted = expected_b is not None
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
        assert b_ticks == expected_b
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
        from roughcut.application import alignment_overlap

        extract = alignment_overlap._extract_waveform_f32

        def fail_main_probe(path, *args, **kwargs):
            if path.name == "roll-0.mov":
                raise AlignmentError("alignment_main_decode_failed", "fixture decode error")
            return extract(path, *args, **kwargs)

        monkeypatch.setattr(alignment_overlap, "_extract_waveform_f32", fail_main_probe)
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
    from roughcut.domain.alignment import AUDALIGN_TWO_STAGE_PROFILE_VERSION

    def fallback(*args, **kwargs):
        pytest.fail("the normal Stage-1 fast-path pair must not decode fallback envelopes")

    monkeypatch.setattr(alignments, "stream_source_envelope", fallback)
    artifact, _, _ = _run_speech_rolls(tmp_path, monkeypatch, [(0, 70)], [(7, 67)])
    mapped = [item for item in artifact.intervals if item.classification == "mapped"]
    assert len(mapped) == 1
    evidence = mapped[0].evidence
    # v6 verifies Stage-1 fast-path candidates with the unified normalized window verifier
    # without decoding full-roll envelopes.
    assert evidence["verification_profile"]["version"] == AUDALIGN_TWO_STAGE_PROFILE_VERSION
    assert abs(evidence["representative_b_ticks"] - 7 * TICKS_PER_SECOND) <= 2_400
    assert evidence["support_probe_count"] >= 3
    assert all(rec["status"] == "verified" for rec in evidence["probe_records"])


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
        assert len(evidence["probe_records"]) == 5
        assert evidence["support_probe_count"] >= 3
        assert all(
            5 * TICKS_PER_SECOND <= probe["auxiliary_end_ticks"] - probe["auxiliary_start_ticks"]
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
    monkeypatch.setattr(
        alignments,
        "localize_waveform_overlap",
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


def test_coarse_localization_joint_weak_peak_gate(find_overlap) -> None:
    rng = Random(2026)
    shared = [rng.randrange(500, 20_000) for _ in range(3_000)]
    noise = [rng.randrange(500, 20_000) for _ in range(3_000)]
    # Mix at 0.32 -> peak ~0.4202, margin ~0.26 (mirrors weak outdoor dual-mic peak ~0.42).
    weak_high_margin = [int(0.32 * s + 0.68 * n) for s, n in zip(shared, noise, strict=True)]
    lead_bins = 128
    coarse_b, code = find_overlap(shared[lead_bins:], weak_high_margin[:-lead_bins])
    assert code == "localized"
    assert coarse_b == -lead_bins * 2_400

    # Weak peak repeated twice (0.30 <= peak < 0.50, margin < 0.10) returns no_candidate.
    assert find_overlap(shared[:700], weak_high_margin[:700] * 2) == (None, "no_candidate")

    # Below 0.30 peak floor (alpha=0.24 -> peak ~0.2965) stays no_candidate even with margin > 0.10.
    below_floor = [int(0.24 * s + 0.76 * n) for s, n in zip(shared, noise, strict=True)]
    assert find_overlap(shared[lead_bins:], below_floor[:-lead_bins]) == (None, "no_candidate")

    # Strong ambiguous peak (alpha=0.38 -> peak ~0.515, margin < 0.06) stays insufficient_probes.
    strong_ambiguous = [int(0.38 * s + 0.62 * n) for s, n in zip(shared, noise, strict=True)]
    assert find_overlap(shared[:700], strong_ambiguous[:700] * 2) == (None, "insufficient_probes")

    # Independent noise below floor remains no_candidate.
    assert find_overlap(shared[:1100], noise[1900:]) == (None, "no_candidate")


def test_v5_median_and_drift_budget_accepts_real_crystal_drift_and_rejects_speed_or_jump(
    tmp_path, monkeypatch
) -> None:
    from decimal import Decimal
    from types import SimpleNamespace

    from roughcut.application import alignments
    from roughcut.domain.alignment import (
        ALIGNMENT_TICKS_PER_SECOND,
        AUDALIGN_CORRELATION_ALGORITHM_NAME,
        AUDALIGN_CORRELATION_PROFILE_NAME,
        AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
        AUDALIGN_FALLBACK_PADDING_TICKS,
        AUDALIGN_TWO_STAGE_V5_ALGORITHM_VERSION,
        AUDALIGN_TWO_STAGE_V5_PROFILE_VERSION,
        AlignmentAlgorithm,
        AlignmentCamera,
        AlignmentCameraGroup,
        AlignmentError,
        AlignmentInterval,
        AlignmentSourceBasis,
        AlignmentSourceFingerprint,
        AlignmentSummary,
        AlignmentVerificationProfile,
        MulticamAlignmentArtifact,
    )

    deadline = alignments._Deadline(30)
    workspace = alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2)
    monkeypatch.setattr(alignments, "_extract_aux_excerpt", lambda *args, **kwargs: None)

    def run_case(windows: tuple[int, int, int], coarse_b: int, measured_bs: tuple[int, int, int]):
        deltas = iter(
            format(
                Decimal(measured - coarse_b + AUDALIGN_FALLBACK_PADDING_TICKS)
                / Decimal(TICKS_PER_SECOND),
                "f",
            )
            for measured in measured_bs
        )
        monkeypatch.setattr(
            alignments,
            "run_audalign_correlation",
            lambda *args, **kwargs: SimpleNamespace(
                candidates=[SimpleNamespace(offset_seconds=next(deltas), peak_height=0.75)]
            ),
        )
        return alignments._verify_correlation_overlap(
            main_path=tmp_path / "main.wav",
            auxiliary_path=tmp_path / "aux.wav",
            windows=windows,
            window_ticks=1_800_000,
            coarse_b=coarse_b,
            alignment_python=tmp_path / "python",
            ffmpeg=None,
            workspace=tmp_path,
            deadline=deadline,
            child_budget=None,
            workspace_budget=workspace,
            check_sources=lambda: None,
        )

    # Synthetic ~20 ppm crystal drift across 1,400s (spread 3,400 > 2,400, within v5 drift budget).
    synthetic_windows = (72_000_000, 168_000_000, 240_000_000)
    b_ticks, evidence = run_case(synthetic_windows, 300_000, (302_000, 300_200, 298_600))
    assert b_ticks == 300_200
    assert evidence["code"] == "fixed_offset_verified"
    assert evidence["representative_b_ticks"] == 300_200
    assert evidence["cluster_spread_ticks"] == 3_400
    assert evidence["max_local_offset_error_ticks"] == 1_800
    assert evidence["offset_change_ticks"] == -3_400

    duration = 260_000_000
    digest = "b" * 64
    interval = AlignmentInterval(
        interval_id="ali_aux_src_main_map_0",
        auxiliary_camera_id="aux_cam",
        classification="mapped",
        main={"source_id": "src_main", "start_ticks": 300_200, "end_ticks": duration},
        auxiliary={"source_id": "src_aux", "start_ticks": 0, "end_ticks": duration - 300_200},
        evidence=evidence,
    )
    artifact = MulticamAlignmentArtifact(
        alignment_id="aln_v5_long_drift",
        project_id="proj_test",
        producer_operation_id="op_00000000000040008000000000000095",
        created_at=alignments._now(),
        request_hash=digest,
        input_hash=digest,
        algorithm=AlignmentAlgorithm(
            name=AUDALIGN_CORRELATION_ALGORITHM_NAME,
            version=AUDALIGN_TWO_STAGE_V5_ALGORITHM_VERSION,
            upstream_commit=AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
            accuracy=None,
            num_processors=None,
            mapping_model="fixed_offset_equal_speed",
            ticks_per_second=ALIGNMENT_TICKS_PER_SECOND,
            verification_profile=AlignmentVerificationProfile(
                name=AUDALIGN_CORRELATION_PROFILE_NAME,
                version=AUDALIGN_TWO_STAGE_V5_PROFILE_VERSION,
            ),
        ),
        main_camera=AlignmentCameraGroup(camera_id="main", ordered_source_ids=("src_main",)),
        auxiliary_cameras=(
            AlignmentCamera(
                camera_id="aux_cam",
                ordered_source_ids=("src_aux",),
                status="partial",
                mapped_ticks=duration - 300_200,
                missing_ticks=300_200,
                uncertain_ticks=0,
                conflict_ticks=0,
                errors=(),
            ),
        ),
        source_basis=(
            AlignmentSourceBasis("aux_cam", "src_aux", AlignmentSourceFingerprint(3, 1, digest), duration),
            AlignmentSourceBasis("main", "src_main", AlignmentSourceFingerprint(4, 1, digest), duration),
        ),
        intervals=(
            AlignmentInterval(
                interval_id="ali_aux_src_main_gap_0",
                auxiliary_camera_id="aux_cam",
                classification="missing",
                main={"source_id": "src_main", "start_ticks": 0, "end_ticks": 300_200},
                auxiliary=None,
                evidence=alignments._overlap_evidence("no_candidate"),
            ),
            interval,
        ),
        summary=AlignmentSummary(
            total_main_ticks=duration,
            camera_count=1,
            mapped_ticks=duration - 300_200,
            missing_ticks=300_200,
            uncertain_ticks=0,
            conflict_ticks=0,
        ),
    )
    assert MulticamAlignmentArtifact.from_dict(artifact.to_dict()) == artifact

    # 60-minute roll with 30 ppm crystal drift (span = 2,400s, spread = 8,640 <= 12,000, residual = 4,320 <= 6,000).
    long_windows = (12_000_000, 156_000_000, 300_000_000)
    b_long, ev_long = run_case(long_windows, 0, (4_320, 0, -4_320))
    assert b_long == 0
    assert ev_long["code"] == "fixed_offset_verified"
    assert ev_long["max_local_offset_error_ticks"] == 4_320
    assert ev_long["offset_change_ticks"] == -8_640

    # Asymmetric jump inside 12,000 spread but median residual 9,000 > 6,000 -> probe_inconsistent.
    b_asym, ev_asym = run_case(long_windows, 0, (0, 1_000, 10_000))
    assert b_asym is None and ev_asym["code"] == "probe_inconsistent"
    assert AlignmentInterval(
        interval_id="ali_asym", auxiliary_camera_id="aux_cam", classification="uncertain",
        main={"source_id": "src_main", "start_ticks": 0, "end_ticks": 120_000},
        auxiliary=None, evidence=ev_asym,
    ).evidence["code"] == "probe_inconsistent"

    # Splice jump exceeding 12,000 cap -> probe_inconsistent.
    b_jump, ev_jump = run_case(long_windows, 0, (-6_120, 0, 6_120))
    assert b_jump is None and ev_jump["code"] == "probe_inconsistent"

    # Short-span speed mismatch (7,410 ticks over ~47s = 1,316 ppm) -> probe_inconsistent.
    b_speed, ev_speed = run_case((120_000, 3_114_000, 5_752_800), 0, (-195, -6_120, -7_605))
    assert b_speed is None and ev_speed["code"] == "probe_inconsistent"

    # Local 2-frame splice jump between nearby windows (1180s / 1210s / 3500s, offsets [0, 4800, 4800]):
    # outer span 2320s allows 12,000 ticks, but 30s adjacent pair allows only 2,580 ticks -> rejected.
    jump_windows = (1_180 * TICKS_PER_SECOND, 1_210 * TICKS_PER_SECOND, 3_500 * TICKS_PER_SECOND)
    b_local_jump, ev_local_jump = run_case(jump_windows, 0, (0, 4_800, 4_800))
    assert b_local_jump is None and ev_local_jump["code"] == "probe_inconsistent"
    assert AlignmentInterval(
        interval_id="ali_local_jump", auxiliary_camera_id="aux_cam", classification="uncertain",
        main={"source_id": "src_main", "start_ticks": 0, "end_ticks": 120_000},
        auxiliary=None, evidence=ev_local_jump,
    ).evidence["code"] == "probe_inconsistent"
    forged_jump_evidence = alignments._overlap_evidence(
        "fixed_offset_verified",
        records=ev_local_jump["probe_records"],  # type: ignore[arg-type]
        offsets=[0, 4_800, 4_800],
    )
    with pytest.raises(AlignmentError, match="local offset jump"):
        AlignmentInterval(
            interval_id="ali_forged_jump", auxiliary_camera_id="aux_cam", classification="mapped",
            main={"source_id": "src_main", "start_ticks": 0, "end_ticks": 120_000},
            auxiliary={"source_id": "src_aux", "start_ticks": 0, "end_ticks": 120_000},
            evidence=forged_jump_evidence,
        )


def test_weak_peak_coarse_candidate_flows_end_to_end_to_mapped_v5_artifact(
    tmp_path, monkeypatch
) -> None:
    from decimal import Decimal
    from types import SimpleNamespace

    from roughcut.application import alignments
    from roughcut.domain.alignment import (
        ALIGNMENT_TICKS_PER_SECOND,
        AUDALIGN_CORRELATION_ALGORITHM_NAME,
        AUDALIGN_CORRELATION_PROFILE_NAME,
        AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
        AUDALIGN_FALLBACK_PADDING_TICKS,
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

    executable = os.environ.get("ROUGHCUT_TEST_AUDALIGN_PYTHON")
    if not executable:
        pytest.skip("set ROUGHCUT_TEST_AUDALIGN_PYTHON to the hash-locked Audalign interpreter")

    rng = Random(2026)
    shared = [rng.randrange(500, 20_000) for _ in range(3_000)]
    noise = [rng.randrange(500, 20_000) for _ in range(3_000)]
    # Weak peak (~0.4202) with high separation (~0.26), matching noisy outdoor coarse score.
    weak_aux = [int(0.32 * s + 0.68 * n) for s, n in zip(shared, noise, strict=True)]
    lead_bins = 128
    main_mono = tuple(float(v) for v in shared[:-lead_bins])
    aux_mono = tuple(float(v) for v in weak_aux[lead_bins:])
    expected_coarse_b = lead_bins * 2_400  # +307,200 ticks (+2.56s)
    duration = len(main_mono) * 2_400

    main_path = tmp_path / "main.wav"
    aux_path = tmp_path / "aux.wav"
    main_path.write_bytes(b"main")
    aux_path.write_bytes(b"aux")
    main_source = SimpleNamespace(probe=SimpleNamespace(duration_ticks=duration))
    aux_source = SimpleNamespace(probe=SimpleNamespace(duration_ticks=duration))
    pair = SimpleNamespace(main_source_id="src_main", auxiliary_source_id="src_aux")
    camera = SimpleNamespace(camera_id="aux_cam", ordered_source_ids=("src_aux",), source_pairs=(pair,))
    main_group = AlignmentCameraGroup(camera_id="main", ordered_source_ids=("src_main",))
    pair_group = SimpleNamespace(camera=camera, pairs=(pair,))

    monkeypatch.setattr(alignments, "_resolve_source_path", lambda _r, s: main_path if s is main_source else aux_path)
    monkeypatch.setattr(alignments, "_assert_source_matches_frozen", lambda *args, **kwargs: None)
    # Primary v1 does not map; pair enters real localize_overlap -> active_overlap_windows_v6 -> _verify_overlap_v6.
    monkeypatch.setattr(
        alignments,
        "_correlate_v1_pair",
        lambda *args, **kwargs: (None, alignments._correlation_empty_evidence("no_candidate")),
    )
    from roughcut.domain.alignment import (
        AUDALIGN_FALLBACK_V6_PADDING_TICKS,
        AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
    )
    # Slight realistic crystal drift around expected_coarse_b (+307,200):
    # [+307,800, +307,650, +307,500, +307,350, +307,200] -> median +307,500.
    measured_samples = iter(
        (measured - expected_coarse_b + AUDALIGN_FALLBACK_V6_PADDING_TICKS)
        // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE
        for measured in (307_800, 307_650, 307_500, 307_350, 307_200)
    )
    monkeypatch.setattr(
        alignments,
        "verify_overlap_window",
        lambda *args, **kwargs: {
            "status": "verified",
            "lag_samples": next(measured_samples),
            "peak_score": "0.420000",
            "peak_z": "24.5000",
            "peak_ratio": "6.5000",
        },
    )

    envelopes = {
        "src_main": WaveformEnvelope(main_mono, (), (), decoded_duration_ticks=duration),
        "src_aux": WaveformEnvelope(aux_mono, (), (), decoded_duration_ticks=duration),
    }
    cam_result, intervals = alignments._process_correlation_camera(
        root=tmp_path,
        sources={"src_main": main_source, "src_aux": aux_source},  # type: ignore[dict-item]
        main_group=main_group,
        pair_group=pair_group,  # type: ignore[arg-type]
        main_wavs={"src_main": tmp_path / "main.wav"},
        alignment_python=Path(executable),
        ffmpeg=SimpleNamespace(command="ffmpeg"),  # type: ignore[arg-type]
        workspace=tmp_path,
        deadline=_Deadline(30),
        child_budget=ChildBudget(_Deadline(30), 536_870_912),
        workspace_budget=alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2),
        frozen_identity={},
        get_envelope=envelopes.__getitem__,
    )
    mapped = [item for item in intervals if item.classification == "mapped"]
    assert len(mapped) == 1
    assert mapped[0].evidence["verification_profile"]["version"] == AUDALIGN_TWO_STAGE_PROFILE_VERSION
    assert mapped[0].evidence["representative_b_ticks"] == 307_500
    assert mapped[0].evidence["max_local_offset_error_ticks"] == 300
    assert mapped[0].evidence["offset_change_ticks"] == -600

    digest = "d" * 64
    artifact = MulticamAlignmentArtifact(
        alignment_id="aln_weak_e2e_v5",
        project_id="proj_test",
        producer_operation_id="op_00000000000040008000000000000096",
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

def test_frozen_v4_artifact_remains_readable_with_first_window_representative() -> None:
    from roughcut.application import alignments
    from roughcut.domain.alignment import (
        ALIGNMENT_TICKS_PER_SECOND,
        AUDALIGN_CORRELATION_ALGORITHM_NAME,
        AUDALIGN_CORRELATION_PROFILE_NAME,
        AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
        AUDALIGN_TWO_STAGE_V4_ALGORITHM_VERSION,
        AUDALIGN_TWO_STAGE_V4_PROFILE_VERSION,
        AlignmentAlgorithm,
        AlignmentCamera,
        AlignmentCameraGroup,
        AlignmentInterval,
        AlignmentSourceBasis,
        AlignmentSourceFingerprint,
        AlignmentSummary,
        AlignmentVerificationProfile,
        MulticamAlignmentArtifact,
    )

    records = [
        {
            "percentage": pct,
            "main_start_ticks": start - 30_000,
            "auxiliary_start_ticks": start,
            "auxiliary_end_ticks": start + 1_200_000,
            "native_offset_seconds": native,
            "derived_b_ticks": offset,
        }
        for pct, start, native, offset in (
            (20, 120_000, "0.25", 0),
            (50, 1_440_000, "0.26", 1_200),
            (80, 2_760_000, "0.26", 1_200),
        )
    ]
    v4_evidence = alignments._overlap_evidence(
        "fixed_offset_verified",
        records=records,
        offsets=[0, 1_200, 1_200],
        profile_version=AUDALIGN_TWO_STAGE_V4_PROFILE_VERSION,
    )
    assert v4_evidence["representative_b_ticks"] == 0
    assert v4_evidence["max_local_offset_error_ticks"] == 1_200
    duration = 14_400_000
    digest = "c" * 64
    artifact = MulticamAlignmentArtifact(
        alignment_id="aln_v4_legacy",
        project_id="proj_test",
        producer_operation_id="op_00000000000040008000000000000094",
        created_at=alignments._now(),
        request_hash=digest,
        input_hash=digest,
        algorithm=AlignmentAlgorithm(
            name=AUDALIGN_CORRELATION_ALGORITHM_NAME,
            version=AUDALIGN_TWO_STAGE_V4_ALGORITHM_VERSION,
            upstream_commit=AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
            accuracy=None,
            num_processors=None,
            mapping_model="fixed_offset_equal_speed",
            ticks_per_second=ALIGNMENT_TICKS_PER_SECOND,
            verification_profile=AlignmentVerificationProfile(
                name=AUDALIGN_CORRELATION_PROFILE_NAME,
                version=AUDALIGN_TWO_STAGE_V4_PROFILE_VERSION,
            ),
        ),
        main_camera=AlignmentCameraGroup(camera_id="main", ordered_source_ids=("src_main",)),
        auxiliary_cameras=(
            AlignmentCamera(
                camera_id="aux_cam",
                ordered_source_ids=("src_aux",),
                status="complete",
                mapped_ticks=duration,
                missing_ticks=0,
                uncertain_ticks=0,
                conflict_ticks=0,
                errors=(),
            ),
        ),
        source_basis=(
            AlignmentSourceBasis("aux_cam", "src_aux", AlignmentSourceFingerprint(3, 1, digest), duration),
            AlignmentSourceBasis("main", "src_main", AlignmentSourceFingerprint(4, 1, digest), duration),
        ),
        intervals=(
            AlignmentInterval(
                interval_id="ali_v4_map",
                auxiliary_camera_id="aux_cam",
                classification="mapped",
                main={"source_id": "src_main", "start_ticks": 0, "end_ticks": duration},
                auxiliary={"source_id": "src_aux", "start_ticks": 0, "end_ticks": duration},
                evidence=v4_evidence,
            ),
        ),
        summary=AlignmentSummary(
            total_main_ticks=duration,
            camera_count=1,
            mapped_ticks=duration,
            missing_ticks=0,
            uncertain_ticks=0,
            conflict_ticks=0,
        ),
    )
    assert MulticamAlignmentArtifact.from_dict(artifact.to_dict()) == artifact


def test_v6_silent_window_tolerance_and_tightened_two_of_three_gate(tmp_path, monkeypatch) -> None:
    from roughcut.application import alignments
    from roughcut.application.alignment_overlap import PlannedV6Window
    from roughcut.domain.alignment import (
        AUDALIGN_FALLBACK_V6_PADDING_TICKS,
        AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
        AlignmentError,
        AlignmentInterval,
    )

    workspace = alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2)

    def run_v6(planned, payloads, *, coarse_b=0, window_ticks=1_200_000):
        it = iter(payloads)
        monkeypatch.setattr(alignments, "verify_overlap_window", lambda *a, **k: next(it))
        return alignments._verify_overlap_v6(
            main_path=tmp_path / "m.wav",
            auxiliary_path=tmp_path / "a.wav",
            planned_windows=planned,
            window_ticks=window_ticks,
            coarse_b=coarse_b,
            alignment_python=tmp_path / "py",
            ffmpeg=type("F", (), {"command": "ffmpeg"})(),  # type: ignore[arg-type]
            workspace=tmp_path,
            child_budget=None,  # type: ignore[arg-type]
            workspace_budget=workspace,
            check_sources=lambda: None,
        )

    def ok(delta_ticks: int = 0, score: str = "0.250000", z: str = "18.0000", ratio: str = "5.0000"):
        return {
            "status": "verified",
            "lag_samples": (AUDALIGN_FALLBACK_V6_PADDING_TICKS + delta_ticks)
            // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
            "peak_score": score,
            "peak_z": z,
            "peak_ratio": ratio,
        }

    p5 = tuple(
        PlannedV6Window(pct, (10 + idx * 100) * TICKS_PER_SECOND, active=(idx != 2))
        for idx, pct in enumerate((10, 30, 50, 70, 90))
    )
    # 4/5 verified with 1 silent slice -> passes (Defect A)
    rep, ev, drift = run_v6(p5, [ok(0), ok(300), ok(600), ok(900)])
    assert rep == 300 and not drift and ev["code"] == "fixed_offset_verified"
    assert ev["support_probe_count"] == 4
    side = {"source_id": "src_main", "start_ticks": 0, "end_ticks": 120_000}
    iv = AlignmentInterval("ali_4of5", "cam", "mapped", side, {**side, "source_id": "src_aux"}, ev)
    assert AlignmentInterval.from_dict(iv.to_dict()) == iv

    # 3/5 verified with 1 silent + 1 unmatched -> passes
    rep3, ev3, drift3 = run_v6(
        p5, [ok(0), {"status": "unmatched", "lag_samples": None, "peak_score": "0.020000", "peak_z": "3.5000", "peak_ratio": "1.1000"}, ok(300), ok(600)],
    )
    assert rep3 == 300 and not drift3 and ev3["support_probe_count"] == 3

    # 2/5 verified -> rejected (insufficient support, not offset conflict)
    rep25, ev25, drift25 = run_v6(
        p5, [ok(0), {"status": "silent", "lag_samples": None, "peak_score": None, "peak_z": None, "peak_ratio": None}, {"status": "silent", "lag_samples": None, "peak_score": None, "peak_z": None, "peak_ratio": None}, ok(0)],
    )
    assert rep25 is None and not drift25 and ev25["code"] == "no_candidate"

    # 2/3 verified with 1 silent + tightened gate (<=20ms, score>=0.08, z>=10, ratio>=1.6) -> passes
    p3 = (
        PlannedV6Window(20, 10 * TICKS_PER_SECOND, True),
        PlannedV6Window(50, 100 * TICKS_PER_SECOND, False),
        PlannedV6Window(80, 200 * TICKS_PER_SECOND, True),
    )
    rep23, ev23, drift23 = run_v6(p3, [ok(0), ok(1_500)])
    assert rep23 == 0 and not drift23 and ev23["support_probe_count"] == 2
    iv23 = AlignmentInterval("ali_2of3", "cam", "mapped", side, {**side, "source_id": "src_aux"}, ev23)
    assert AlignmentInterval.from_dict(iv23.to_dict()) == iv23

    # 2/3 weak z (7.5 < 10.0) -> rejected
    rep_w, ev_w, _ = run_v6(p3, [ok(0, z="7.5000"), ok(300, z="7.5000")])
    assert rep_w is None and ev_w["code"] == "no_candidate"

    # 2/3 spread exceeding pairwise drift on 190s span (3600 > 3540) -> probe_inconsistent
    rep_s, ev_s, drift_s = run_v6(p3, [ok(0), ok(3_600)])
    assert rep_s is None and drift_s is True and ev_s["code"] == "probe_inconsistent"

    # 2/3 spread > 2400 ticks even when within generic 50ppm floor (e.g. 3600 over 300s = 100ppm, or 3000 over 500s)
    # MUST return has_offset_conflict=True (probe_inconsistent) so later fallback stages cannot mask observed offset shift!
    p3_300s = (
        PlannedV6Window(20, 10 * TICKS_PER_SECOND, True),
        PlannedV6Window(50, 160 * TICKS_PER_SECOND, False),
        PlannedV6Window(80, 310 * TICKS_PER_SECOND, True),
    )
    rep_300, ev_300, drift_300 = run_v6(p3_300s, [ok(0), ok(3_600)])
    assert rep_300 is None and drift_300 is True and ev_300["code"] == "probe_inconsistent"
    iv_300 = AlignmentInterval("ali_2of3_drift", "cam", "uncertain", side, None, ev_300)
    assert AlignmentInterval.from_dict(iv_300.to_dict()) == iv_300

    p3_long = (
        PlannedV6Window(20, 10 * TICKS_PER_SECOND, True),
        PlannedV6Window(50, 260 * TICKS_PER_SECOND, False),
        PlannedV6Window(80, 510 * TICKS_PER_SECOND, True),
    )
    rep_sl, ev_sl, drift_sl = run_v6(p3_long, [ok(0), ok(3_000)])
    assert rep_sl is None and drift_sl is True and ev_sl["code"] == "probe_inconsistent"

    # 2/3 with 3rd window ambiguous -> rejected
    p3_all = tuple(PlannedV6Window(w.percentage, w.main_start_ticks, True) for w in p3)
    rep_a, ev_a, _ = run_v6(
        p3_all,
        [ok(0), {"status": "ambiguous", "lag_samples": None, "peak_score": "0.300000", "peak_z": "15.0000", "peak_ratio": "1.0500"}, ok(0)],
    )
    assert rep_a is None and ev_a["code"] == "no_candidate"

    # Forged 2/3 artifact bypassing tightened z gate fails closed on readback validation
    forged = dict(ev23)
    forged["probe_records"] = [
        {**rec, "peak_z": "7.5000"} if rec["status"] == "verified" else rec
        for rec in ev23["probe_records"]  # type: ignore[index]
    ]
    with pytest.raises(AlignmentError, match="consensus"):
        AlignmentInterval("ali_forged_2of3", "cam", "mapped", side, {**side, "source_id": "src_aux"}, forged)


def test_v6_rejects_100ppm_drift_on_distant_verified_window_and_short_circuits(
    tmp_path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from roughcut.application import alignments
    from roughcut.application.alignment_overlap import PlannedV6Window
    from roughcut.domain.alignment import (
        AUDALIGN_FALLBACK_V6_PADDING_TICKS,
        AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
        AlignmentCameraGroup,
        AlignmentError,
        AlignmentInterval,
    )

    workspace = alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2)

    def ok(delta_ticks: int):
        return {
            "status": "verified",
            "lag_samples": (AUDALIGN_FALLBACK_V6_PADDING_TICKS + delta_ticks)
            // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
            "peak_score": "0.350000",
            "peak_z": "25.0000",
            "peak_ratio": "6.0000",
        }

    # Exact Advisor R1 P1 #3 counterexample: 0/200/400/900s at 100 ppm -> 0/20/40/90ms
    # (0, 2400, 4800, 10800 ticks) plus 1 silent window.
    planned_drift = (
        PlannedV6Window(10, 10 * TICKS_PER_SECOND, True),
        PlannedV6Window(30, 210 * TICKS_PER_SECOND, True),
        PlannedV6Window(50, 410 * TICKS_PER_SECOND, True),
        PlannedV6Window(70, 650 * TICKS_PER_SECOND, False),
        PlannedV6Window(90, 910 * TICKS_PER_SECOND, True),
    )
    payloads = iter([ok(0), ok(2_400), ok(4_800), ok(10_800)])
    monkeypatch.setattr(alignments, "verify_overlap_window", lambda *a, **k: next(payloads))
    rep, ev, drift = alignments._verify_overlap_v6(
        main_path=tmp_path / "m.wav",
        auxiliary_path=tmp_path / "a.wav",
        planned_windows=planned_drift,
        window_ticks=1_200_000,
        coarse_b=0,
        alignment_python=tmp_path / "py",
        ffmpeg=SimpleNamespace(command="ffmpeg"),  # type: ignore[arg-type]
        workspace=tmp_path,
        child_budget=None,  # type: ignore[arg-type]
        workspace_budget=workspace,
        check_sources=lambda: None,
    )
    assert rep is None and drift is True and ev["code"] == "probe_inconsistent"
    side = {"source_id": "src_main", "start_ticks": 0, "end_ticks": 120_000}
    iv_unc = AlignmentInterval("ali_drift_unc", "cam", "uncertain", side, None, ev)
    assert AlignmentInterval.from_dict(iv_unc.to_dict()) == iv_unc
    forged_mapped = {
        **ev,
        "code": "fixed_offset_verified",
        "support_probe_count": 3,
        "cluster_spread_ticks": 4_800,
        "representative_b_ticks": 2_400,
        "max_local_offset_error_ticks": 2_400,
        "offset_change_ticks": 4_800,
    }
    with pytest.raises(AlignmentError, match="consensus"):
        AlignmentInterval("ali_forged_drift", "cam", "mapped", side, {**side, "source_id": "src_aux"}, forged_mapped)

    # Exact Advisor R2 P1 #3 short-circuit: once Stage 2 observes probe_inconsistent,
    # Stage 3 waveform localization MUST NOT run to overwrite observed drift.
    main_path = tmp_path / "m2.wav"
    aux_path = tmp_path / "a2.wav"
    main_path.write_bytes(b"m")
    aux_path.write_bytes(b"a")
    dur = 1_000 * TICKS_PER_SECOND
    main_src = SimpleNamespace(probe=SimpleNamespace(duration_ticks=dur))
    aux_src = SimpleNamespace(probe=SimpleNamespace(duration_ticks=dur))
    pair = SimpleNamespace(main_source_id="src_main", auxiliary_source_id="src_aux")
    cam = SimpleNamespace(camera_id="aux_cam", ordered_source_ids=("src_aux",), source_pairs=(pair,))
    monkeypatch.setattr(alignments, "_resolve_source_path", lambda _r, s: main_path if s is main_src else aux_path)
    monkeypatch.setattr(alignments, "_assert_source_matches_frozen", lambda *a, **k: None)
    monkeypatch.setattr(alignments, "localize_overlap", lambda *a, **k: (0, "localized"))
    monkeypatch.setattr(alignments, "active_overlap_windows_v6", lambda *a, **k: (planned_drift, 1_200_000))
    payloads2 = iter([ok(0), ok(2_400), ok(4_800), ok(10_800)])
    monkeypatch.setattr(alignments, "verify_overlap_window", lambda *a, **k: next(payloads2))
    monkeypatch.setattr(
        alignments,
        "localize_waveform_overlap",
        lambda *a, **k: pytest.fail("Stage 3 must not run after verified probe_inconsistent drift"),
    )
    env = WaveformEnvelope((0.5,) * 100, (), (), decoded_duration_ticks=dur)
    _cam_res, intervals = alignments._process_correlation_camera(
        root=tmp_path,
        sources={"src_main": main_src, "src_aux": aux_src},  # type: ignore[dict-item]
        main_group=AlignmentCameraGroup("main", ("src_main",)),
        pair_group=SimpleNamespace(camera=cam, pairs=(pair,)),  # type: ignore[arg-type]
        main_wavs={},
        alignment_python=tmp_path / "py",
        ffmpeg=SimpleNamespace(command="ffmpeg"),  # type: ignore[arg-type]
        workspace=tmp_path,
        deadline=_Deadline(30),
        child_budget=ChildBudget(_Deadline(30), 536_870_912),
        workspace_budget=workspace,
        frozen_identity={},
        get_envelope=lambda _sid: env,
    )
    assert [iv.classification for iv in intervals] == ["uncertain"]
    assert intervals[0].evidence["code"] == "probe_inconsistent"


def test_v6_uniform_silence_does_not_block_energy_aware_same_coarse_b(
    tmp_path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from roughcut.application import alignments
    from roughcut.application.alignment_overlap import PlannedV6Window
    from roughcut.domain.alignment import (
        AUDALIGN_FALLBACK_V6_PADDING_TICKS,
        AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
        AlignmentCameraGroup,
    )

    main_path = tmp_path / "m.wav"
    aux_path = tmp_path / "a.wav"
    main_path.write_bytes(b"m")
    aux_path.write_bytes(b"a")
    dur = 100 * TICKS_PER_SECOND
    main_src = SimpleNamespace(probe=SimpleNamespace(duration_ticks=dur))
    aux_src = SimpleNamespace(probe=SimpleNamespace(duration_ticks=dur))
    pair = SimpleNamespace(main_source_id="src_main", auxiliary_source_id="src_aux")
    cam = SimpleNamespace(camera_id="aux_cam", ordered_source_ids=("src_aux",), source_pairs=(pair,))

    monkeypatch.setattr(alignments, "_resolve_source_path", lambda _r, s: main_path if s is main_src else aux_path)
    monkeypatch.setattr(alignments, "_assert_source_matches_frozen", lambda *a, **k: None)
    monkeypatch.setattr(
        alignments,
        "_correlate_v1_pair",
        lambda *a, **k: (10 * TICKS_PER_SECOND, alignments._correlation_empty_evidence("fixed_offset_verified")),
    )
    monkeypatch.setattr(alignments, "localize_overlap", lambda *a, **k: (10 * TICKS_PER_SECOND, "localized"))

    uniform_starts = {w.main_start_ticks for w in alignments.uniform_overlap_windows_v6(dur, dur, 10 * TICKS_PER_SECOND)[0]}
    energy_planned = tuple(
        PlannedV6Window(pct, (15 + idx * 15) * TICKS_PER_SECOND, True)
        for idx, pct in enumerate((10, 30, 50, 70, 90))
    )
    monkeypatch.setattr(alignments, "active_overlap_windows_v6", lambda *a, **k: (energy_planned, 1_200_000))

    def fake_verify(*args, against_start_ticks, **kwargs):
        main_start = against_start_ticks + AUDALIGN_FALLBACK_V6_PADDING_TICKS
        if main_start in uniform_starts:
            return {"status": "silent", "lag_samples": None, "peak_score": None, "peak_z": None, "peak_ratio": None}
        return {
            "status": "verified",
            "lag_samples": AUDALIGN_FALLBACK_V6_PADDING_TICKS // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
            "peak_score": "0.400000",
            "peak_z": "22.0000",
            "peak_ratio": "6.0000",
        }

    monkeypatch.setattr(alignments, "verify_overlap_window", fake_verify)
    env = WaveformEnvelope((0.5,) * 100, (), (), decoded_duration_ticks=dur)
    _cam_res, intervals = alignments._process_correlation_camera(
        root=tmp_path,
        sources={"src_main": main_src, "src_aux": aux_src},  # type: ignore[dict-item]
        main_group=AlignmentCameraGroup("main", ("src_main",)),
        pair_group=SimpleNamespace(camera=cam, pairs=(pair,)),  # type: ignore[arg-type]
        main_wavs={"src_main": main_path},
        alignment_python=tmp_path / "py",
        ffmpeg=SimpleNamespace(command="ffmpeg"),  # type: ignore[arg-type]
        workspace=tmp_path,
        deadline=_Deadline(30),
        child_budget=ChildBudget(_Deadline(30), 536_870_912),
        workspace_budget=alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2),
        frozen_identity={},
        get_envelope=lambda _sid: env,
    )
    mapped = [iv for iv in intervals if iv.classification == "mapped"]
    assert len(mapped) == 1
    assert mapped[0].evidence["representative_b_ticks"] == 10 * TICKS_PER_SECOND


def test_v6_aux_longer_than_main_recovers_after_wrong_envelope_lag_and_reverse_sign(
    tmp_path, monkeypatch
) -> None:
    from array import array

    from test_bbc_alignment_e2e import _write_wav

    from roughcut.application import alignments
    from roughcut.application.alignment_profile import reverse_source_relation_b
    from roughcut.application.projects import create_project
    from roughcut.application.sources import add_source
    from roughcut.domain.project import ImportMode

    # Verify reverse_source_relation_b exact sign symmetry:
    # main[M0] matches aux[A0 + delta] => b = main_t - aux_t = M0 - (A0 + delta)
    assert reverse_source_relation_b(10 * TICKS_PER_SECOND, 0, "30.23") == -20 * TICKS_PER_SECOND - 27_600
    assert reverse_source_relation_b(10 * TICKS_PER_SECOND, 0, "10.95") == -114_000

    _managed_alignment_fixture(monkeypatch)
    rng = Random(4242)
    rate = 8_000
    total_sec = 90
    pcm = array("h")
    while len(pcm) < total_sec * rate:
        pcm.extend([0] * rng.randint(0, 800))
        level = rng.randint(3_000, 26_000)
        pcm.extend(rng.randint(-level, level) for _ in range(rng.randint(300, 2_000)))

    # Main covers [20.23s..65.23s] (45s), Aux covers [0..85s] (85s > main!) -> true b = -20.23s
    main_start_sample = int(20.23 * rate)
    main_wav = tmp_path / "main_short.wav"
    aux_wav = tmp_path / "aux_long.wav"
    _write_wav(main_wav, pcm[main_start_sample : main_start_sample + 45 * rate])
    _write_wav(aux_wav, pcm[: 85 * rate])

    root = tmp_path / "project"
    project = create_project(root, "Aux longer", frame_rate=25)
    project = add_source(root, main_wav, ImportMode.LINKED, expected_revision=project.revision)
    project = add_source(root, aux_wav, ImportMode.LINKED, expected_revision=project.revision)
    main_id, aux_id = (s.source_id for s in project.sources)

    # Simulate Stage 2 envelope returning a WRONG localized lag (+5s) -> Stage 3 waveform MUST recover -20.23s!
    monkeypatch.setattr(alignments, "localize_overlap", lambda *a, **k: (5 * TICKS_PER_SECOND, "localized"))

    outcome = alignments.run_align_multicam(
        root,
        operation_id="op_00000000000040008000000000000061",
        alignment_id="aln_aux_longer_v6",
        expected_revision=project.revision,
        main_audio_stable=True,
        main_camera={"camera_id": "main", "ordered_source_ids": [main_id]},
        auxiliary_cameras=[{
            "camera_id": "aux",
            "ordered_source_ids": [aux_id],
            "source_pairs": [{"main_source_id": main_id, "auxiliary_source_id": aux_id}],
        }],
        max_temporary_disk_bytes=536_870_912,
        max_analysis_memory_bytes=4_294_967_296,
        max_runtime_seconds=120,
    )
    assert outcome.record.status == "succeeded" and outcome.artifact is not None
    mapped = [iv for iv in outcome.artifact.intervals if iv.classification == "mapped"]
    assert len(mapped) == 1
    expected_b = int(round(-20.23 * TICKS_PER_SECOND))
    assert abs(mapped[0].evidence["representative_b_ticks"] - expected_b) <= 600


def test_v6_ultra_quiet_aux_with_loud_distractor_and_periodic_rejection(
    tmp_path, monkeypatch
) -> None:
    import math
    import subprocess
    from array import array

    from test_bbc_alignment_e2e import _write_wav

    from roughcut.application import alignment_overlap, alignments
    from roughcut.application.projects import create_project
    from roughcut.application.sources import add_source
    from roughcut.domain.project import ImportMode

    ffmpeg = _managed_alignment_fixture(monkeypatch)
    rng = Random(9911)
    rate = 8_000
    main_sec = 95
    pcm = array("h")
    while len(pcm) < main_sec * rate:
        pcm.extend([0] * rng.randint(0, 600))
        level = rng.randint(4_000, 20_000)
        pcm.extend(rng.randint(-level, level) for _ in range(rng.randint(300, 1_800)))
    # Inject a huge 0 dB distractor burst at [20..24s] (unrelated to aux)
    for idx in range(20 * rate, 24 * rate):
        pcm[idx] = rng.choice((-32_000, 32_000))

    main_wav = tmp_path / "main_distractor.wav"
    _write_wav(main_wav, pcm[: main_sec * rate])
    # Aux is 35s (< 45s short clip), true offset b = +55s, attenuated to -51.2 dB!
    aux_raw = tmp_path / "aux_raw.wav"
    aux_quiet = tmp_path / "aux_quiet.wav"
    _write_wav(aux_raw, pcm[55 * rate : 90 * rate])
    subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(aux_raw), "-af", "volume=-51.2dB", str(aux_quiet)],
        check=True, capture_output=True,
    )

    root = tmp_path / "project_quiet"
    project = create_project(root, "Quiet aux", frame_rate=25)
    project = add_source(root, main_wav, ImportMode.LINKED, expected_revision=project.revision)
    project = add_source(root, aux_quiet, ImportMode.LINKED, expected_revision=project.revision)
    main_id, aux_id = (s.source_id for s in project.sources)

    outcome = alignments.run_align_multicam(
        root,
        operation_id="op_00000000000040008000000000000062",
        alignment_id="aln_quiet_v6",
        expected_revision=project.revision,
        main_audio_stable=True,
        main_camera={"camera_id": "main", "ordered_source_ids": [main_id]},
        auxiliary_cameras=[{
            "camera_id": "aux",
            "ordered_source_ids": [aux_id],
            "source_pairs": [{"main_source_id": main_id, "auxiliary_source_id": aux_id}],
        }],
        max_temporary_disk_bytes=536_870_912,
        max_analysis_memory_bytes=4_294_967_296,
        max_runtime_seconds=120,
    )
    assert outcome.record.status == "succeeded" and outcome.artifact is not None
    mapped = [iv for iv in outcome.artifact.intervals if iv.classification == "mapped"]
    assert len(mapped) == 1
    assert abs(mapped[0].evidence["representative_b_ticks"] - 55 * TICKS_PER_SECOND) <= 600

    # Pure repeating 440 Hz tone -> verify_overlap_window rejects as unmatched (low z due to dense sidelobes)
    tone = array("h", [int(15_000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(10 * rate)])
    tone_wav = tmp_path / "tone.wav"
    _write_wav(tone_wav, tone)
    res_tone = alignment_overlap.verify_overlap_window(
        tone_wav,
        tone_wav,
        against_start_ticks=0,
        main_length_ticks=5 * TICKS_PER_SECOND,
        auxiliary_start_ticks=TICKS_PER_SECOND,
        window_ticks=3 * TICKS_PER_SECOND,
        ffmpeg_command=ffmpeg,
        alignment_python=Path(os.environ["ROUGHCUT_TEST_AUDALIGN_PYTHON"]),
        workspace=tmp_path,
        budget=ChildBudget(_Deadline(30), 536_870_912),
    )
    assert res_tone["status"] == "unmatched"

    # Sparse periodic impulse train (repeating broadband burst every 0.35s) ->
    # high peak_z (>= 7.0) with rival peak >= 20ms away => MUST classify ambiguous (peak_ratio < 1.35)
    click_rng = Random(777)
    period = int(0.35 * rate)
    burst = [click_rng.randint(-28_000, 28_000) for _ in range(80)]
    clicks = array("h", [0] * (10 * rate))
    for start_idx in range(0, len(clicks) - len(burst), period):
        for offset_i, sample in enumerate(burst):
            clicks[start_idx + offset_i] = sample
    clicks_wav = tmp_path / "clicks.wav"
    _write_wav(clicks_wav, clicks)
    res_clicks = alignment_overlap.verify_overlap_window(
        clicks_wav,
        clicks_wav,
        against_start_ticks=0,
        main_length_ticks=5 * TICKS_PER_SECOND,
        auxiliary_start_ticks=TICKS_PER_SECOND,
        window_ticks=3 * TICKS_PER_SECOND,
        ffmpeg_command=ffmpeg,
        alignment_python=Path(os.environ["ROUGHCUT_TEST_AUDALIGN_PYTHON"]),
        workspace=tmp_path,
        budget=ChildBudget(_Deadline(30), 536_870_912),
    )
    assert res_clicks["status"] == "ambiguous"


def test_v5_mixed_v1_primary_artifact_remains_readable_while_v6_rejects_v1_mapped() -> None:
    from roughcut.application import alignments
    from roughcut.domain.alignment import (
        ALIGNMENT_TICKS_PER_SECOND,
        AUDALIGN_CORRELATION_ALGORITHM_NAME,
        AUDALIGN_CORRELATION_PROFILE_NAME,
        AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
        AUDALIGN_TWO_STAGE_ALGORITHM_VERSION,
        AUDALIGN_TWO_STAGE_PROFILE_VERSION,
        AUDALIGN_TWO_STAGE_V5_ALGORITHM_VERSION,
        AUDALIGN_TWO_STAGE_V5_PROFILE_VERSION,
        AlignmentAlgorithm,
        AlignmentCamera,
        AlignmentCameraGroup,
        AlignmentError,
        AlignmentInterval,
        AlignmentSourceBasis,
        AlignmentSourceFingerprint,
        AlignmentSummary,
        AlignmentVerificationProfile,
        MulticamAlignmentArtifact,
    )

    duration = 14_400_000
    digest = "e" * 64
    v1_mapped_ev = alignments._build_correlation_evidence(
        code="fixed_offset_verified",
        probe_records=[
            {
                "percentage": pct,
                "auxiliary_start_ticks": start,
                "auxiliary_end_ticks": start + 1_800_000,
                "native_offset_seconds": f"{start // TICKS_PER_SECOND}",
                "derived_b_ticks": 0,
            }
            for pct, start in ((20, 2_880_000), (50, 7_200_000), (80, 11_520_000))
        ],
        support=(0, 1, 2),
        spread=0,
        representative=0,
    )
    interval = AlignmentInterval(
        interval_id="ali_v1_primary",
        auxiliary_camera_id="aux_cam",
        classification="mapped",
        main={"source_id": "src_main", "start_ticks": 0, "end_ticks": duration},
        auxiliary={"source_id": "src_aux", "start_ticks": 0, "end_ticks": duration},
        evidence=v1_mapped_ev,
    )
    common = {
        "project_id": "proj_test",
        "producer_operation_id": "op_00000000000040008000000000000095",
        "created_at": alignments._now(),
        "request_hash": digest,
        "input_hash": digest,
        "main_camera": AlignmentCameraGroup("main", ("src_main",)),
        "auxiliary_cameras": (
            AlignmentCamera("aux_cam", ("src_aux",), "complete", duration, 0, 0, 0, ()),
        ),
        "source_basis": (
            AlignmentSourceBasis("aux_cam", "src_aux", AlignmentSourceFingerprint(3, 1, digest), duration),
            AlignmentSourceBasis("main", "src_main", AlignmentSourceFingerprint(4, 1, digest), duration),
        ),
        "intervals": (interval,),
        "summary": AlignmentSummary(duration, 1, duration, 0, 0, 0),
    }

    # Frozen v5 artifact with mixed v1-primary mapped evidence MUST remain readable!
    v5_artifact = MulticamAlignmentArtifact(
        alignment_id="aln_v5_mixed_v1",
        algorithm=AlignmentAlgorithm(
            AUDALIGN_CORRELATION_ALGORITHM_NAME,
            AUDALIGN_TWO_STAGE_V5_ALGORITHM_VERSION,
            AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
            None, None, "fixed_offset_equal_speed", ALIGNMENT_TICKS_PER_SECOND,
            AlignmentVerificationProfile(AUDALIGN_CORRELATION_PROFILE_NAME, AUDALIGN_TWO_STAGE_V5_PROFILE_VERSION),
        ),
        **common,  # type: ignore[arg-type]
    )
    assert MulticamAlignmentArtifact.from_dict(v5_artifact.to_dict()) == v5_artifact

    # v6 artifact MUST reject v1 mapped evidence (every v6 mapped interval requires v6 normalized verification)
    with pytest.raises(AlignmentError, match="mismatched verification profile"):
        MulticamAlignmentArtifact(
            alignment_id="aln_v6_forged_v1",
            algorithm=AlignmentAlgorithm(
                AUDALIGN_CORRELATION_ALGORITHM_NAME,
                AUDALIGN_TWO_STAGE_ALGORITHM_VERSION,
                AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
                None, None, "fixed_offset_equal_speed", ALIGNMENT_TICKS_PER_SECOND,
                AlignmentVerificationProfile(AUDALIGN_CORRELATION_PROFILE_NAME, AUDALIGN_TWO_STAGE_PROFILE_VERSION),
            ),
            **common,  # type: ignore[arg-type]
        )


def test_v6_tonal_floor_accepts_true_match_and_rejects_shared_hum_mismatch(
    tmp_path: Path,
) -> None:
    """Verify tonal-floor regime accepts high-score/high-ratio match over hum but rejects shared hum on unrelated audio."""
    import json
    import subprocess
    from roughcut.adapters import audalign
    from roughcut.domain.alignment import evaluate_v6_probe_consensus

    executable = os.environ.get("ROUGHCUT_TEST_AUDALIGN_PYTHON")
    if not executable:
        pytest.skip("set ROUGHCUT_TEST_AUDALIGN_PYTHON to the hash-locked Audalign interpreter")
    worker = Path(audalign.__file__).with_name("overlap_worker.py")
    sr = 4_000
    n = 15 * sr
    m = 19 * sr
    true_lag = 8_000

    # Run inside managed alignment python where numpy is installed.
    script = f"""
import json, numpy as np
from importlib.machinery import SourceFileLoader
mod = SourceFileLoader("overlap_worker", {str(worker)!r}).load_module()
rng = np.random.default_rng(7)
def bp(x):
    return np.convolve(x, [0.25, 0.5, 0.25], mode="same")
t_m = np.arange({m}) / {sr}
t_n = np.arange({n}) / {sr}
# True match riding on 30% steady 440Hz tone
sig = bp(rng.standard_normal({m})) * 0.03 + 0.025 * np.sin(2 * np.pi * 440 * t_m)
true_res = mod.verify_window(sig.astype(np.float32), sig[{true_lag}:{true_lag + n}].astype(np.float32), 160, 200)
# Unrelated noise sharing the exact same 440Hz hum MUST be rejected (ratio ~ 1.0)
a_hum = bp(rng.standard_normal({m})) * 0.05 + 0.05 * np.sin(2 * np.pi * 440 * t_m)
b_hum = bp(rng.standard_normal({n})) * 0.05 + 0.05 * np.sin(2 * np.pi * 440 * t_n)
hum_res = mod.verify_window(a_hum.astype(np.float32), b_hum.astype(np.float32), 160, 200)
# Competing strong peaks in tonal-floor regime (score>=0.35, 2.5<=z<7.0, ratio<1.80) MUST be "ambiguous"
phrase = bp(rng.standard_normal({n})) * 0.05 + 0.02 * np.sin(2 * np.pi * 440 * t_n)
main_dup = np.zeros({m}, dtype=np.float64)
main_dup[4000:4000+{n}] += phrase
main_dup[8000:8000+{n}] += phrase * 0.98
dup_res = mod.verify_window(main_dup.astype(np.float32), phrase.astype(np.float32), 160, 200)
print(json.dumps({{"true": true_res, "hum": hum_res, "dup": dup_res}}))
"""
    proc = subprocess.run(
        [str(executable), "-I", "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["true"]["status"] == "verified"
    assert payload["true"]["lag_samples"] == true_lag
    assert payload["hum"]["status"] == "unmatched"
    assert payload["hum"]["lag_samples"] is None
    assert payload["dup"]["status"] == "ambiguous"
    assert payload["dup"]["lag_samples"] is None

    # Domain consensus + artifact readback must accept the tonal-floor metrics on 3/3
    # AND reject 2/3 when the 3rd window is tonal-floor "ambiguous"!
    tonal_probes = [
        {
            "percentage": pct,
            "auxiliary_start_ticks": idx * 1_200_000,
            "auxiliary_end_ticks": idx * 1_200_000 + 1_200_000,
            "main_start_ticks": idx * 1_200_000,
            "native_offset_seconds": "0.000000",
            "derived_b_ticks": 0,
            "status": "verified",
            "peak_score": payload["true"]["peak_score"],
            "peak_z": payload["true"]["peak_z"],
            "peak_ratio": payload["true"]["peak_ratio"],
        }
        for idx, pct in enumerate((20, 50, 80))
    ]
    ok, rep, spread, residual, change, drift = evaluate_v6_probe_consensus(tonal_probes)
    assert ok is True and rep == 0 and spread == 0 and residual == 0 and change == 0 and drift is False

    ambig_probes = [
        tonal_probes[0],
        {
            "percentage": 50,
            "auxiliary_start_ticks": 1_200_000,
            "auxiliary_end_ticks": 2_400_000,
            "main_start_ticks": 1_200_000,
            "native_offset_seconds": None,
            "derived_b_ticks": None,
            "status": payload["dup"]["status"],
            "peak_score": payload["dup"]["peak_score"],
            "peak_z": payload["dup"]["peak_z"],
            "peak_ratio": payload["dup"]["peak_ratio"],
        },
        tonal_probes[2],
    ]
    ok_amb, rep_amb, *_ = evaluate_v6_probe_consensus(ambig_probes)
    assert ok_amb is False and rep_amb is None


def test_v6_drift_short_circuits_even_when_sibling_window_fails_decode_or_worker(
    tmp_path, monkeypatch
) -> None:
    """Advisor VERIFY R2 P1: sibling decode_failed/worker_failed must never swallow observed drift conflict."""
    from types import SimpleNamespace

    from roughcut.application import alignments
    from roughcut.application.alignment_overlap import PlannedV6Window
    from roughcut.domain.alignment import (
        AUDALIGN_FALLBACK_V6_PADDING_TICKS,
        AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
        AlignmentCameraGroup,
        AlignmentError,
        AlignmentInterval,
    )

    workspace = alignments._WorkspaceBudget(tmp_path, max_disk_bytes=64 * 1024**2)

    def ok(delta_ticks: int):
        return {
            "status": "verified",
            "lag_samples": (AUDALIGN_FALLBACK_V6_PADDING_TICKS + delta_ticks)
            // AUDALIGN_FALLBACK_V6_TICKS_PER_SAMPLE,
            "peak_score": "0.350000",
            "peak_z": "25.0000",
            "peak_ratio": "6.0000",
        }

    p3 = (
        PlannedV6Window(20, 10 * TICKS_PER_SECOND, True),
        PlannedV6Window(50, 160 * TICKS_PER_SECOND, True),
        PlannedV6Window(80, 310 * TICKS_PER_SECOND, True),
    )

    for fail_code in ("auxiliary_decode_failed", "worker_failed"):
        outcomes = iter([ok(0), AlignmentError(fail_code, "simulated window error"), ok(3_600)])

        def _fake_verify(*_a, **_k):
            item = next(outcomes)
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(alignments, "verify_overlap_window", _fake_verify)
        rep, ev, drift = alignments._verify_overlap_v6(
            main_path=tmp_path / "m.wav",
            auxiliary_path=tmp_path / "a.wav",
            planned_windows=p3,
            window_ticks=1_200_000,
            coarse_b=0,
            alignment_python=tmp_path / "py",
            ffmpeg=SimpleNamespace(command="ffmpeg"),  # type: ignore[arg-type]
            workspace=tmp_path,
            child_budget=None,  # type: ignore[arg-type]
            workspace_budget=workspace,
            check_sources=lambda: None,
        )
        assert rep is None and drift is True and ev["code"] == "probe_inconsistent"
        side = {"source_id": "src_main", "start_ticks": 0, "end_ticks": 120_000}
        iv = AlignmentInterval(f"ali_drift_{fail_code}", "cam", "uncertain", side, None, ev)
        assert AlignmentInterval.from_dict(iv.to_dict()) == iv
        with pytest.raises(AlignmentError, match="conflict"):
            AlignmentInterval(
                f"ali_forged_{fail_code}",
                "cam",
                "uncertain",
                side,
                None,
                {**ev, "code": fail_code},
            )

    # End-to-end: once Stage 2 observes 2 drifting windows + 1 decode_failed window,
    # Stage 3 waveform localization MUST NOT run to overwrite observed drift.
    main_path = tmp_path / "m_fail.wav"
    aux_path = tmp_path / "a_fail.wav"
    main_path.write_bytes(b"m")
    aux_path.write_bytes(b"a")
    dur = 400 * TICKS_PER_SECOND
    main_src = SimpleNamespace(probe=SimpleNamespace(duration_ticks=dur))
    aux_src = SimpleNamespace(probe=SimpleNamespace(duration_ticks=dur))
    pair = SimpleNamespace(main_source_id="src_main", auxiliary_source_id="src_aux")
    cam = SimpleNamespace(camera_id="aux_cam", ordered_source_ids=("src_aux",), source_pairs=(pair,))
    monkeypatch.setattr(alignments, "_resolve_source_path", lambda _r, s: main_path if s is main_src else aux_path)
    monkeypatch.setattr(alignments, "_assert_source_matches_frozen", lambda *a, **k: None)
    monkeypatch.setattr(alignments, "localize_overlap", lambda *a, **k: (0, "localized"))
    monkeypatch.setattr(alignments, "active_overlap_windows_v6", lambda *a, **k: (p3, 1_200_000))
    e2e_outcomes = iter([ok(0), AlignmentError("auxiliary_decode_failed", "drop"), ok(3_600)])

    def _fake_e2e_verify(*_a, **_k):
        item = next(e2e_outcomes)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(alignments, "verify_overlap_window", _fake_e2e_verify)
    monkeypatch.setattr(
        alignments,
        "localize_waveform_overlap",
        lambda *a, **k: pytest.fail("Stage 3 must not run after drift+decode_failed short-circuit"),
    )
    env = WaveformEnvelope((0.5,) * 100, (), (), decoded_duration_ticks=dur)
    _cam_res, intervals = alignments._process_correlation_camera(
        root=tmp_path,
        sources={"src_main": main_src, "src_aux": aux_src},  # type: ignore[dict-item]
        main_group=AlignmentCameraGroup("main", ("src_main",)),
        pair_group=SimpleNamespace(camera=cam, pairs=(pair,)),  # type: ignore[arg-type]
        main_wavs={},
        alignment_python=tmp_path / "py",
        ffmpeg=SimpleNamespace(command="ffmpeg"),  # type: ignore[arg-type]
        workspace=tmp_path,
        deadline=_Deadline(30),
        child_budget=ChildBudget(_Deadline(30), 536_870_912),
        workspace_budget=workspace,
        frozen_identity={},
        get_envelope=lambda _sid: env,
    )
    assert [iv.classification for iv in intervals] == ["uncertain"]
    assert intervals[0].evidence["code"] == "probe_inconsistent"
