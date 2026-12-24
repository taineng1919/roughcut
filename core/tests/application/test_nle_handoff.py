from __future__ import annotations

import shutil
import struct
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import pytest
import test_workflows as workflow_fixtures
from test_multicam_alignment_continuation import (
    _adopt_without_alignment_runner,
    _fixture_alignment_artifact,
)
from test_workflows import _advance_to_export_review, _workflow_project

from roughcut import m2_7_public_capability
from roughcut.adapters.alignment_store import AlignmentStore
from roughcut.adapters.media_operation_store import MediaOperationStore
from roughcut.adapters.nle_time import fcpxml_time
from roughcut.adapters.project_store import ProjectStore
from roughcut.adapters.quicktime_timecode import SourceTimecodeResolution
from roughcut.adapters.workflow_store import WorkflowStore
from roughcut.application import multicam_continuation as continuation_module
from roughcut.application import nle_handoff
from roughcut.application.alignments import AlignmentOutcome
from roughcut.application.nle_handoff import (
    approve_nle_export,
    project_handoff_timeline,
)
from roughcut.application.sources import fingerprint_file
from roughcut.application.workflows import workflow_action
from roughcut.domain.alignment import (
    AUDALIGN_CORRELATION_ALGORITHM_NAME,
    AUDALIGN_CORRELATION_PROFILE_NAME,
    AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
    AUDALIGN_OVERLAP_PROBE_TICKS,
    AUDALIGN_TWO_STAGE_ALGORITHM_VERSION,
    AUDALIGN_TWO_STAGE_PROFILE_VERSION,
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
from roughcut.domain.brief import EditBrief
from roughcut.domain.edit import EditClip, EditDecision, EditProposal
from roughcut.domain.media_operation import (
    AlignmentOperationResult,
    MediaOperationFailure,
    MediaOperationRecord,
)
from roughcut.domain.nle_handoff import NleExportReceipt, NleHandoffError
from roughcut.domain.project import ImportMode, MediaProbe, SourceAsset, SourceFingerprint
from roughcut.domain.time import TICKS_PER_SECOND, RationalRate


def _source(
    source_id: str,
    path: Path,
    *,
    duration_ticks: int = 20 * TICKS_PER_SECOND,
    digest: str = "a" * 64,
) -> SourceAsset:
    return SourceAsset(
        source_id=source_id,
        kind="video",
        display_name=f"{source_id} 片段",
        import_mode=ImportMode.LINKED,
        locator={"absolute_path": str(path)},
        fingerprint=SourceFingerprint(1, 1, digest),
        probe=MediaProbe(
            duration_ticks=duration_ticks,
            container_start_ticks=0,
            first_content_ticks=0,
            video_codec="h264",
            width=1920,
            height=1080,
            nominal_frame_rate={"numerator": 25, "denominator": 1},
            is_vfr=False,
            audio_codec="aac",
            audio_sample_rate=48_000,
            rotation_degrees=0,
        ),
    )


def _decision(project_id: str, *, source_id: str = "src_a") -> tuple[EditDecision, object]:
    del project_id
    brief = EditBrief("brief_1", "主题", 240_000, ("重点",), False)
    clips = (
        EditClip(
            "clip_1",
            source_id,
            "tr_a",
            "seg_1",
            2 * TICKS_PER_SECOND,
            5 * TICKS_PER_SECOND,
            "保留",
            "一",
        ),
        EditClip(
            "clip_2",
            source_id,
            "tr_a",
            "seg_2",
            8 * TICKS_PER_SECOND,
            11 * TICKS_PER_SECOND,
            "保留",
            "二",
        ),
    )
    proposal = EditProposal(
        proposal_id="proposal_1",
        base_project_revision=1,
        base_edit_version_id=None,
        source_id=source_id,
        transcript_version_id="tr_a",
        brief_snapshot=brief,
        context_hash="b" * 64,
        clips=clips,
        total_duration_ticks=6 * TICKS_PER_SECOND,
        created_at="fixture",
    )
    return (
        EditDecision(
            edit_version_id="edit_1",
            proposal_snapshot=proposal,
            project_revision=1,
            created_at="fixture",
        ),
        clips,
    )


def test_single_projection_never_needs_alignment_and_keeps_decision_ranges(tmp_path: Path) -> None:
    media = tmp_path / "单机位 source.mp4"
    source = _source("src_a", media)
    decision, clips = _decision("project_fixture")
    project = replace(
        ProjectStore(_workflow_project(tmp_path)).load(),
        revision=1,
        sources=(source,),
        active_edit_version_id=decision.edit_version_id,
    )

    timeline = project_handoff_timeline(
        project,
        decision,
        {source.source_id: media.absolute()},
        alignment=None,
    )

    assert timeline.duration_ticks == 6 * TICKS_PER_SECOND
    assert len(timeline.tracks) == 1
    assert [item.logical_clip_id for item in timeline.main_track.clips] == [
        clip.clip_id for clip in clips
    ]
    assert [
        (
            item.source_in_ticks,
            item.source_out_ticks,
            item.timeline_in_ticks,
            item.timeline_out_ticks,
        )
        for item in timeline.main_track.clips
    ] == [
        (2 * TICKS_PER_SECOND, 5 * TICKS_PER_SECOND, 0, 3 * TICKS_PER_SECOND),
        (8 * TICKS_PER_SECOND, 11 * TICKS_PER_SECOND, 3 * TICKS_PER_SECOND, 6 * TICKS_PER_SECOND),
    ]
    assert timeline.auxiliary_tracks == ()
    for item in timeline.main_track.clips:
        assert item.source_width == source.probe.width
        assert item.source_height == source.probe.height
        assert item.source_nominal_frame_rate == RationalRate(25, 1)
        assert item.source_is_vfr is source.probe.is_vfr
        assert item.source_audio_sample_rate == source.probe.audio_sample_rate


def test_multicam_projection_uses_exact_alignment_and_emits_gap(tmp_path: Path) -> None:
    root = _workflow_project(tmp_path)
    source_a = _source("src_a", tmp_path / "A.mp4", duration_ticks=14_400_000, digest="a" * 64)
    source_b = _source("src_b", tmp_path / "B.mp4", duration_ticks=14_400_000, digest="b" * 64)
    base = ProjectStore(root).load()
    decision, _ = _decision("project_fixture")
    project = replace(
        base,
        revision=1,
        sources=(source_a, source_b),
        active_edit_version_id=decision.edit_version_id,
    )
    ProjectStore(root).save(project, expected_revision=base.revision)
    alignment = _fixture_alignment_artifact(
        root,
        operation_id="op_alignment",
        alignment_id="alignment_1",
        request_hash="c" * 64,
        input_hash="d" * 64,
        partial=True,
    )
    # The fixture alignment is for src_a/src_b and covers the first half as mapped.
    project = ProjectStore(root).load()
    mapped_decision = replace(
        decision,
        proposal_snapshot=replace(
            decision.proposal_snapshot,
            clips=(
                EditClip("clip_1", "src_a", "tr_a", "seg_1", 0, 7_200_000, "保留", "一"),
                EditClip("clip_2", "src_a", "tr_a", "seg_2", 7_200_000, 14_400_000, "保留", "二"),
            ),
            total_duration_ticks=14_400_000,
        ),
    )
    timeline = project_handoff_timeline(
        project,
        mapped_decision,
        {"src_a": (tmp_path / "A.mp4").absolute(), "src_b": (tmp_path / "B.mp4").absolute()},
        alignment=alignment,
    )

    aux = timeline.auxiliary_tracks[0]
    assert [(item.timeline_in_ticks, item.timeline_out_ticks) for item in aux.clips] == [
        (0, 7_200_000)
    ]
    assert [(gap.timeline_in_ticks, gap.timeline_out_ticks) for gap in aux.gaps] == [
        (7_200_000, 14_400_000)
    ]
    assert aux.clips[0].source_in_ticks == 0
    assert aux.clips[0].source_out_ticks == 7_200_000
    current_sources = {source.source_id: source for source in project.sources}
    for item in (*timeline.main_track.clips, *aux.clips):
        current_source = current_sources[item.source_id]
        assert item.source_width == current_source.probe.width
        assert item.source_height == current_source.probe.height
        assert item.source_nominal_frame_rate == RationalRate(25, 1)
        assert item.source_is_vfr is current_source.probe.is_vfr
        assert item.source_audio_sample_rate == current_source.probe.audio_sample_rate


def test_multicam_projection_treats_unpaired_main_source_as_legal_gap(tmp_path: Path) -> None:
    root = _workflow_project(tmp_path)
    source_a = _source("src_a", tmp_path / "A.mp4", duration_ticks=14_400_000, digest="a" * 64)
    source_n = _source("src_n", tmp_path / "N.mp4", duration_ticks=14_400_000, digest="c" * 64)
    source_b = _source("src_b", tmp_path / "B.mp4", duration_ticks=14_400_000, digest="b" * 64)
    base = ProjectStore(root).load()
    decision, _ = _decision("project_fixture")
    unpaired_decision = replace(
        decision,
        proposal_snapshot=replace(
            decision.proposal_snapshot,
            clips=(
                EditClip("clip_1", "src_a", "tr_a", "seg_1", 0, 7_200_000, "保留", "一"),
                EditClip("clip_2", "src_n", "tr_n", "seg_2", 0, 7_200_000, "保留", "二"),
            ),
            total_duration_ticks=14_400_000,
        ),
    )
    project = replace(
        base,
        revision=1,
        sources=(source_a, source_n, source_b),
        active_edit_version_id=unpaired_decision.edit_version_id,
    )
    ProjectStore(root).save(project, expected_revision=base.revision)
    alignment = _fixture_alignment_artifact(
        root,
        operation_id="op_alignment",
        alignment_id="alignment_1",
        request_hash="c" * 64,
        input_hash="d" * 64,
        partial=True,
    )
    # The exact Alignment only declares src_a as its main camera Source.
    assert alignment.main_camera.ordered_source_ids == ("src_a",)

    timeline = project_handoff_timeline(
        project,
        unpaired_decision,
        {
            "src_a": (tmp_path / "A.mp4").absolute(),
            "src_n": (tmp_path / "N.mp4").absolute(),
            "src_b": (tmp_path / "B.mp4").absolute(),
        },
        alignment=alignment,
    )

    aux = timeline.auxiliary_tracks[0]
    assert [(clip.source_id, clip.timeline_in_ticks, clip.timeline_out_ticks) for clip in aux.clips] == [
        ("src_b", 0, 7_200_000)
    ]
    assert [(gap.timeline_in_ticks, gap.timeline_out_ticks) for gap in aux.gaps] == [
        (7_200_000, 14_400_000)
    ]


def _prepare_single_export(
    tmp_path: Path,
    *,
    is_vfr: bool = False,
    media_payload: bytes = b"source bytes for nle export",
    audio_only: bool = False,
    source_probe: MediaProbe | None = None,
    frame_rate: int = 25,
) -> tuple[Path, str, int]:
    root = _workflow_project(tmp_path)
    media = tmp_path / "export source.mp4"
    media.write_bytes(media_payload)
    project = ProjectStore(root).load()
    source = replace(
        project.sources[0],
        kind="video",
        locator={"absolute_path": str(media)},
        fingerprint=fingerprint_file(media),
        probe=source_probe or MediaProbe(
            duration_ticks=600_000,
            container_start_ticks=0,
            first_content_ticks=0,
            video_codec="h264",
            width=1920,
            height=1080,
            nominal_frame_rate={"numerator": 25, "denominator": 1},
            is_vfr=is_vfr,
            audio_codec="aac",
            audio_sample_rate=48_000,
            rotation_degrees=0,
            video_duration_ticks=600_000,
            audio_channels=2,
        ),
    )
    if audio_only:
        source = replace(
            source, kind="audio",
            probe=replace(
                source.probe, video_codec=None, width=None, height=None,
                nominal_frame_rate=None, audio_codec="pcm_s16le",
                video_duration_ticks=None, audio_channels=2,
            ),
        )
    ProjectStore(root).save(
        replace(
            project, revision=project.revision + 1, sources=(source,),
            settings={**project.settings, "frame_rate": {"numerator": frame_rate, "denominator": 1}},
        ),
        expected_revision=project.revision,
    )
    adopted = _advance_to_export_review(root)
    ref = adopted.workflow_run.artifact_refs["decision"]
    assert ref is not None
    revision = ProjectStore(root).load().revision
    return root, ref.artifact_id, revision


def test_approved_nle_export_rejects_vfr_source_at_application_boundary(
    tmp_path: Path,
) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path, is_vfr=True)
    destination = tmp_path / "vfr.fcpxml"
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_vfr",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert error.value.code == "nle_export_rate_unsupported"
    assert not destination.exists()


