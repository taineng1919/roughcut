"""Deterministic source-local overlap fixtures without private media."""

from random import Random

import pytest

from roughcut.application import alignment_profile
from roughcut.domain.time import TICKS_PER_SECOND


def test_long_auxiliary_maps_both_main_rolls_and_preserves_late_start() -> None:
    # Distinct, repeating within each 10 ms energy cell but never across cells.
    rng = Random(1919)
    envelope = [rng.randrange(1, 30_000) for _ in range(3_000)]
    auxiliary = envelope[300:2700]
    find_overlap = lambda a, b: alignment_profile.correlation_overlap(a, b)[0]
    # B = main time - auxiliary time, normalized independently for each roll.
    assert find_overlap(envelope[:1100], auxiliary) == 3 * TICKS_PER_SECOND
    assert find_overlap(envelope[1900:], auxiliary) == -16 * TICKS_PER_SECOND
    assert find_overlap(auxiliary, envelope[1900:]) == 16 * TICKS_PER_SECOND
    assert find_overlap(envelope[:1100], envelope[2200:]) is None


def test_short_overlap_below_half_the_shorter_source_and_ambiguity() -> None:
    rng = Random(40)
    envelope = [rng.randrange(1, 30_000) for _ in range(3_000)]
    find_overlap = lambda a, b: alignment_profile.correlation_overlap(a, b)[0]
    assert find_overlap(envelope[:1500], envelope[1100:]) == 11 * TICKS_PER_SECOND
    assert alignment_profile.correlation_overlap(envelope[:700], envelope[:700] * 2) == (
        None, "insufficient_probes",
    )


def test_weak_coarse_peak_between_unrelated_speech_envelopes_is_no_candidate() -> None:
    def envelope(seed: int) -> list[float]:
        rng = Random(seed)
        values: list[float] = []
        while len(values) < 3_000:
            values.extend([0.0] * rng.randrange(20, 101))
            level = rng.uniform(0.1, 1)
            values.extend(level * rng.uniform(0.25, 1) for _ in range(rng.randrange(40, 201)))
        return values[:3_000]

    assert alignment_profile.correlation_overlap(envelope(1919), envelope(1)) == (
        None, "no_candidate",
    )
    assert alignment_profile.correlation_overlap([0.0] * 3_000, envelope(1)) == (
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
        (["0.25", "0.258", "0.267"], False),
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
            main_duration=10 * TICKS_PER_SECOND, auxiliary_duration=10 * TICKS_PER_SECOND,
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
    import os
    import shutil
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    from test_bbc_alignment_e2e import _runtime, _write_wav

    from roughcut.adapters.alignment_store import AlignmentStore
    from roughcut.adapters.media_operation_store import MediaOperationStore
    from roughcut.application import alignments
    from roughcut.application.projects import create_project
    from roughcut.application.sources import add_source
    from roughcut.domain.alignment import AUDALIGN_OVERLAP_PROFILE_VERSION, AlignmentError
    from roughcut.domain.project import ImportMode

    executable = os.environ.get("ROUGHCUT_TEST_AUDALIGN_PYTHON")
    if not executable:
        pytest.skip("set ROUGHCUT_TEST_AUDALIGN_PYTHON to the hash-locked Audalign interpreter")
    assert Path(executable).is_file()
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    assert ffmpeg and ffprobe
    runtime = _runtime(ffmpeg, ffprobe)
    selection = SimpleNamespace(
        interpreter=executable, provider="audalign", provider_version="1.3.1",
        to_dict=lambda: {"provider": "audalign", "interpreter": executable},
    )
    runtime.binding.alignment_python = selection
    monkeypatch.setattr(alignments, "_load_persistent_runtime", lambda: runtime)
    monkeypatch.setattr(alignments, "validate_audalign_selection", lambda value: value)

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
    assert artifact.algorithm.verification_profile.version == AUDALIGN_OVERLAP_PROFILE_VERSION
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