def test_multicam_alignment_loader_requires_exact_project_and_result_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _workflow_project(tmp_path)
    run = _adopt_without_alignment_runner(root, monkeypatch)
    artifact = _fixture_alignment_artifact(
        root,
        operation_id="op_alignment",
        alignment_id="alignment_exact",
        request_hash="c" * 64,
        input_hash="d" * 64,
        partial=True,
    )
    from roughcut.adapters.alignment_store import AlignmentStore

    AlignmentStore(root).publish(artifact.alignment_id, artifact)
    project = ProjectStore(root).load()
    status = {
        "status": "partial",
        "alignment_ref": {
            "kind": "multicam_alignment",
            "alignment_id": artifact.alignment_id,
            "schema_version": 1,
            "content_hash": artifact.content_hash,
        },
    }
    loaded = nle_handoff._load_alignment(
        root,
        project,
        run,
        status,
        artifact.alignment_id,
    )
    assert loaded == artifact
    with pytest.raises(NleHandoffError) as mismatch:
        nle_handoff._load_alignment(
            root,
            project,
            run,
            status,
            "alignment_other",
        )
    assert mismatch.value.code == "nle_export_alignment_not_deliverable"


def _prepare_multicam_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    producer_succeeds: bool = True,
) -> tuple[Path, str, int, str, str]:
    monkeypatch.setattr(
        m2_7_public_capability.platform,
        "system",
        lambda: "Darwin",
    )
    root = _workflow_project(tmp_path)
    source_a_path = tmp_path / "A 主机位.mp4"
    source_b_path = tmp_path / "B 副机位.mp4"
    source_a_path.write_bytes(b"source A")
    source_b_path.write_bytes(b"source B")
    project = ProjectStore(root).load()
    video_probe = MediaProbe(
        duration_ticks=14_400_000,
        container_start_ticks=0,
        first_content_ticks=0,
        video_codec="h264",
        width=1920,
        height=1080,
        nominal_frame_rate={"numerator": 25, "denominator": 1},
        is_vfr=False,
        audio_codec="aac",
        audio_sample_rate=48_000,
        rotation_degrees=0,
    )
    source_a = replace(
        project.sources[0],
        kind="video",
        display_name="A 主机位",
        locator={"absolute_path": str(source_a_path)},
        fingerprint=fingerprint_file(source_a_path),
        probe=video_probe,
    )
    ProjectStore(root).save(
        replace(project, revision=project.revision + 1, sources=(source_a,)),
        expected_revision=project.revision,
    )

    def add_auxiliary_source(project_root: Path, source_id: str) -> None:
        current = ProjectStore(project_root).load()
        auxiliary = SourceAsset(
            source_id=source_id,
            kind="video",
            display_name="B 副机位",
            import_mode=ImportMode.LINKED,
            locator={"absolute_path": str(source_b_path)},
            fingerprint=fingerprint_file(source_b_path),
            probe=video_probe,
        )
        ProjectStore(project_root).save(
            replace(
                current,
                revision=current.revision + 1,
                sources=(*current.sources, auxiliary),
            ),
            expected_revision=current.revision,
        )

    monkeypatch.setattr(workflow_fixtures, "_add_fixture_source", add_auxiliary_source)
    setup = {
        "schema_version": 1,
        "main_camera": {"camera_id": "main", "ordered_source_ids": ["src_a"]},
        "auxiliary_cameras": [{"camera_id": "aux", "ordered_source_ids": ["src_b"]}],
        "source_pairs": [{"main_source_id": "src_a", "auxiliary_source_id": "src_b"}],
    }

    def succeed(*_args: object, **kwargs: object) -> AlignmentOutcome:
        operation_id = str(kwargs["operation_id"])
        alignment_id = str(kwargs["alignment_id"])
        current_project = ProjectStore(root).load()
        current_run = WorkflowStore(root).read_run("wfr_test")
        continuation = current_run.multicam_alignment_continuation
        assert continuation is not None and continuation.request_hash is not None
        artifact = _fixture_alignment_artifact(
            root,
            operation_id=operation_id,
            alignment_id=alignment_id,
            request_hash=continuation.request_hash,
            input_hash="e" * 64,
            partial=False,
            profile_version=AUDALIGN_TWO_STAGE_PROFILE_VERSION,
        )
        sources = {source.source_id: source for source in current_project.sources}
        basis = tuple(
            replace(
                item,
                fingerprint=replace(
                    item.fingerprint,
                    size=sources[item.source_id].fingerprint.size,
                    mtime_ns=sources[item.source_id].fingerprint.mtime_ns,
                    sha256_head_tail=sources[item.source_id].fingerprint.sha256_head_tail,
                ),
                duration_ticks=sources[item.source_id].probe.duration_ticks,
            )
            for item in artifact.source_basis
        )
        artifact = replace(artifact, source_basis=basis)
        AlignmentStore(root).publish(alignment_id, artifact)
        store = MediaOperationStore(root, current_project.project_id)
        result = AlignmentOperationResult(
            alignment_id=alignment_id,
            schema_version=1,
            content_hash=artifact.content_hash,
        )
        record = MediaOperationRecord(
            operation_id=operation_id,
            scope=store.scope,
            operation_type="align_multicam",
            request_hash=continuation.request_hash,
            input_hash="e" * 64,
            status="succeeded" if producer_succeeds else "failed",
            phase_message_code=("alignment_succeeded" if producer_succeeds else "alignment_failed"),
            created_at="2026-09-02T00:00:00.000000Z",
            started_at="2026-09-02T00:00:01.000000Z",
            updated_at="2026-09-02T00:00:02.000000Z",
            finished_at="2026-09-02T00:00:02.000000Z",
            result_ref=result if producer_succeeds else None,
            error=(
                None
                if producer_succeeds
                else MediaOperationFailure(
                    code="alignment_input_stale",
                    responsibility="roughcut_core",
                    action="validate_alignment_basis",
                    message_code="alignment_failed",
                )
            ),
            schema_version=2,
        )
        with store.writer(operation_id, create=True) as acquired:
            assert acquired
            store.write_locked(record)
        return AlignmentOutcome(record, artifact, False)

    monkeypatch.setattr(continuation_module, "run_align_multicam", succeed)
    submitted = workflow_fixtures._submit_two_binding_draft(root, multicam_setup=setup)
    mutation = submitted.receipt.mutation
    assert mutation is not None
    approved = workflow_action(
        root,
        "wfr_test",
        "nle_multicam_approve_draft",
        "approve_draft",
        {
            "schema_version": 1,
            "content_draft_ref": {
                "artifact_id": mutation.artifact_id,
                "schema_version": mutation.schema_version,
                "content_hash": mutation.content_hash,
            },
        },
    )
    proposal_ref = approved.workflow_run.artifact_refs["proposal"]
    assert proposal_ref is not None
    adopted = workflow_action(
        root,
        "wfr_test",
        "nle_multicam_adopt",
        "adopt_roughcut",
        {"schema_version": 1, "proposal_ref": proposal_ref.to_dict()},
    )
    decision_ref = adopted.workflow_run.artifact_refs["decision"]
    continuation = adopted.workflow_run.multicam_alignment_continuation
    assert decision_ref is not None and continuation is not None
    assert continuation.operation_id is not None and continuation.alignment_id is not None
    return (
        root,
        decision_ref.artifact_id,
        ProjectStore(root).load().revision,
        continuation.operation_id,
        continuation.alignment_id,
    )


def test_multicam_approved_nle_export_uses_exact_succeeded_alignment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, _operation_id, alignment_id = _prepare_multicam_export(
        tmp_path, monkeypatch
    )
    alignment_before = AlignmentStore(root).read(alignment_id)
    assert alignment_before is not None
    outcome = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_multicam",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=tmp_path / "multicam.fcpxml",
        alignment_artifact_id=alignment_id,
    )
    alignment_after = AlignmentStore(root).read(alignment_id)
    assert alignment_after is not None
    assert alignment_after.to_dict() == alignment_before.to_dict()
    assert outcome.receipt.alignment_artifact_id == alignment_id
    assert outcome.receipt.output_bytes > 0
    assert outcome.timeline_summary is not None
    assert outcome.timeline_summary["track_count"] == 2
    assert outcome.timeline_summary["tracks"][1]["gap_count"] == 0


def _build_multicam_alignment_artifact(
    root: Path,
    *,
    main_source_ids: tuple[str, ...],
    mapped_source_ids: tuple[str, ...],
    operation_id: str,
    alignment_id: str,
    request_hash: str,
    input_hash: str,
) -> MulticamAlignmentArtifact:
    """Build one internally valid artifact whose main camera group is exact."""

    duration = 14_400_000
    profile = AlignmentVerificationProfile(
        AUDALIGN_CORRELATION_PROFILE_NAME,
        AUDALIGN_TWO_STAGE_PROFILE_VERSION,
    )
    algorithm = AlignmentAlgorithm(
        name=AUDALIGN_CORRELATION_ALGORITHM_NAME,
        version=AUDALIGN_TWO_STAGE_ALGORITHM_VERSION,
        upstream_commit=AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
        accuracy=None,
        num_processors=None,
        mapping_model="fixed_offset_equal_speed",
        ticks_per_second=120_000,
        verification_profile=profile,
    )
    from roughcut.application.alignments import _overlap_evidence_v6

    mapped_evidence = _overlap_evidence_v6(
        "fixed_offset_verified",
        records=[
            {
                "percentage": percentage,
                "main_start_ticks": start - 60_000,
                "auxiliary_start_ticks": start,
                "auxiliary_end_ticks": start + AUDALIGN_OVERLAP_PROBE_TICKS,
                "native_offset_seconds": "0.5",
                "derived_b_ticks": 0,
                "status": "verified",
                "peak_score": "0.650000",
                "peak_z": "30.0000",
                "peak_ratio": "8.0000",
            }
            for percentage, start in ((20, 2_880_000), (50, 7_200_000), (80, 11_520_000))
        ],
    )
    empty_evidence = _overlap_evidence_v6("no_candidate")
    intervals: list[AlignmentInterval] = []
    mapped_ticks = 0
    uncertain_ticks = 0
    for index, source_id in enumerate(main_source_ids):
        if source_id in mapped_source_ids:
            intervals.append(
                AlignmentInterval(
                    interval_id=f"aln_main_{index}",
                    auxiliary_camera_id="aux",
                    classification="mapped",
                    main={"source_id": source_id, "start_ticks": 0, "end_ticks": duration},
                    auxiliary={"source_id": "src_b", "start_ticks": 0, "end_ticks": duration},
                    evidence=dict(mapped_evidence),
                )
            )
            mapped_ticks += duration
        else:
            intervals.append(
                AlignmentInterval(
                    interval_id=f"aln_main_{index}",
                    auxiliary_camera_id="aux",
                    classification="uncertain",
                    main={"source_id": source_id, "start_ticks": 0, "end_ticks": duration},
                    auxiliary=None,
                    evidence=dict(empty_evidence),
                )
            )
            uncertain_ticks += duration
    basis = sorted(
        [
            AlignmentSourceBasis(
                camera_id="main",
                source_id=source_id,
                fingerprint=AlignmentSourceFingerprint(1, 1, "a" * 64),
                duration_ticks=duration,
            )
            for source_id in main_source_ids
        ]
        + [
            AlignmentSourceBasis(
                camera_id="aux",
                source_id="src_b",
                fingerprint=AlignmentSourceFingerprint(1, 1, "b" * 64),
                duration_ticks=duration,
            )
        ],
        key=lambda item: (item.camera_id, item.source_id),
    )
    if uncertain_ticks == 0:
        status = "complete"
    elif mapped_ticks > 0:
        status = "partial"
    else:
        status = "omitted"
    camera = AlignmentCamera(
        camera_id="aux",
        ordered_source_ids=("src_b",),
        status=status,  # type: ignore[arg-type]
        mapped_ticks=mapped_ticks,
        missing_ticks=0,
        uncertain_ticks=uncertain_ticks,
        conflict_ticks=0,
        errors=(),
    )
    return MulticamAlignmentArtifact(
        alignment_id=alignment_id,
        project_id=ProjectStore(root).load().project_id,
        producer_operation_id=operation_id,
        created_at="2026-09-02T00:00:00.000000Z",
        request_hash=request_hash,
        input_hash=input_hash,
        algorithm=algorithm,
        main_camera=AlignmentCameraGroup(
            camera_id="main",
            ordered_source_ids=main_source_ids,
        ),
        auxiliary_cameras=(camera,),
        source_basis=tuple(basis),
        intervals=tuple(intervals),
        summary=AlignmentSummary(
            total_main_ticks=duration * len(main_source_ids),
            camera_count=1,
            mapped_ticks=mapped_ticks,
            missing_ticks=0,
            uncertain_ticks=uncertain_ticks,
            conflict_ticks=0,
        ),
    )


def _prepare_unpaired_main_multicam_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    setup_includes_unpaired_main: bool,
    pairs_include_unpaired_main: bool = False,
    artifact_main_sources: tuple[str, ...] = ("src_a",),
) -> tuple[Path, str, int, str]:
    monkeypatch.setattr(
        m2_7_public_capability.platform,
        "system",
        lambda: "Darwin",
    )
    root = _workflow_project(tmp_path)
    video_path = tmp_path / "A 主机位.mp4"
    narration_path = tmp_path / "N 解说.wav"
    auxiliary_path = tmp_path / "B 副机位.mp4"
    foreign_path = tmp_path / "X 其它素材.mp4"
    video_path.write_bytes(b"source A")
    narration_path.write_bytes(b"source N")
    auxiliary_path.write_bytes(b"source B")
    foreign_path.write_bytes(b"source X")
    project = ProjectStore(root).load()
    video_probe = MediaProbe(
        duration_ticks=14_400_000,
        container_start_ticks=0,
        first_content_ticks=0,
        video_codec="h264",
        width=1920,
        height=1080,
        nominal_frame_rate={"numerator": 25, "denominator": 1},
        is_vfr=False,
        audio_codec="aac",
        audio_sample_rate=48_000,
        rotation_degrees=0,
    )
    source_a = replace(
        project.sources[0],
        kind="video",
        display_name="A 主机位",
        locator={"absolute_path": str(video_path)},
        fingerprint=fingerprint_file(video_path),
        probe=video_probe,
    )
    ProjectStore(root).save(
        replace(project, revision=project.revision + 1, sources=(source_a,)),
        expected_revision=project.revision,
    )

    workflow_fixtures._add_fixture_source(root, "src_n")
    current = ProjectStore(root).load()
    narration_source = replace(
        current.sources[-1],
        kind="audio",
        display_name="N 解说",
        locator={"absolute_path": str(narration_path)},
        fingerprint=fingerprint_file(narration_path),
        probe=MediaProbe(
            duration_ticks=14_400_000,
            container_start_ticks=0,
            first_content_ticks=0,
            video_codec=None,
            width=None,
            height=None,
            nominal_frame_rate=None,
            is_vfr=False,
            audio_codec="pcm_s16le",
            audio_sample_rate=48_000,
            rotation_degrees=0,
        ),
    )
    ProjectStore(root).save(
        replace(
            current,
            revision=current.revision + 1,
            sources=(*current.sources[:-1], narration_source),
        ),
        expected_revision=current.revision,
    )

    def add_project_video_source(project_root: Path, source_id: str) -> None:
        media_path = auxiliary_path if source_id == "src_b" else foreign_path
        display_name = "B 副机位" if source_id == "src_b" else "X 其它素材"
        latest = ProjectStore(project_root).load()
        auxiliary = SourceAsset(
            source_id=source_id,
            kind="video",
            display_name=display_name,
            import_mode=ImportMode.LINKED,
            locator={"absolute_path": str(media_path)},
            fingerprint=fingerprint_file(media_path),
            probe=video_probe,
        )
        ProjectStore(project_root).save(
            replace(
                latest,
                revision=latest.revision + 1,
                sources=(*latest.sources, auxiliary),
            ),
            expected_revision=latest.revision,
        )

    add_project_video_source(root, "src_x")
    monkeypatch.setattr(workflow_fixtures, "_add_fixture_source", add_project_video_source)
    source_pairs = [{"main_source_id": "src_a", "auxiliary_source_id": "src_b"}]
    if pairs_include_unpaired_main:
        source_pairs.append(
            {"main_source_id": "src_n", "auxiliary_source_id": "src_b"}
        )
    setup = {
        "schema_version": 1,
        "main_camera": {
            "camera_id": "main",
            "ordered_source_ids": (
                ["src_a", "src_n"] if setup_includes_unpaired_main else ["src_a"]
            ),
        },
        "auxiliary_cameras": [{"camera_id": "aux", "ordered_source_ids": ["src_b"]}],
        "source_pairs": source_pairs,
    }

    def succeed(*_args: object, **kwargs: object) -> AlignmentOutcome:
        operation_id = str(kwargs["operation_id"])
        alignment_id = str(kwargs["alignment_id"])
        current_project = ProjectStore(root).load()
        current_run = WorkflowStore(root).read_run("wfr_test")
        continuation = current_run.multicam_alignment_continuation
        assert continuation is not None and continuation.request_hash is not None
        artifact = _build_multicam_alignment_artifact(
            root,
            main_source_ids=artifact_main_sources,
            mapped_source_ids=artifact_main_sources,
            operation_id=operation_id,
            alignment_id=alignment_id,
            request_hash=continuation.request_hash,
            input_hash="e" * 64,
        )
        sources = {source.source_id: source for source in current_project.sources}
        basis = tuple(
            replace(
                item,
                fingerprint=replace(
                    item.fingerprint,
                    size=sources[item.source_id].fingerprint.size,
                    mtime_ns=sources[item.source_id].fingerprint.mtime_ns,
                    sha256_head_tail=sources[item.source_id].fingerprint.sha256_head_tail,
                ),
                duration_ticks=sources[item.source_id].probe.duration_ticks,
            )
            for item in artifact.source_basis
        )
        artifact = replace(artifact, source_basis=basis)
        AlignmentStore(root).publish(alignment_id, artifact)
        store = MediaOperationStore(root, current_project.project_id)
        result = AlignmentOperationResult(
            alignment_id=alignment_id,
            schema_version=1,
            content_hash=artifact.content_hash,
        )
        record = MediaOperationRecord(
            operation_id=operation_id,
            scope=store.scope,
            operation_type="align_multicam",
            request_hash=continuation.request_hash,
            input_hash="e" * 64,
            status="succeeded",
            phase_message_code="alignment_succeeded",
            created_at="2026-09-02T00:00:00.000000Z",
            started_at="2026-09-02T00:00:01.000000Z",
            updated_at="2026-09-02T00:00:02.000000Z",
            finished_at="2026-09-02T00:00:02.000000Z",
            result_ref=result,
            error=None,
            schema_version=2,
        )
        with store.writer(operation_id, create=True) as acquired:
            assert acquired
            store.write_locked(record)
        return AlignmentOutcome(record, artifact, False)

    monkeypatch.setattr(continuation_module, "run_align_multicam", succeed)
    submitted = workflow_fixtures._submit_two_binding_draft(
        root,
        multicam_setup=setup,
        content_source_ids=("src_a", "src_n"),
    )
    mutation = submitted.receipt.mutation
    assert mutation is not None
    approved = workflow_action(
        root,
        "wfr_test",
        "nle_unpaired_approve_draft",
        "approve_draft",
        {
            "schema_version": 1,
            "content_draft_ref": {
                "artifact_id": mutation.artifact_id,
                "schema_version": mutation.schema_version,
                "content_hash": mutation.content_hash,
            },
        },
    )
    proposal_ref = approved.workflow_run.artifact_refs["proposal"]
    assert proposal_ref is not None
    adopted = workflow_action(
        root,
        "wfr_test",
        "nle_unpaired_adopt",
        "adopt_roughcut",
        {"schema_version": 1, "proposal_ref": proposal_ref.to_dict()},
    )
    decision_ref = adopted.workflow_run.artifact_refs["decision"]
    continuation = adopted.workflow_run.multicam_alignment_continuation
    assert decision_ref is not None and continuation is not None
    assert continuation.alignment_id is not None
    return (
        root,
        decision_ref.artifact_id,
        ProjectStore(root).load().revision,
        continuation.alignment_id,
    )


def _assert_unpaired_main_gap_export(
    root: Path,
    edit_version_id: str,
    revision: int,
    alignment_id: str,
    destination: Path,
) -> None:
    alignment_before = AlignmentStore(root).read(alignment_id)
    assert alignment_before is not None
    prepared = nle_handoff.prepare_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_unpaired_main",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=destination,
        alignment_artifact_id=alignment_id,
    )
    assert [clip.source_id for clip in prepared.timeline.main_track.clips] == [
        "src_a",
        "src_n",
    ]
    # Projects without unrecorded narration keep the pre-feature request
    # projection (and therefore request hash) byte-identical.
    assert "placeholder_media" not in prepared.request
    from roughcut.domain.nle_handoff import nle_export_request_hash

    assert nle_export_request_hash(dict(prepared.request)) == prepared.request_hash
    aux = prepared.timeline.auxiliary_tracks[0]
    assert [
        (clip.source_id, clip.timeline_in_ticks, clip.timeline_out_ticks)
        for clip in aux.clips
    ] == [("src_b", 0, 120_000)]
    assert [(gap.timeline_in_ticks, gap.timeline_out_ticks) for gap in aux.gaps] == [
        (120_000, 240_000)
    ]

    outcome = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_unpaired_main",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=destination,
        alignment_artifact_id=alignment_id,
    )
    assert outcome.receipt.alignment_artifact_id == alignment_id
    assert outcome.receipt.placeholder_media == ()
    assert outcome.timeline_summary is not None
    assert outcome.timeline_summary["tracks"][1]["gap_count"] == 1

    alignment_after = AlignmentStore(root).read(alignment_id)
    assert alignment_after is not None
    assert alignment_after.to_dict() == alignment_before.to_dict()

    root_element = ET.fromstring(destination.read_bytes())
    spine = root_element.find("./library/event/project/sequence/spine")
    assert spine is not None
    main_clips = spine.findall("asset-clip")
    assert [item.attrib["ref"] for item in main_clips] == ["asset-src_a", "asset-src_n"]
    connected = [child for item in main_clips for child in item.findall("asset-clip")]
    assert len(connected) == 1
    assert connected[0].attrib["lane"] == "1"
    assert connected[0].attrib["ref"] == "asset-src_b"
    assert root_element.findall(".//gap") == []


def test_multicam_nle_export_accepts_unpaired_main_declared_in_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, alignment_id = _prepare_unpaired_main_multicam_export(
        tmp_path,
        monkeypatch,
        setup_includes_unpaired_main=True,
    )
    _assert_unpaired_main_gap_export(
        root,
        edit_version_id,
        revision,
        alignment_id,
        tmp_path / "unpaired-main-setup.fcpxml",
    )


def test_multicam_nle_export_rejects_alignment_missing_paired_main_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, alignment_id = _prepare_unpaired_main_multicam_export(
        tmp_path,
        monkeypatch,
        setup_includes_unpaired_main=True,
        pairs_include_unpaired_main=True,
    )
    destination = tmp_path / "dropped-paired-main.fcpxml"
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_dropped_paired_main",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_alignment_not_deliverable"
    assert not destination.exists()


def test_multicam_nle_export_rejects_reordered_alignment_main_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, alignment_id = _prepare_unpaired_main_multicam_export(
        tmp_path,
        monkeypatch,
        setup_includes_unpaired_main=True,
        pairs_include_unpaired_main=True,
        artifact_main_sources=("src_n", "src_a"),
    )
    destination = tmp_path / "reordered-main.fcpxml"
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_reordered_main",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_alignment_not_deliverable"
    assert not destination.exists()


def test_multicam_nle_export_rejects_foreign_alignment_main_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, alignment_id = _prepare_unpaired_main_multicam_export(
        tmp_path,
        monkeypatch,
        setup_includes_unpaired_main=True,
        pairs_include_unpaired_main=True,
        artifact_main_sources=("src_a", "src_x"),
    )
    destination = tmp_path / "foreign-main.fcpxml"
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_foreign_main",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_alignment_not_deliverable"
    assert not destination.exists()


def test_multicam_nle_export_rejects_decision_source_outside_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, alignment_id = _prepare_unpaired_main_multicam_export(
        tmp_path,
        monkeypatch,
        setup_includes_unpaired_main=False,
    )
    destination = tmp_path / "outside-setup.fcpxml"
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_outside_setup",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_alignment_not_deliverable"
    assert "outside the Alignment main camera" in str(error.value)
    assert not destination.exists()


def test_multicam_nle_export_rejects_wrong_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _root, edit_version_id, _revision, _operation_id, alignment_id = _prepare_multicam_export(
        tmp_path, monkeypatch
    )
    other_root = _workflow_project(tmp_path / "other")
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            other_root,
            run_id="wfr_test",
            action_id="nle_wrong_project",
            edit_version_id=edit_version_id,
            expected_revision=1,
            route="fcpxml",
            destination=tmp_path / "wrong-project.fcpxml",
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_decision_not_adopted"


def test_multicam_nle_export_rejects_wrong_alignment_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, _operation_id, _alignment_id = _prepare_multicam_export(
        tmp_path, monkeypatch
    )
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_wrong_alignment",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "wrong-alignment.fcpxml",
            alignment_artifact_id="alignment_other",
        )
    assert error.value.code == "nle_export_alignment_not_deliverable"


def test_multicam_nle_export_rejects_non_succeeded_alignment_producer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, _operation_id, alignment_id = _prepare_multicam_export(
        tmp_path, monkeypatch, producer_succeeds=False
    )
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_producer_failed",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "producer-failed.fcpxml",
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_alignment_not_deliverable"


def test_multicam_nle_export_rejects_wrong_alignment_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, _operation_id, alignment_id = _prepare_multicam_export(
        tmp_path, monkeypatch
    )
    original_status = nle_handoff.multicam_alignment_status

    def wrong_hash(project_path: Path, run: object) -> dict[str, object]:
        status = original_status(project_path, run)  # type: ignore[arg-type]
        assert status is not None
        ref = dict(status["alignment_ref"])  # type: ignore[arg-type]
        ref["content_hash"] = "f" * 64
        return {**status, "alignment_ref": ref}

    monkeypatch.setattr(nle_handoff, "multicam_alignment_status", wrong_hash)
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_wrong_alignment_hash",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "wrong-hash.fcpxml",
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_alignment_not_deliverable"


def test_multicam_nle_export_rejects_source_basis_duration_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, _operation_id, alignment_id = _prepare_multicam_export(
        tmp_path, monkeypatch
    )
    project = ProjectStore(root).load()
    source = project.sources[0]
    ProjectStore(root).save(
        replace(
            project,
            revision=project.revision,
            sources=(
                replace(source, probe=replace(source.probe, duration_ticks=14_300_000)),
                *project.sources[1:],
            ),
        ),
        expected_revision=project.revision,
    )
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_basis_stale",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "basis-stale.fcpxml",
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_alignment_not_deliverable"


def test_multicam_nle_export_rejects_setup_snapshot_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision, _operation_id, alignment_id = _prepare_multicam_export(
        tmp_path, monkeypatch
    )
    project = ProjectStore(root).load()
    source = project.sources[0]
    ProjectStore(root).save(
        replace(
            project,
            revision=project.revision,
            sources=(replace(source, display_name="A 改名"), *project.sources[1:]),
        ),
        expected_revision=project.revision,
    )
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_setup_stale",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "setup-stale.fcpxml",
            alignment_artifact_id=alignment_id,
        )
    assert error.value.code == "nle_export_source_stale"


def test_single_camera_approval_never_reads_alignment_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("single-camera handoff must not read AlignmentStore")

    monkeypatch.setattr(AlignmentStore, "read", forbidden)
    outcome = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_no_alignment",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=tmp_path / "single.fcpxml",
        alignment_artifact_id=None,
    )
    assert outcome.receipt.alignment_artifact_id is None


def test_approved_nle_export_is_atomic_and_idempotent(tmp_path: Path) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "handoff output.fcpxml"

    first = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_action_1",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=destination,
        alignment_artifact_id=None,
    )
    second = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_action_1",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=destination,
        alignment_artifact_id=None,
    )

    assert first.readback is False
    assert second.readback is True
    assert destination.is_file()
    assert first.receipt.output_sha256 == second.receipt.output_sha256
    assert first.receipt.alignment_artifact_id is None
    assert (root / "exports/handoffs/receipts/nle_action_1.json").is_file()


@pytest.mark.parametrize("route", ["fcpxml", "fcp7_xml"])
@pytest.mark.parametrize(
    "historical_policy", ["pre_organization", "organization_v1", "timing_v2", "timing_v3"],
)
def test_new_policy_validates_legacy_receipt_without_rewriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, historical_policy: str,
) -> None:
    from roughcut.adapters.nle_clip_organization import NLE_CLIP_ORGANIZATION_POLICY
    from roughcut.adapters.nle_export_store import NleExportStore
    from roughcut.domain.nle_handoff import nle_export_request_hash

    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / ("legacy.fcpxml" if route == "fcpxml" else "legacy.xml")
    kwargs = {
        "run_id": "wfr_test", "action_id": "legacy_policy", "edit_version_id": edit_version_id,
        "expected_revision": revision, "route": route, "destination": destination,
        "alignment_artifact_id": None,
    }
    prepared = nle_handoff.prepare_nle_export(root, **kwargs)
    assert prepared.request["clip_organization_policy"] == NLE_CLIP_ORGANIZATION_POLICY
    assert prepared.request["export_timing_policy"] == "frame_projection_and_audio_v4"
    legacy_request = dict(prepared.request)
    if historical_policy == "timing_v3":
        legacy_request["export_timing_policy"] = "frame_projection_and_audio_v3"
    elif historical_policy == "timing_v2":
        legacy_request["export_timing_policy"] = "frame_projection_and_audio_v2"
    else:
        legacy_request.pop("export_timing_policy")
        legacy_request.pop("project_frame_rate")
        if historical_policy == "pre_organization":
            legacy_request.pop("clip_organization_policy")
        else:
            legacy_request["clip_organization_policy"] = "contiguous_source_mapping_v1"
    assert nle_export_request_hash(legacy_request) != prepared.request_hash
    with monkeypatch.context() as patch:
        patch.setattr(nle_handoff, "_request_projection", lambda **_kwargs: legacy_request)
        legacy = approve_nle_export(root, **kwargs).receipt
    output_before = destination.read_bytes()
    receipt_path = root / "exports/handoffs/receipts/legacy_policy.json"
    receipt_before = receipt_path.read_bytes()
    assert NleExportStore(root).read("legacy_policy") == legacy
    def no_rewrite(*args, **kwargs):
        pytest.fail("receipt verification must not call a new writer")

    with monkeypatch.context() as patch:
        patch.setattr(nle_handoff, "write_nle_export", no_rewrite)
        readback = approve_nle_export(root, **kwargs)
    assert readback.readback and readback.receipt == legacy
    with pytest.raises(NleHandoffError) as caught:
        approve_nle_export(root, **{**kwargs, "destination": tmp_path / destination.with_stem("other").name})
    assert caught.value.code == "nle_export_action_conflict"
    assert destination.read_bytes() == output_before
    assert receipt_path.read_bytes() == receipt_before


def test_nle_action_id_cannot_change_route_or_destination(tmp_path: Path) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "handoff.fcpxml"
    approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_action_1",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=destination,
        alignment_artifact_id=None,
    )
    with pytest.raises(NleHandoffError) as route_error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_action_1",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcp7_xml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert route_error.value.code == "nle_export_action_conflict"
    with pytest.raises(NleHandoffError) as alignment_error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_action_1",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id="alignment_changed",
        )
    assert alignment_error.value.code == "nle_export_action_conflict"
    with pytest.raises(NleHandoffError) as destination_error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_action_1",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "other.fcpxml",
            alignment_artifact_id=None,
        )
    assert destination_error.value.code == "nle_export_action_conflict"


def test_stale_source_and_existing_destination_fail_closed(tmp_path: Path) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "handoff.fcpxml"
    destination.write_bytes(b"pre-existing")
    with pytest.raises(NleHandoffError) as conflict:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_action_2",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert conflict.value.code == "nle_export_destination_conflict"

    destination.unlink()
    source = next(path for path in tmp_path.iterdir() if path.name == "export source.mp4")
    source.write_bytes(b"changed source bytes")
    with pytest.raises(NleHandoffError) as stale:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_action_3",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert stale.value.code == "nle_export_source_stale"
    assert not (root / "exports/handoffs/receipts/nle_action_3.json").exists()


def test_nle_export_rejects_stale_revision_and_active_decision(tmp_path: Path) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    with pytest.raises(NleHandoffError) as revision_error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_old_revision",
            edit_version_id=edit_version_id,
            expected_revision=revision - 1,
            route="fcpxml",
            destination=tmp_path / "old-revision.fcpxml",
            alignment_artifact_id=None,
        )
    assert revision_error.value.code == "nle_export_decision_stale"
    with pytest.raises(NleHandoffError) as decision_error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_old_decision",
            edit_version_id="edit_not_current",
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "old-decision.fcpxml",
            alignment_artifact_id=None,
        )
    assert decision_error.value.code == "nle_export_decision_not_adopted"


def test_nle_export_rejects_missing_source(tmp_path: Path) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    project = ProjectStore(root).load()
    ProjectStore(root).save(
        replace(project, sources=(), revision=project.revision),
        expected_revision=project.revision,
    )
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_missing_source",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "missing-source.fcpxml",
            alignment_artifact_id=None,
        )
    assert error.value.code == "nle_export_source_stale"


def test_nle_route_requires_matching_destination_suffix(tmp_path: Path) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_bad_suffix",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "handoff.xml",
            alignment_artifact_id=None,
        )
    assert error.value.code == "nle_export_invalid_destination"
    assert not (root / "exports/handoffs/receipts/nle_bad_suffix.json").exists()


def test_nle_export_rejects_wrong_adoption_run(tmp_path: Path) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="another_run",
            action_id="nle_wrong_run",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "wrong-run.fcpxml",
            alignment_artifact_id=None,
        )
    assert error.value.code == "nle_export_decision_not_adopted"


def test_output_move_then_validation_failure_rolls_back_owned_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "post-move-validation.fcpxml"
    original_validate = nle_handoff._validate_published_file
    calls = 0

    def fail_after_publish(path: Path):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise NleHandoffError(
                "nle_export_integrity_error", "fixture post-publish validation failure"
            )
        return original_validate(path)

    monkeypatch.setattr(nle_handoff, "_validate_published_file", fail_after_publish)
    with pytest.raises(NleHandoffError, match="fixture post-publish validation failure"):
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_post_move_failed",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert not destination.exists()
    assert not (root / "exports/handoffs/receipts/nle_post_move_failed.json").exists()


def test_output_publish_failure_cleans_staged_temp_without_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "publish-failed.fcpxml"

    def fail_publish(*_args: object, **_kwargs: object) -> None:
        raise NleHandoffError("nle_export_write_failed", "fixture output publish failure")

    monkeypatch.setattr(nle_handoff, "publish_workflow_candidate", fail_publish)
    with pytest.raises(NleHandoffError, match="fixture output publish failure"):
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_publish_failed",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert not destination.exists()
    assert not list(tmp_path.glob(".*publish-failed.fcpxml.*.tmp"))
    assert not (root / "exports/handoffs/receipts/nle_publish_failed.json").exists()


def test_changed_destination_is_preserved_as_recovery_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from roughcut.adapters.nle_export_store import NleExportStore

    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "changed-during-cleanup.fcpxml"

    def replace_then_fail(self: NleExportStore, receipt: NleExportReceipt) -> NleExportReceipt:
        del self
        Path(receipt.destination).write_bytes(b"concurrent replacement")
        raise NleHandoffError(
            "nle_export_write_failed", "fixture receipt failure after replacement"
        )

    monkeypatch.setattr(NleExportStore, "write", replace_then_fail)
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_replaced",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert error.value.code == "nle_export_recovery_conflict"
    assert destination.read_bytes() == b"concurrent replacement"
    assert not (root / "exports/handoffs/receipts/nle_replaced.json").exists()


def test_output_cleanup_failure_is_visible_without_success_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from roughcut.adapters.nle_export_store import NleExportStore

    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "cleanup-failed.fcpxml"
    original_write = NleExportStore.write

    def write_then_fail(self: NleExportStore, receipt: NleExportReceipt) -> NleExportReceipt:
        original_write(self, receipt)
        raise NleHandoffError("nle_export_write_failed", "fixture receipt failure")

    monkeypatch.setattr(NleExportStore, "write", write_then_fail)
    monkeypatch.setattr(
        nle_handoff,
        "_sync_directory",
        lambda _path: (_ for _ in ()).throw(OSError("fixture cleanup sync failure")),
    )
    with pytest.raises(NleHandoffError) as error:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_cleanup_failed",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert error.value.code == "nle_export_recovery_conflict"
    assert not (root / "exports/handoffs/receipts/nle_cleanup_failed.json").exists()


def test_receipt_failure_after_publish_rolls_back_exact_receipt_and_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from roughcut.adapters.nle_export_store import NleExportStore

    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "receipt-failed.fcpxml"
    original_write = NleExportStore.write

    def write_then_fail(self: NleExportStore, receipt: NleExportReceipt) -> NleExportReceipt:
        original_write(self, receipt)
        raise NleHandoffError("nle_export_write_failed", "fixture receipt failure")

    monkeypatch.setattr(NleExportStore, "write", write_then_fail)
    with pytest.raises(NleHandoffError, match="fixture receipt failure"):
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_receipt_failed",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert not destination.exists()
    assert not (root / "exports/handoffs/receipts/nle_receipt_failed.json").exists()


def test_writer_failure_does_not_leave_receipt_or_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "failed.fcpxml"

    def fail(_prepared: object) -> bytes:
        raise NleHandoffError("nle_export_write_failed", "fixture writer failure")

    monkeypatch.setattr(nle_handoff, "write_nle_export", fail)
    with pytest.raises(NleHandoffError, match="fixture writer failure"):
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_action_failed",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert not destination.exists()
    assert not (root / "exports/handoffs/receipts/nle_action_failed.json").exists()


@pytest.fixture(autouse=True)
def fake_source_timecode_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Application fixtures have fake media; container parsing is tested separately."""
    monkeypatch.setattr(
        nle_handoff,
        "inspect_source_timecode",
        lambda *_, **__: SourceTimecodeResolution("confirmed_absent", 0, "fixture"),
    )


@pytest.mark.parametrize("route", ["fcpxml", "fcp7_xml"])
def test_new_approval_reads_timecode_once_after_fingerprint_validation_and_preserves_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    source = ProjectStore(root).load().sources[0]
    destination = tmp_path / ("origin.fcpxml" if route == "fcpxml" else "origin.xml")
    calls: list[Path] = []

    def read_origin(
        path: Path,
        rate: RationalRate | None,
        media_types: tuple[str, ...],
    ) -> SourceTimecodeResolution:
        assert fingerprint_file(path) == source.fingerprint
        assert rate == RationalRate(25, 1)
        calls.append(path)
        return SourceTimecodeResolution("known_origin", 120_000, "fixture")

    monkeypatch.setattr(nle_handoff, "inspect_source_timecode", read_origin)
    kwargs = {
        "run_id": "wfr_test",
        "action_id": "nle_timecode",
        "edit_version_id": edit_version_id,
        "expected_revision": revision,
        "route": route,
        "destination": destination,
        "alignment_artifact_id": None,
    }
    baseline = nle_handoff.prepare_nle_export(root, **kwargs)
    first = approve_nle_export(root, **kwargs)
    assert calls == [baseline.timeline.main_track.clips[0].source_locator]
    assert first.receipt.request_hash == baseline.request_hash
    payload = destination.read_bytes()
    if route == "fcpxml":
        xml = ET.fromstring(payload)
        assert xml.find("./resources/asset").attrib["start"] == "1s"
        serialized = xml.findall(".//asset-clip")
        assert len(serialized) == len(baseline.timeline.main_track.clips)
        for item, clip in zip(serialized, baseline.timeline.main_track.clips, strict=True):
            assert item.attrib["start"] == fcpxml_time(clip.source_in_ticks + 120_000)
    else:
        xml = ET.fromstring(payload)
        assert xml.findtext(".//file/timecode/frame") == "25"

    def reject_read(*args: object) -> int:
        raise AssertionError("receipt readback must not run new source timecode parsing")

    monkeypatch.setattr(nle_handoff, "inspect_source_timecode", reject_read)
    second = approve_nle_export(root, **kwargs)
    assert second.readback is True
    assert second.receipt == first.receipt
    assert destination.read_bytes() == payload


def test_timecode_failure_does_not_publish_export_or_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, edit_version_id, revision = _prepare_single_export(tmp_path)
    destination = tmp_path / "unsupported.fcpxml"

    def unsupported(*args: object) -> int:
        raise NleHandoffError("nle_export_source_timecode_unsupported", "ambiguous tmcd")

    monkeypatch.setattr(nle_handoff, "inspect_source_timecode", unsupported)
    with pytest.raises(NleHandoffError, match="ambiguous tmcd"):
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_bad_timecode",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert not destination.exists()
    assert not (root / "exports/handoffs/receipts/nle_bad_timecode.json").exists()


@pytest.mark.parametrize(
    "payload,status,reason",
    [
        (b"source bytes", "unknown", "unrecognized"),
        (b"\x06\x0e\x2b\x34" + bytes(24), "unsupported", "MXF/KLV"),
        (b"", "unknown", "too short"),
    ],
    ids=["unrecognized", "mxf", "empty"],
)
@pytest.mark.parametrize("audio_only", [False, True], ids=["video", "audio"])
def test_real_resolution_failure_has_source_context_and_publishes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
    status: str,
    reason: str,
    audio_only: bool,
) -> None:
    from roughcut.adapters.source_timecode import inspect_source_timecode

    root, edit_version_id, revision = _prepare_single_export(
        tmp_path,
        media_payload=payload,
        audio_only=audio_only,
    )
    monkeypatch.setattr(nle_handoff, "inspect_source_timecode", inspect_source_timecode)
    destination = tmp_path / "unverified.fcpxml"
    source = ProjectStore(root).load().sources[0]
    with pytest.raises(NleHandoffError) as failure:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="unverified_origin",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=destination,
            alignment_artifact_id=None,
        )
    assert failure.value.code == f"nle_export_source_timecode_{status}"
    assert source.source_id in str(failure.value)
    assert source.display_name in str(failure.value)
    assert reason in str(failure.value)
    assert not destination.exists()
    assert not (root / "exports/handoffs/receipts/unverified_origin.json").exists()


def _plain_wave_payload() -> bytes:
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 48_000, 96_000, 2, 16)
    body = b"WAVE" + fmt + b"data" + struct.pack("<I", 16) + bytes(16)
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.mark.parametrize("audio_only", [False, True], ids=["video-movie", "audio-wave"])
def test_real_confirmed_absence_exports_zero_and_keeps_receipt_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    audio_only: bool,
) -> None:
    from roughcut.adapters.source_timecode import inspect_source_timecode

    def atom(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I4s", len(body) + 8, kind) + body

    def track(handler: bytes, sample: bytes) -> bytes:
        padding = 70 if handler == b"vide" else 20
        stsd = atom(
            b"stsd",
            struct.pack(">II", 0, 1) + atom(sample, bytes(6) + b"\x00\x01" + bytes(padding)),
        )
        return atom(
            b"trak",
            atom(
                b"mdia",
                atom(b"hdlr", bytes(8) + handler)
                + atom(
                    b"minf",
                    atom(
                        b"dinf",
                        atom(
                            b"dref", struct.pack(">II", 0, 1) + atom(b"url ", struct.pack(">I", 1))
                        ),
                    )
                    + atom(b"stbl", stsd),
                ),
            ),
        )

    payload = (
        _plain_wave_payload()
        if audio_only
        else atom(b"moov", track(b"vide", b"avc1") + track(b"soun", b"mp4a"))
    )
    root, edit_version_id, revision = _prepare_single_export(
        tmp_path,
        media_payload=payload,
        audio_only=audio_only,
    )
    monkeypatch.setattr(nle_handoff, "inspect_source_timecode", inspect_source_timecode)
    destination = tmp_path / "plain.fcpxml"
    kwargs = {
        "run_id": "wfr_test",
        "action_id": "plain_origin",
        "edit_version_id": edit_version_id,
        "expected_revision": revision,
        "route": "fcpxml",
        "destination": destination,
        "alignment_artifact_id": None,
    }
    first = approve_nle_export(root, **kwargs)
    xml = ET.fromstring(destination.read_bytes())
    assert all(asset.attrib["start"] == "0s" for asset in xml.findall("./resources/asset"))

    def reject_read(*args: object) -> SourceTimecodeResolution:
        raise AssertionError("Existing receipt must bypass source-origin resolution")

    monkeypatch.setattr(nle_handoff, "inspect_source_timecode", reject_read)
    assert approve_nle_export(root, **kwargs).receipt == first.receipt


def test_historical_correlation_v1_supports_workflow_status_and_nle_prepare(tmp_path, monkeypatch):
    from roughcut.application.workflows import workflow_status
    from roughcut.domain.alignment import (
        AUDALIGN_CORRELATION_PROFILE_VERSION,
        AUDALIGN_CORRELATION_WRITER_PROFILE,
        AUDALIGN_CORRELATION_WRITER_PROFILE_SHA256,
    )
    from roughcut.domain.workflow import canonical_sha256_v1

    root, edit_version_id, revision, current_operation, current_alignment = _prepare_multicam_export(
        tmp_path, monkeypatch
    )
    workflows = WorkflowStore(root)
    run = workflows.read_run("wfr_test")
    current = run.multicam_alignment_continuation
    setup = run.multicam_setup
    decision = run.artifact_refs["decision"]
    assert current and setup and decision and current.setup_hash
    profile_identity = {
        "writer_profile_name": AUDALIGN_CORRELATION_PROFILE_NAME,
        "writer_profile_version": AUDALIGN_CORRELATION_PROFILE_VERSION,
        "writer_profile_hash": AUDALIGN_CORRELATION_WRITER_PROFILE_SHA256,
    }
    operation, alignment = continuation_module._continuation_ids(
        run, decision, setup, current.setup_hash, **profile_identity,
    )
    legacy = replace(current, operation_id=operation, alignment_id=alignment, **profile_identity)
    _, request_hash = continuation_module._request_facts(
        root, run, legacy, setup, AUDALIGN_CORRELATION_WRITER_PROFILE,
    )
    legacy = replace(legacy, request_hash=request_hash)
    store = MediaOperationStore(root, run.project_id)
    original_record = store.read(current_operation)
    original_artifact = AlignmentStore(root).read(current_alignment)
    assert original_record and original_artifact and original_record.input_hash
    artifact = _fixture_alignment_artifact(
        root, operation_id=operation, alignment_id=alignment, request_hash=request_hash,
        input_hash=original_record.input_hash, partial=False,
    )
    artifact = replace(artifact, source_basis=original_artifact.source_basis)
    AlignmentStore(root).publish(alignment, artifact)
    with store.writer(operation, create=True) as acquired:
        assert acquired
        store.write_locked(replace(
            original_record, operation_id=operation, request_hash=request_hash,
            result_ref=AlignmentOperationResult(alignment, 1, artifact.content_hash),
        ))
    workflows.write_run(
        replace(run, multicam_alignment_continuation=legacy),
        expected_run_hash=canonical_sha256_v1(run.to_dict()),
    )
    status = workflow_status(root, run.run_id)
    assert status["multicam_alignment"]["status"] == "succeeded"
    prepared = nle_handoff.prepare_nle_export(
        root, run_id=run.run_id, action_id="nle_old_alignment", edit_version_id=edit_version_id,
        expected_revision=revision, route="fcpxml", destination=tmp_path / "legacy-align.fcpxml",
        alignment_artifact_id=alignment,
    )
    assert prepared.alignment == artifact
    assert prepared.timeline.auxiliary_tracks[0].clips


def test_approved_50p_exports_probe_historical_media_record_and_retain_stereo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nle_synthetic_media import make_50p_movie

    from roughcut.adapters.ffprobe import probe_media
    from roughcut.adapters.source_timecode import inspect_source_timecode

    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None
    monkeypatch.setenv("ROUGHCUT_FFPROBE_COMMAND", ffprobe)
    monkeypatch.setattr(nle_handoff, "inspect_source_timecode", inspect_source_timecode)

    source = tmp_path / "synthetic-original.mov"
    make_50p_movie(source)
    probe = probe_media(source)
    root, decision, revision = _prepare_single_export(
        tmp_path, media_payload=source.read_bytes(), frame_rate=50,
        source_probe=replace(probe, video_duration_ticks=None, audio_channels=None),
    )
    historical_source = ProjectStore(root).load().sources[0].to_dict()
    for route, suffix in (("fcp7_xml", "xml"), ("fcpxml", "fcpxml")):
        destination = tmp_path / f"public-50p.{suffix}"
        kwargs = {
            "run_id": "wfr_test", "action_id": f"new_50p_{route}", "edit_version_id": decision,
            "expected_revision": revision, "route": route, "destination": destination,
            "alignment_artifact_id": None,
        }
        prepared = nle_handoff.prepare_nle_export(root, **kwargs)
        assert prepared.request["project_frame_rate"] == {"numerator": 50, "denominator": 1}
        outcome = approve_nle_export(root, **kwargs)
        value = ET.fromstring(destination.read_bytes())
        if route == "fcp7_xml":
            assert value.findtext(".//file/timecode/frame") == "180002"
            assert value.findtext(".//file/duration") == "250"
            assert value.findtext("./sequence/media/audio/numOutputChannels") == "2"
        else:
            asset = value.find("./resources/asset")
            assert asset.attrib["start"] == fcpxml_time(432_004_800)
            assert asset.attrib["duration"] == "5s"
            assert asset.attrib["audioChannels"] == "2"
        readback = approve_nle_export(root, **kwargs)
        assert readback.readback and readback.receipt == outcome.receipt
    assert ProjectStore(root).load().sources[0].to_dict() == historical_source


@pytest.mark.parametrize("route", ["fcpxml", "fcp7_xml"])
def test_sony_rtmd_export_target_isolated_from_legacy_receipts(tmp_path, monkeypatch, route):
    import xml.etree.ElementTree as ET

    from nle_synthetic_media import sony_rtmd_movie

    from roughcut.adapters.source_timecode import inspect_source_timecode

    root, edit_version_id, revision = _prepare_single_export(
        tmp_path, media_payload=sony_rtmd_movie((1, 2, 3, 0, 47)), frame_rate=50,
    )
    project = ProjectStore(root).load()
    source = project.sources[0]
    probe = replace(
        source.probe, nominal_frame_rate={"numerator": 50, "denominator": 1},
        video_duration_ticks=600_000, audio_channels=2,
    )
    ProjectStore(root).save(
        replace(project, sources=(replace(source, probe=probe),)), expected_revision=revision,
    )
    monkeypatch.setattr(nle_handoff, "inspect_source_timecode", inspect_source_timecode)
    suffix = ".fcpxml" if route == "fcpxml" else ".xml"
    kwargs = dict(
        run_id="wfr_test", edit_version_id=edit_version_id, expected_revision=revision,
        route=route, alignment_artifact_id=None,
        action_id="legacy_target", destination=tmp_path / f"legacy{suffix}",
    )
    legacy = approve_nle_export(root, **kwargs)
    assert approve_nle_export(root, **kwargs, target_nle="final_cut").receipt == legacy.receipt
    with pytest.raises(NleHandoffError) as failure:
        approve_nle_export(root, **kwargs, target_nle="davinci_resolve")
    assert failure.value.code == "nle_export_action_conflict"
    davinci_request = {**kwargs, "action_id": "resolve_target",
                       "destination": tmp_path / f"resolve{suffix}", "target_nle": "davinci_resolve"}
    davinci = approve_nle_export(root, **davinci_request)
    assert approve_nle_export(root, **davinci_request).readback
    with pytest.raises(NleHandoffError) as failure:
        approve_nle_export(root, **{**davinci_request, "target_nle": "final_cut"})
    assert failure.value.code == "nle_export_action_conflict"

    legacy_xml = ET.parse(legacy.receipt.destination)
    davinci_xml = ET.parse(davinci.receipt.destination)
    if route == "fcpxml":
        assert legacy_xml.find(".//resources/asset").get("start") == "0s"
        assert davinci_xml.find(".//resources/asset").get("start") == "186197/50s"
    else:
        assert legacy_xml.findtext(".//file/timecode/frame") is None
        assert davinci_xml.findtext(".//file/timecode/frame") == "186197"


@pytest.mark.parametrize(
    ("project_fps", "source_fps"),
    [(25, 25), (25, 50), (50, 25)],
)
def test_fcp7_25p_requires_verified_video_frame_extent_and_never_uses_audio_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_fps: int, source_fps: int
) -> None:
    from roughcut.adapters.ffprobe import ProbeError

    probe = MediaProbe(
        duration_ticks=600_000,
        container_start_ticks=0,
        first_content_ticks=0,
        video_codec="h264",
        width=1920,
        height=1080,
        nominal_frame_rate={"numerator": source_fps, "denominator": 1},
        is_vfr=False,
        audio_codec="aac",
        audio_sample_rate=48_000,
        rotation_degrees=0,
        video_duration_ticks=None,
        audio_channels=2,
    )
    root, edit_version_id, revision = _prepare_single_export(
        tmp_path, frame_rate=project_fps, source_probe=probe
    )

    def fail_probe(_path: Path) -> MediaProbe:
        raise ProbeError("fixture stub cannot be probed")

    monkeypatch.setattr(nle_handoff, "probe_media", fail_probe)
    with pytest.raises(NleHandoffError) as missing:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id=f"missing_extent_{project_fps}_{source_fps}",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcp7_xml",
            destination=tmp_path / f"missing_{project_fps}_{source_fps}.xml",
            alignment_artifact_id=None,
        )
    assert missing.value.code == "nle_export_source_frame_extent_unknown"

    # Video frame extent present, but audio_channels missing and backfill fails -> fail closed.
    no_channels_probe = replace(probe, video_duration_ticks=576_000, audio_channels=None)
    project = ProjectStore(root).load()
    src = project.sources[0]
    ProjectStore(root).save(
        replace(project, sources=(replace(src, probe=no_channels_probe),)),
        expected_revision=revision,
    )
    with pytest.raises(NleHandoffError) as missing_ch:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id=f"missing_ch_{project_fps}_{source_fps}",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcp7_xml",
            destination=tmp_path / f"missing_ch_{project_fps}_{source_fps}.xml",
            alignment_artifact_id=None,
        )
    assert missing_ch.value.code == "nle_export_source_audio_channels_unknown"

    # Now supply a read-only backfill probe whose video duration (576,000) is shorter
    # than the container duration (600,000) and audio_channels=2.
    # Export must use 576,000 for <file>/<duration> (50x25 skips exact-frame export here).
    if project_fps == 25:
        backfilled_probe = replace(probe, video_duration_ticks=576_000, audio_channels=2)
        monkeypatch.setattr(nle_handoff, "probe_media", lambda _path: backfilled_probe)
        destination = tmp_path / f"backfilled_{project_fps}_{source_fps}.xml"
        outcome = approve_nle_export(
            root,
            run_id="wfr_test",
            action_id=f"backfilled_{project_fps}_{source_fps}",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcp7_xml",
            destination=destination,
            alignment_artifact_id=None,
        )
        assert outcome.receipt.route == "fcp7_xml"
        xml = ET.fromstring(destination.read_bytes())
        expected_frames = str(576_000 // (120_000 // source_fps))
        assert xml.findtext(".//file/duration") == expected_frames


def test_alignment_read_exposes_decision_coverage_including_unpaired_and_empty_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    from roughcut import cli, m2_7_public_capability
    from roughcut.adapters.alignment_store import AlignmentStore
    from roughcut.application.alignments import read_alignment
    from roughcut.domain.alignment import AlignmentError
    from roughcut.mcp import handle_request

    root = _workflow_project(tmp_path)
    base = ProjectStore(root).load()
    src_a = base.sources[0]
    src_n = replace(src_a, source_id="src_n", display_name="unpaired_scene.mp4")
    src_b = replace(src_a, source_id="src_b", display_name="aux_cam.mp4")
    decision_base, _ = _decision("project_fixture")
    unpaired_decision = replace(
        decision_base,
        edit_version_id="edit_mixed_cov",
        proposal_snapshot=replace(
            decision_base.proposal_snapshot,
            proposal_id="prop_mixed_cov",
            clips=(
                EditClip("clip_1", "src_a", "tr_a", "seg_1", 0, 7_200_000, "paired", "一"),
                EditClip("clip_2", "src_n", "tr_n", "seg_2", 0, 7_200_000, "unpaired", "二"),
            ),
            total_duration_ticks=14_400_000,
        ),
    )
    empty_aux_decision = replace(
        decision_base,
        edit_version_id="edit_empty_aux",
        proposal_snapshot=replace(
            decision_base.proposal_snapshot,
            proposal_id="prop_empty_aux",
            clips=(unpaired_decision.proposal_snapshot.clips[1],),
            total_duration_ticks=7_200_000,
        ),
    )
    from roughcut.domain.edit import NarrationPlaceholderClip

    placeholder_only_decision = replace(
        decision_base,
        edit_version_id="edit_placeholder_aux",
        proposal_snapshot=replace(
            decision_base.proposal_snapshot,
            proposal_id="prop_placeholder_aux",
            clips=(
                NarrationPlaceholderClip(
                    clip_id="clip_ph_1",
                    narration_block_id="blk_nar_1",
                    media_version=1,
                    media_id="nar_media_1",
                    media_frames=50,
                    source_in_ticks=0,
                    source_out_ticks=240_000,
                    reason="narration",
                    display_text="未录解说占位",
                ),
                unpaired_decision.proposal_snapshot.clips[1],
            ),
            total_duration_ticks=7_440_000,
        ),
    )
    (root / "edits").mkdir(exist_ok=True)
    for dec in (unpaired_decision, empty_aux_decision, placeholder_only_decision):
        (root / "edits" / f"{dec.edit_version_id}.json").write_text(
            json.dumps(dec.to_dict()), encoding="utf-8"
        )
    ProjectStore(root).save(
        replace(
            base,
            revision=1,
            sources=(src_a, src_n, src_b),
            active_edit_version_id=unpaired_decision.edit_version_id,
        ),
        expected_revision=base.revision,
    )
    artifact = _fixture_alignment_artifact(
        root,
        operation_id="op_alignment",
        alignment_id="alignment_read_test",
        request_hash="c" * 64,
        input_hash="d" * 64,
        partial=True,
    )
    AlignmentStore(root).publish(artifact.alignment_id, artifact)

    # Pure read-only alignment_read works even on unsupported M2.7 execution platforms.
    monkeypatch.setattr(m2_7_public_capability.platform, "system", lambda: "Linux")
    state = read_alignment(
        root, artifact.alignment_id, edit_version_id=unpaired_decision.edit_version_id
    )
    assert state.alignment_ref["alignment_id"] == artifact.alignment_id
    assert state.alignment_ref["content_hash"] == artifact.content_hash
    assert state.decision_coverage is not None
    assert state.decision_coverage["is_active_decision"] is True
    assert state.decision_coverage["decision_duration_ticks"] == 14_400_000
    cam = state.decision_coverage["auxiliary_cameras"][0]
    assert cam["camera_id"] == "aux"
    assert cam["mapped_ticks"] == 7_200_000
    assert cam["gap_ticks"] == 7_200_000
    assert cam["empty_track"] is False
    assert cam["gaps"] == [
        {
            "timeline_in_ticks": 7_200_000,
            "timeline_out_ticks": 14_400_000,
            "reasons": ["unpaired_main_source"],
        }
    ]

    # When Decision contains only unpaired clips, empty_track is True and has_mapped_auxiliary_media is False.
    empty_state = read_alignment(
        root, artifact.alignment_id, edit_version_id=empty_aux_decision.edit_version_id
    )
    assert empty_state.decision_coverage is not None
    assert empty_state.decision_coverage["is_active_decision"] is False
    empty_cam = empty_state.decision_coverage["auxiliary_cameras"][0]
    assert empty_cam["empty_track"] is True
    assert empty_cam["has_mapped_auxiliary_media"] is False
    assert empty_cam["mapped_ticks"] == 0
    assert empty_cam["gap_ticks"] == 7_200_000

    # When Decision has a narration placeholder clip + unpaired clip, NLE emits the placeholder clip on aux track:
    # empty_track must be False while has_mapped_auxiliary_media is False.
    ph_state = read_alignment(
        root, artifact.alignment_id, edit_version_id=placeholder_only_decision.edit_version_id
    )
    assert ph_state.decision_coverage is not None
    ph_cam = ph_state.decision_coverage["auxiliary_cameras"][0]
    assert ph_cam["mapped_ticks"] == 0
    assert ph_cam["placeholder_ticks"] == 240_000
    assert ph_cam["gap_ticks"] == 7_200_000
    assert ph_cam["empty_track"] is False
    assert ph_cam["has_mapped_auxiliary_media"] is False

    # MCP round-trip
    mcp_resp = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "alignment_read",
                "arguments": {
                    "project_path": str(root),
                    "alignment_id": artifact.alignment_id,
                    "edit_version_id": unpaired_decision.edit_version_id,
                },
            },
        }
    )
    assert mcp_resp is not None and mcp_resp["result"]["isError"] is False
    mcp_payload = json.loads(mcp_resp["result"]["content"][0]["text"])
    assert mcp_payload["alignment_ref"] == state.alignment_ref
    assert mcp_payload["decision_coverage"] == state.decision_coverage

    # CLI round-trip
    cli.main(
        [
            "alignment-read",
            "--project",
            str(root),
            "--alignment-id",
            artifact.alignment_id,
            "--edit-version-id",
            unpaired_decision.edit_version_id,
            "--json",
        ]
    )
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["ok"] is True
    assert cli_payload["tool_schema_version"] == 34
    assert cli_payload["alignment_ref"] == state.alignment_ref
    assert cli_payload["decision_coverage"] == state.decision_coverage

    # Missing alignment / missing decision / foreign project_id fail closed
    with pytest.raises(AlignmentError) as missing_align:
        read_alignment(root, "alignment_missing")
    assert missing_align.value.code == "alignment_not_found"
    with pytest.raises(AlignmentError) as missing_dec:
        read_alignment(root, artifact.alignment_id, edit_version_id="edit_missing")
    assert missing_dec.value.code == "alignment_decision_not_found"
    foreign = replace(artifact, alignment_id="alignment_foreign", project_id="proj_other_999")
    AlignmentStore(root).publish(foreign.alignment_id, foreign)
    with pytest.raises(AlignmentError) as foreign_err:
        read_alignment(root, foreign.alignment_id)
    assert foreign_err.value.code == "alignment_integrity_error"
    outside = tmp_path / "outside_decision.json"
    outside.write_text(json.dumps(unpaired_decision.to_dict()), encoding="utf-8")
    symlink_dec = root / "edits" / "edit_symlink.json"
    symlink_dec.symlink_to(outside)
    with pytest.raises(AlignmentError) as symlink_err:
        read_alignment(root, artifact.alignment_id, edit_version_id="edit_symlink")
    assert symlink_err.value.code == "alignment_integrity_error"


def test_davinci_legacy_v4_fcpxml_receipt_reads_back_and_rejects_added_path_rewrite(
    tmp_path: Path,
) -> None:
    import json
    import xml.etree.ElementTree as ET
    from roughcut.adapters.nle_export_store import NleExportStore
    from roughcut.application.nle_handoff import (
        NLE_EXPORT_TIMING_POLICY,
        NLE_EXPORT_TIMING_POLICY_V5,
        NLE_EXPORT_TIMING_POLICY_V6,
        prepare_nle_export,
    )
    from roughcut.domain.nle_handoff import nle_export_request_hash

    verified_probe = MediaProbe(
        duration_ticks=600_000,
        container_start_ticks=0,
        first_content_ticks=0,
        video_codec="h264",
        width=1920,
        height=1080,
        nominal_frame_rate={"numerator": 25, "denominator": 1},
        is_vfr=False,
        audio_codec="aac",
        audio_sample_rate=48_000,
        rotation_degrees=0,
        video_duration_ticks=600_000,
        audio_channels=2,
    )
    root, edit_version_id, revision = _prepare_single_export(tmp_path, source_probe=verified_probe)
    dest = tmp_path / "davinci_legacy.fcpxml"
    outcome = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_davinci_v4_legacy",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=dest,
        alignment_artifact_id=None,
        target_nle="davinci_resolve",
    )
    assert outcome.readback is False
    parsed = ET.fromstring(dest.read_bytes())
    assert parsed.attrib["version"] == "1.10"

    # Rewrite the persisted receipt's request_hash to simulate an existing v4 DaVinci FCPXML receipt
    # (export_timing_policy="frame_projection_and_audio_v4", no "fcpxml_version" key).
    prepared = prepare_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_davinci_v4_legacy",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=dest,
        alignment_artifact_id=None,
        target_nle="davinci_resolve",
    )
    assert prepared.request["export_timing_policy"] == NLE_EXPORT_TIMING_POLICY_V6
    assert prepared.request["fcpxml_version"] == "1.10"
    legacy_v4_req = dict(prepared.request)
    legacy_v4_req.pop("fcpxml_version")
    legacy_v4_req["export_timing_policy"] = NLE_EXPORT_TIMING_POLICY
    legacy_v4_hash = nle_export_request_hash(legacy_v4_req)

    legacy_v5_req = dict(prepared.request)
    legacy_v5_req["export_timing_policy"] = NLE_EXPORT_TIMING_POLICY_V5
    legacy_v5_hash = nle_export_request_hash(legacy_v5_req)

    from roughcut.domain.workflow import canonical_json_v1

    receipt_path = root / "exports" / "handoffs" / "receipts" / "nle_davinci_v4_legacy.json"
    receipt_payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt_payload["request_hash"] = legacy_v5_hash
    receipt_path.write_bytes(canonical_json_v1(receipt_payload) + b"\n")
    replay_v5 = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_davinci_v4_legacy",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=dest,
        alignment_artifact_id=None,
        target_nle="davinci_resolve",
    )
    assert replay_v5.readback is True
    assert replay_v5.receipt.request_hash == legacy_v5_hash

    receipt_payload["request_hash"] = legacy_v4_hash
    receipt_path.write_bytes(canonical_json_v1(receipt_payload) + b"\n")

    # Idempotent retry without path_rewrite MUST succeed!
    replay = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_davinci_v4_legacy",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=dest,
        alignment_artifact_id=None,
        target_nle="davinci_resolve",
    )
    assert replay.readback is True
    assert replay.receipt.request_hash == legacy_v4_hash

    # Retrying the same action_id WITH path_rewrite MUST fail closed with nle_export_action_conflict!
    with pytest.raises(NleHandoffError) as conflict:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_davinci_v4_legacy",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=dest,
            alignment_artifact_id=None,
            target_nle="davinci_resolve",
            path_rewrite={"from_prefix": str(tmp_path), "to_prefix": "/Volumes/EditSSD"},
        )
    assert conflict.value.code == "nle_export_action_conflict"


def test_approve_nle_export_path_rewrite_preserves_placeholder_companion_uri(
    tmp_path: Path,
) -> None:
    import xml.etree.ElementTree as ET
    from roughcut.adapters.fcp7_xml import write_fcp7_xml
    from roughcut.adapters.fcpxml import FCPXML_DAVINCI_VERSION, write_fcpxml
    from roughcut.application.nle_handoff import NlePlaceholderDelivery
    from roughcut.domain.edit import NarrationPlaceholderClip
    from roughcut.domain.narration_placeholder import (
        NARRATION_PLACEHOLDER_GENERATOR,
        NARRATION_PLACEHOLDER_LABEL,
        NarrationPlaceholderMedia,
        placeholder_source_asset,
    )
    from roughcut.domain.nle_handoff import NlePathRewrite

    root = _workflow_project(tmp_path)
    media = tmp_path / "export source.mp4"
    media.write_bytes(b"source")
    project = ProjectStore(root).load()
    source = replace(
        project.sources[0],
        kind="video",
        locator={"absolute_path": str(media)},
        fingerprint=fingerprint_file(media),
        probe=MediaProbe(
            duration_ticks=600_000,
            container_start_ticks=0,
            first_content_ticks=0,
            video_codec="h264",
            width=1920,
            height=1080,
            nominal_frame_rate={"numerator": 25, "denominator": 1},
            is_vfr=False,
            audio_codec="aac",
            audio_sample_rate=48_000,
            rotation_degrees=0,
            video_duration_ticks=600_000,
            audio_channels=2,
        ),
    )
    decision, _ = _decision(project.project_id)
    ph_media = NarrationPlaceholderMedia(
        media_id="phm_test_01",
        media_version=1,
        label=NARRATION_PLACEHOLDER_LABEL,
        generator=NARRATION_PLACEHOLDER_GENERATOR,
        video_frames=25,
        font_path="/System/Library/Fonts/PingFang.ttc",
        content_sha256="b" * 64,
        fingerprint=SourceFingerprint(128, 1, "b" * 64),
        probe=MediaProbe(
            duration_ticks=120_000,
            container_start_ticks=0,
            first_content_ticks=0,
            video_codec="h264",
            width=1920,
            height=1080,
            nominal_frame_rate={"numerator": 25, "denominator": 1},
            is_vfr=False,
            audio_codec="aac",
            audio_sample_rate=48_000,
            rotation_degrees=0,
            video_duration_ticks=120_000,
            audio_channels=2,
        ),
        created_at="2026-10-16T00:00:00.000000Z",
    )
    delivered_ph = tmp_path / "out_placeholder_media" / "phm_test_01.mp4"
    delivery = NlePlaceholderDelivery(
        media=ph_media,
        source=placeholder_source_asset(ph_media),
        source_path=tmp_path / "ph_src.mp4",
        delivered_path=delivered_ph,
    )
    mixed_decision = replace(
        decision,
        proposal_snapshot=replace(
            decision.proposal_snapshot,
            clips=(
                EditClip("clip_1", source.source_id, "tr_a", "seg_1", 0, 120_000, "保留", "原声"),
                NarrationPlaceholderClip(
                    clip_id="clip_ph_1",
                    narration_block_id="blk_narr_1",
                    media_version=ph_media.media_version,
                    media_id=ph_media.media_id,
                    media_frames=ph_media.video_frames,
                    source_in_ticks=0,
                    source_out_ticks=120_000,
                    reason="解说待配音",
                    display_text="解说占位",
                ),
            ),
            total_duration_ticks=240_000,
        ),
    )
    project = replace(
        project,
        sources=(source,),
        active_edit_version_id=mixed_decision.edit_version_id,
    )
    timeline = project_handoff_timeline(
        project,
        mixed_decision,
        {source.source_id: media},
        alignment=None,
        placeholder_deliveries=(delivery,),
    )
    assert timeline.main_track.clips[0].is_placeholder is False
    assert timeline.main_track.clips[1].is_placeholder is True

    # Broad prefix covering BOTH source media and companion directory
    rewrite = NlePathRewrite(str(tmp_path), "/Volumes/EditSSD")
    # 1) Final Cut FCPXML 1.14 keeps companion placeholder URI unrewritten
    fcp_root = ET.fromstring(write_fcpxml(timeline, path_rewrite=rewrite))
    fcp_assets = {
        el.attrib["uid"]: el.find("media-rep").attrib["src"]  # type: ignore[union-attr]
        for el in fcp_root.findall("./resources/asset")
    }
    assert fcp_assets[source.source_id].startswith("file:///Volumes/EditSSD/")
    assert fcp_assets[ph_media.media_id] == delivered_ph.as_uri()

    # 2) DaVinci Resolve FCPXML 1.10 rewrites real source & emits native <gap>+<marker> (zero phm_* asset)
    davinci_root = ET.fromstring(
        write_fcpxml(
            timeline,
            fcpxml_version=FCPXML_DAVINCI_VERSION,
            mixed_rate_mode=True,
            path_rewrite=rewrite,
        )
    )
    davinci_assets = {
        el.attrib["id"]: el.find("media-rep").attrib["src"]  # type: ignore[union-attr]
        for el in davinci_root.findall("./resources/asset")
    }
    assert list(davinci_assets) == [f"asset-{source.source_id}"]
    assert davinci_assets[f"asset-{source.source_id}"].startswith("file:///Volumes/EditSSD/")
    davinci_gaps = davinci_root.findall("./library/event/project/sequence/spine/gap")
    assert len(davinci_gaps) == 1
    assert davinci_gaps[0].attrib["name"] == "【占位】解说占位"
    assert davinci_gaps[0].find("./marker") is not None

    # 3) Same SourceAsset-only companion isolation in FCP7 XML
    fcp7_root = ET.fromstring(write_fcp7_xml(timeline, path_rewrite=rewrite))
    pathurls = {
        file_el.attrib["id"]: file_el.findtext("pathurl")
        for file_el in fcp7_root.findall(".//file")
        if file_el.find("pathurl") is not None
    }
    assert (pathurls[f"file-{source.source_id}"] or "").startswith("file:///Volumes/EditSSD/")
    assert pathurls[f"file-{ph_media.media_id}"] == delivered_ph.as_uri()


def test_davinci_fcpxml_native_placeholder_gaps_skip_companion_and_replay_v4_v5_placeholders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json
    import xml.etree.ElementTree as ET

    from roughcut.application.nle_handoff import (
        NLE_EXPORT_TIMING_POLICY,
        NLE_EXPORT_TIMING_POLICY_V5,
        prepare_nle_export,
    )
    from roughcut.domain.edit import NarrationPlaceholderClip
    from roughcut.domain.narration_placeholder import (
        NARRATION_PLACEHOLDER_GENERATOR,
        NARRATION_PLACEHOLDER_LABEL,
        NarrationPlaceholderMedia,
    )
    from roughcut.domain.nle_handoff import (
        NlePlaceholderMediaBinding,
        nle_export_request_hash,
        placeholder_companion_directory,
    )
    from roughcut.domain.workflow import canonical_json_v1, canonical_sha256_v1

    verified_probe = MediaProbe(
        duration_ticks=600_000,
        container_start_ticks=0,
        first_content_ticks=0,
        video_codec="h264",
        width=1920,
        height=1080,
        nominal_frame_rate={"numerator": 25, "denominator": 1},
        is_vfr=False,
        audio_codec="aac",
        audio_sample_rate=48_000,
        rotation_degrees=0,
        video_duration_ticks=600_000,
        audio_channels=2,
    )
    root, edit_version_id, revision = _prepare_single_export(tmp_path, source_probe=verified_probe)
    ph_bytes = b"synthetic-placeholder-mp4-bytes"
    ph_sha = hashlib.sha256(ph_bytes).hexdigest()
    ph_dir = root / "generated" / "narration-placeholder"
    ph_dir.mkdir(parents=True)
    ph_file = ph_dir / "phm_gaptest_01.mp4"
    ph_file.write_bytes(ph_bytes)
    ph_media = NarrationPlaceholderMedia(
        media_id="phm_gaptest_01",
        media_version=1,
        label=NARRATION_PLACEHOLDER_LABEL,
        generator=NARRATION_PLACEHOLDER_GENERATOR,
        video_frames=25,
        font_path="/System/Library/Fonts/PingFang.ttc",
        content_sha256=ph_sha,
        fingerprint=SourceFingerprint(len(ph_bytes), 1, ph_sha),
        probe=MediaProbe(
            duration_ticks=120_000,
            container_start_ticks=0,
            first_content_ticks=0,
            video_codec="h264",
            width=1920,
            height=1080,
            nominal_frame_rate={"numerator": 25, "denominator": 1},
            is_vfr=False,
            audio_codec="aac",
            audio_sample_rate=48_000,
            rotation_degrees=0,
            video_duration_ticks=120_000,
            audio_channels=2,
        ),
        created_at="2026-10-16T00:00:00.000000Z",
    )
    monkeypatch.setattr(nle_handoff, "ensure_narration_placeholder_media", lambda *a, **k: ph_media)

    # Convert the active Decision to 100% pure narration placeholder (zero real source clips!)
    edit_path = root / "edits" / f"{edit_version_id}.json"
    edit_data = json.loads(edit_path.read_text(encoding="utf-8"))
    ph_clip = NarrationPlaceholderClip(
        clip_id="clip_ph_only",
        narration_block_id="blk_narr_only",
        media_version=ph_media.media_version,
        media_id=ph_media.media_id,
        media_frames=ph_media.video_frames,
        source_in_ticks=0,
        source_out_ticks=120_000,
        reason="解说待配音",
        display_text="纯解说占位段落",
    )
    edit_data["proposal_snapshot"]["clips"] = [ph_clip.to_dict()]
    edit_data["proposal_snapshot"]["total_duration_ticks"] = 120_000
    edit_bytes = canonical_json_v1(edit_data) + b"\n"
    edit_path.write_bytes(edit_bytes)
    edit_file_sha = hashlib.sha256(edit_bytes).hexdigest()

    # Re-sign Decision content hash in workflow run & approval chain
    from roughcut.application.workflows import _artifact_hash
    from roughcut.domain.edit import EditDecision

    decision_obj = EditDecision.from_dict(edit_data)
    new_hash = _artifact_hash("decision", decision_obj)
    run_path = root / "workflow" / "runs" / "wfr_test.json"
    run_data = json.loads(run_path.read_text(encoding="utf-8"))
    old_hash = run_data["artifact_refs"]["decision"]["content_hash"]
    for json_file in (root / "workflow").rglob("*.json"):
        raw = json_file.read_text(encoding="utf-8")
        if old_hash in raw:
            json_file.write_text(raw.replace(old_hash, new_hash), encoding="utf-8")
    # Re-hash approval & receipt refs inside run_data
    for appr_file in (root / "workflow" / "approvals").glob("*.json"):
        appr_obj = json.loads(appr_file.read_text(encoding="utf-8"))
        appr_file.write_bytes(canonical_json_v1(appr_obj) + b"\n")
        appr_hash = canonical_sha256_v1(appr_obj)
        run_data = json.loads(run_path.read_text(encoding="utf-8"))
        for ref in run_data["approval_refs"].values():
            if ref and ref["approval_id"] == appr_obj["approval_id"]:
                ref["record_hash"] = appr_hash
        run_path.write_bytes(canonical_json_v1(run_data) + b"\n")
    for rec_file in (root / "workflow" / "receipts").glob("*.json"):
        rec_obj = json.loads(rec_file.read_text(encoding="utf-8"))
        if rec_obj["action"] == "adopt_roughcut":
            rec_obj["mutation"]["content_hash"] = new_hash
            for output_ref in rec_obj.get("output_refs", []):
                if output_ref.get("relative_path") == f"edits/{edit_version_id}.json":
                    output_ref["content_hash"] = edit_file_sha
            rec_file.write_bytes(canonical_json_v1(rec_obj) + b"\n")
            run_data = json.loads(run_path.read_text(encoding="utf-8"))
            if run_data.get("last_receipt_ref", {}).get("action_id") == rec_obj["action_id"]:
                run_data["last_receipt_ref"]["receipt_hash"] = canonical_sha256_v1(rec_obj)
            run_path.write_bytes(canonical_json_v1(run_data) + b"\n")

    # 1) Pure-placeholder DaVinci FCPXML 1.10 export succeeds with ZERO companion dir & gap_count=1
    dest = tmp_path / "pure_placeholder_resolve.fcpxml"
    outcome = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_pure_ph_resolve",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=dest,
        alignment_artifact_id=None,
        target_nle="davinci_resolve",
    )
    assert outcome.readback is False
    assert outcome.receipt.source_snapshots == ()
    assert outcome.receipt.placeholder_media == ()
    assert outcome.receipt.placeholder_gap_count == 1
    assert not placeholder_companion_directory(dest).exists()
    xml_doc = ET.fromstring(dest.read_bytes())
    assert xml_doc.findall("./resources/asset") == []
    gaps = xml_doc.findall("./library/event/project/sequence/spine/gap")
    assert len(gaps) == 1 and gaps[0].attrib["name"] == "【占位】纯解说占位段落"

    # 2) Simulate legacy v5 and legacy v4 DaVinci receipts that DID carry placeholder_media + companion file
    companion = placeholder_companion_directory(dest)
    companion.mkdir()
    delivered_companion = companion / f"{ph_media.media_id}.mp4"
    delivered_companion.write_bytes(ph_bytes)
    legacy_binding = NlePlaceholderMediaBinding(
        media_id=ph_media.media_id,
        media_version=ph_media.media_version,
        content_sha256=ph_sha,
        locator_hash=canonical_sha256_v1({"locator": str(delivered_companion)}),
        duration_ticks=ph_media.probe.duration_ticks,
    )
    prepared = prepare_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_pure_ph_resolve",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=dest,
        alignment_artifact_id=None,
        target_nle="davinci_resolve",
    )
    legacy_v5_req = dict(prepared.request)
    legacy_v5_req.pop("placeholder_gaps")
    legacy_v5_req["placeholder_media"] = [legacy_binding.to_dict()]
    legacy_v5_req["export_timing_policy"] = NLE_EXPORT_TIMING_POLICY_V5
    legacy_v5_hash = nle_export_request_hash(legacy_v5_req)

    legacy_v4_req = dict(legacy_v5_req)
    legacy_v4_req.pop("fcpxml_version")
    legacy_v4_req["export_timing_policy"] = NLE_EXPORT_TIMING_POLICY
    legacy_v4_hash = nle_export_request_hash(legacy_v4_req)

    receipt_path = root / "exports" / "handoffs" / "receipts" / "nle_pure_ph_resolve.json"
    for expected_hash in (legacy_v5_hash, legacy_v4_hash):
        rec_payload = json.loads(receipt_path.read_text(encoding="utf-8"))
        rec_payload.pop("placeholder_gap_count", None)
        rec_payload["placeholder_media"] = [legacy_binding.to_dict()]
        rec_payload["request_hash"] = expected_hash
        receipt_path.write_bytes(canonical_json_v1(rec_payload) + b"\n")
        replayed = approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_pure_ph_resolve",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=dest,
            alignment_artifact_id=None,
            target_nle="davinci_resolve",
        )
        assert replayed.readback is True
        assert replayed.receipt.request_hash == expected_hash
        assert replayed.receipt.placeholder_media == (legacy_binding,)


def test_davinci_fcpxml_110_backfills_and_enforces_video_eof_on_legacy_same_rate_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy 25p source lacking video_duration_ticks must probe and enforce true video EOF, never silently fall back to container duration."""
    import json
    from roughcut.adapters.ffprobe import ProbeError

    legacy_probe = MediaProbe(
        duration_ticks=600_000,
        container_start_ticks=0,
        first_content_ticks=0,
        video_codec="h264",
        width=1920,
        height=1080,
        nominal_frame_rate={"numerator": 25, "denominator": 1},
        is_vfr=False,
        audio_codec="aac",
        audio_sample_rate=48_000,
        rotation_degrees=0,
        video_duration_ticks=None,
        audio_channels=2,
    )
    root, edit_version_id, revision = _prepare_single_export(tmp_path, source_probe=legacy_probe)

    # Case 1: probe_media fails -> MUST fail closed with nle_export_source_frame_extent_unknown
    monkeypatch.setattr(nle_handoff, "probe_media", lambda _path: (_ for _ in ()).throw(ProbeError("unreadable")))
    with pytest.raises(NleHandoffError) as missing_extent:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_legacy_eof_unknown",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "eof_unknown.fcpxml",
            alignment_artifact_id=None,
            target_nle="davinci_resolve",
        )
    assert missing_extent.value.code == "nle_export_source_frame_extent_unknown"

    # Case 2: probe_media returns real video EOF 576_000 (< 600_000 container) -> in-bounds clip emits 24/5s asset duration
    probed = replace(legacy_probe, video_duration_ticks=576_000)
    monkeypatch.setattr(nle_handoff, "probe_media", lambda _path: probed)
    ok_dest = tmp_path / "eof_backfilled.fcpxml"
    ok_outcome = approve_nle_export(
        root,
        run_id="wfr_test",
        action_id="nle_legacy_eof_backfilled",
        edit_version_id=edit_version_id,
        expected_revision=revision,
        route="fcpxml",
        destination=ok_dest,
        alignment_artifact_id=None,
        target_nle="davinci_resolve",
    )
    assert ok_outcome.receipt.route == "fcpxml"
    xml_ok = ET.fromstring(ok_dest.read_bytes())
    assert xml_ok.find(".//resources/asset").attrib["duration"] == fcpxml_time(576_000)  # type: ignore[union-attr]

    # Case 3: probed video EOF is shorter than the adopted clip's source_out_ticks -> MUST reject past EOF!
    edit_data = json.loads((root / "edits" / f"{edit_version_id}.json").read_text(encoding="utf-8"))
    max_clip_out = max(clip["source_out_ticks"] for clip in edit_data["proposal_snapshot"]["clips"])
    shorter_video_eof = max_clip_out - 24_000
    assert shorter_video_eof > 0
    monkeypatch.setattr(
        nle_handoff,
        "probe_media",
        lambda _path: replace(legacy_probe, video_duration_ticks=shorter_video_eof),
    )
    with pytest.raises(NleHandoffError) as past_eof:
        approve_nle_export(
            root,
            run_id="wfr_test",
            action_id="nle_legacy_eof_exceeded",
            edit_version_id=edit_version_id,
            expected_revision=revision,
            route="fcpxml",
            destination=tmp_path / "eof_exceeded.fcpxml",
            alignment_artifact_id=None,
            target_nle="davinci_resolve",
        )
    assert past_eof.value.code == "nle_export_integrity_error"
    assert not (tmp_path / "eof_exceeded.fcpxml").exists()
