"""W8 native Windows M2.7 multicam alignment, concurrency, and parallel render gate."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from windows.w6_support import build_persistent_runtime, run_ffmpeg, tool_paths

from roughcut.adapters.alignment_store import AlignmentStore
from roughcut.adapters.artifact_store import write_new_json
from roughcut.adapters.child_budget import ChildBudget, _WindowsJob
from roughcut.adapters.ffmpeg import multicam_parallel as mp_adapter
from roughcut.adapters.media_operation_store import MediaOperationStore
from roughcut.adapters.project_store import ProjectStore
from roughcut.adapters.runtime_binding import (
    AUDALIGN_PROVIDER,
    AUDALIGN_UPSTREAM_COMMIT,
    RuntimeAlignmentPython,
    RuntimeBinding,
    audalign_distribution_versions_for,
    audalign_distributions_for,
    current_platform,
    publish_runtime_binding,
)
from roughcut.adapters.workflow_store import WorkflowStore
from roughcut.application import alignments as alignments_module
from roughcut.application import multicam_continuation as continuation_module
from roughcut.application.agent_context import calculate_agent_context_hash
from roughcut.application.alignments import AlignmentOutcome, read_alignment
from roughcut.application.media_operations import media_operation_status
from roughcut.application.multicam_parallel import (
    prepare_multicam_parallel_render,
    start_multicam_parallel_render,
)
from roughcut.application.nle_handoff import approve_nle_export
from roughcut.application.projects import create_project
from roughcut.application.sources import add_source
from roughcut.application.workflows import workflow_action, workflow_start, workflow_status
from roughcut.domain.alignment import (
    AUDALIGN_CORRELATION_ALGORITHM_NAME,
    AUDALIGN_CORRELATION_PROFILE_NAME,
    AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
    AUDALIGN_OVERLAP_PROBE_TICKS,
    AUDALIGN_TWO_STAGE_ALGORITHM_VERSION,
    AUDALIGN_TWO_STAGE_PROFILE_VERSION,
    AUDALIGN_VERSION,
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
from roughcut.domain.bindings import SourceTranscriptBinding
from roughcut.domain.brief import EditBrief
from roughcut.domain.media_operation import (
    AlignmentOperationResult,
    MediaOperationRecord,
)
from roughcut.domain.project import ImportMode
from roughcut.domain.render import ToolResolution
from roughcut.domain.transcript import (
    TimedTranscript,
    TranscriptProvenance,
    TranscriptSegment,
)
from roughcut.domain.workflow import canonical_sha256_v1

pytestmark = pytest.mark.skipif(
    os.name != "nt",
    reason="W8 requires native Windows NTFS, Win32 Job Object, and CreateProcessW semantics",
)


def _make_50p_av(
    path: Path,
    *,
    color: str,
    frequency: int,
    duration: float = 4.0,
) -> None:
    run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s=320x180:r=50:d={duration}",
        "-f",
        "lavfi",
        "-i",
        f"sine=f={frequency}:r=48000:d={duration}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-fps_mode",
        "cfr",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-ar",
        "48000",
        "-shortest",
        str(path),
    )


def _write_transcript(project_path: Path, source_id: str, duration_ticks: int) -> TimedTranscript:
    transcript_id = f"tr_{source_id}"
    transcript = TimedTranscript(
        schema_version=1,
        transcript_version_id=transcript_id,
        source_id=source_id,
        parent_version_id=None,
        provenance=TranscriptProvenance(
            backend="w8-fixture",
            package_version="fixture",
            models={},
            parameters={},
            raw_result_path=f"raw-asr/{source_id}/fixture.json",
            started_at="fixture",
            completed_at="fixture",
            exit_status=0,
        ),
        language="zh-CN",
        segments=(
            TranscriptSegment(
                segment_id="seg_1",
                start_ticks=60_600,
                end_ticks=252_600,
                original_text="主机位测试语句。",
                corrected_text=None,
                local_speaker_id=None,
                person_id=None,
                confidence=None,
                fine_units=(),
                editorial_mark="unmarked",
            ),
        ),
    )
    assert duration_ticks > 252_600
    target = project_path / "transcripts" / source_id / f"{transcript_id}.json"
    write_new_json(target, transcript.to_dict())
    return transcript


def _seed_multicam_25p_50p_project(
    root: Path,
    *,
    main_media: Path,
    aux_media: Path,
) -> tuple[Path, str, str, str]:
    project_path = root / "工程 W8"
    project = create_project(project_path, "W8 中文多机位", frame_rate=25)
    project = add_source(
        project_path, main_media, ImportMode.LINKED, expected_revision=project.revision
    )
    project = add_source(
        project_path, aux_media, ImportMode.LINKED, expected_revision=project.revision
    )
    main_source, aux_source = project.sources
    transcript = _write_transcript(
        project_path, main_source.source_id, main_source.probe.duration_ticks
    )
    project = replace(
        project,
        revision=project.revision + 1,
        settings={**project.settings, "width": 320, "height": 180},
        active_transcript_versions={
            main_source.source_id: transcript.transcript_version_id,
        },
    )
    ProjectStore(project_path).save(project, expected_revision=project.revision - 1)
    run_id = "wfr_w8_mc"
    started = workflow_start(project_path, run_id, [main_source.source_id])
    scope_basis = started.status["confirmation_bases"]["scope"]["basis"]
    scoped = workflow_action(
        project_path,
        run_id,
        "act_w8_scope",
        "approve_scope",
        {
            "schema_version": 1,
            "confirmation_basis": scope_basis,
            "source_authorizations": [
                {
                    "source_id": main_source.source_id,
                    "transcribe": False,
                    "speaker_diarization": False,
                }
            ],
            "multicam_setup": {
                "schema_version": 1,
                "main_camera": {
                    "camera_id": "main",
                    "ordered_source_ids": [main_source.source_id],
                },
                "auxiliary_cameras": [
                    {
                        "camera_id": "aux_1",
                        "ordered_source_ids": [aux_source.source_id],
                    }
                ],
                "source_pairs": [
                    {
                        "main_source_id": main_source.source_id,
                        "auxiliary_source_id": aux_source.source_id,
                    }
                ],
            },
        },
    )
    workflow_action(
        project_path,
        run_id,
        "act_w8_brief",
        "confirm_brief",
        {
            "schema_version": 1,
            "confirmation_basis": scoped.status["confirmation_bases"]["brief"]["basis"],
            "theme": "W8 Windows 多机位验证",
            "target_duration_ticks": 192_000,
            "focus": ["同步"],
            "allow_reorder": False,
            "speaker_resolution_waivers": [],
        },
    )
    outline = workflow_action(
        project_path,
        run_id,
        "act_w8_outline",
        "submit_outline",
        {
            "schema_version": 1,
            "title": "W8 大纲",
            "opening": "开场",
            "sections": [
                {
                    "section_id": "sec_1",
                    "title": "主段",
                    "summary": "同步验证",
                    "target_duration_ticks": 192_000,
                }
            ],
            "ending": "结尾",
            "required_content_coverage": [],
            "narration_status": "none",
        },
    )
    workflow_action(
        project_path,
        run_id,
        "act_w8_outline_ok",
        "approve_outline",
        {
            "schema_version": 1,
            "outline_ref": outline.status["presented_subjects"]["outline_ref"],
        },
    )
    status_after_outline = workflow_status(project_path, run_id)
    brief_ref = status_after_outline["workflow_run"]["artifact_refs"]["brief"]
    assert isinstance(brief_ref, dict)
    stored_brief = EditBrief.from_dict(
        json.loads(
            (project_path / "briefs" / f"{brief_ref['artifact_id']}.json").read_text(
                encoding="utf-8"
            )
        )
    )
    bindings = (
        SourceTranscriptBinding(main_source.source_id, transcript.transcript_version_id),
    )
    context_hash = calculate_agent_context_hash(
        project_path,
        project=ProjectStore(project_path).load(),
        bindings=bindings,
        brief=stored_brief,
    )
    draft = workflow_action(
        project_path,
        run_id,
        "act_w8_draft",
        "submit_draft",
        {
            "schema_version": 1,
            "parent_draft_ref": None,
            "display_title": "W8 初稿",
            "source_bindings": [binding.to_dict() for binding in bindings],
            "brief_ref": brief_ref,
            "context_hash": context_hash,
            "blocks": [
                {
                    "block_id": "blk_1",
                    "kind": "source_excerpt",
                    "refs": [
                        {
                            "source_id": main_source.source_id,
                            "transcript_version_id": transcript.transcript_version_id,
                            "segment_id": "seg_1",
                            "start_ticks": 60_600,
                            "end_ticks": 252_600,
                        }
                    ],
                    "canonical_text": "主机位测试语句。",
                }
            ],
            "scoped_mutable_block_ids": [],
        },
    )
    draft_ref = draft.receipt.mutation
    assert draft_ref is not None
    approved = workflow_action(
        project_path,
        run_id,
        "act_w8_draft_ok",
        "approve_draft",
        {
            "schema_version": 1,
            "content_draft_ref": {
                "artifact_id": draft_ref.artifact_id,
                "schema_version": draft_ref.schema_version,
                "content_hash": draft_ref.content_hash,
            },
        },
    )
    proposal_ref = approved.workflow_run.artifact_refs["proposal"]
    assert proposal_ref is not None
    return project_path, run_id, main_source.source_id, aux_source.source_id


def test_w8_windows_media_operation_store_concurrent_read_and_replace(
    tmp_path: Path,
) -> None:
    """Two real Windows processes read status while writer publishes transitions."""
    project_root = tmp_path / "W8 并发"
    project = create_project(project_root, "W8 NTFS 并发", frame_rate=25)
    store = MediaOperationStore(project_root, project.project_id)
    operation_id = "op_00000000000040008000000000000801"
    pending = MediaOperationRecord(
        operation_id=operation_id,
        scope=store.scope,
        operation_type="align_multicam",
        request_hash="a" * 64,
        input_hash="b" * 64,
        status="pending",
        phase_message_code="alignment_preparing",
        created_at="2026-12-10T00:00:00.000000Z",
        started_at=None,
        updated_at="2026-12-10T00:00:00.000000Z",
        finished_at=None,
        result_ref=None,
        error=None,
        schema_version=2,
    )
    with store.writer(operation_id, create=True) as acquired:
        assert acquired
        store.write_locked(pending)

        stop_file = tmp_path / "stop_reader.flag"
        reader_script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from roughcut.application.media_operations import media_operation_status\n"
            "root, op_id, stop = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])\n"
            "reads, statuses, errors = 0, set(), []\n"
            "while not stop.exists():\n"
            "    try:\n"
            "        rec = media_operation_status(root, op_id)\n"
            "        reads += 1\n"
            "        statuses.add(rec.status)\n"
            "    except Exception as exc:\n"
            "        errors.append(f'{type(exc).__name__}:{exc}')\n"
            "        if len(errors) >= 5:\n"
            "            break\n"
            "print(json.dumps({'reads': reads, 'statuses': sorted(statuses), 'errors': errors}))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
        reader = subprocess.Popen(
            [sys.executable, "-c", reader_script, str(project_root), operation_id, str(stop_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            time.sleep(0.08)
            phases = (
                "alignment_preparing",
                "alignment_decoding_main",
                "alignment_processing_auxiliary",
                "alignment_revalidating_basis",
                "alignment_publishing",
            )
            current = replace(
                pending,
                status="running",
                started_at="2026-12-10T00:00:01.000000Z",
                updated_at="2026-12-10T00:00:01.000000Z",
            )
            for idx in range(120):
                phase_index = min(idx // 24, len(phases) - 1)
                minute, second = divmod(idx + 1, 60)
                current = replace(
                    current,
                    phase_message_code=phases[phase_index],
                    updated_at=f"2026-12-10T00:{minute:02d}:{second:02d}.{idx:06d}Z",
                )
                store.write_locked(current)
            succeeded = replace(
                current,
                status="succeeded",
                phase_message_code="alignment_succeeded",
                updated_at="2026-12-10T00:05:00.000000Z",
                finished_at="2026-12-10T00:05:00.000000Z",
                result_ref=AlignmentOperationResult(
                    alignment_id="aln_w8_race",
                    schema_version=1,
                    content_hash="c" * 64,
                ),
            )
            store.write_locked(succeeded)
            time.sleep(0.05)
            stop_file.write_text("done", encoding="ascii")
            stdout, stderr = reader.communicate(timeout=20)
        finally:
            if reader.poll() is None:
                reader.kill()
                reader.wait(timeout=5)

    assert reader.returncode == 0, stderr
    report = json.loads(stdout)
    assert report["errors"] == [], report
    assert report["reads"] > 0
    assert media_operation_status(project_root, operation_id).status == "succeeded"


def test_w8_windows_parallel_chunked_240_slot_long_path_and_subframe_pts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows CreateProcessW >32767-char plan renders via split V/A chunks cleanly."""
    ffmpeg, ffprobe = tool_paths()
    long_dir = tmp_path / ("长路径测试_" + "a" * 70)
    long_dir.mkdir()
    src_mp4 = long_dir / ("副机位_50p_" + "b" * 40 + ".mp4")
    _make_50p_av(src_mp4, color="blue", frequency=440, duration=4.0)

    # 240 slots with alternating 86ms/74ms audio and exact 4-frame (80ms) 50p video
    # so single-pass cmdline exceeds Win32 CreateProcessW 32,767-char ceiling AND
    # exercises mismatched chunk video/audio durations.
    slots: list[dict[str, object]] = []
    frame_cursor = 0
    sample_cursor = 0
    for idx in range(240):
        frames = 4
        samples = 4_128 if idx % 2 == 0 else 3_552
        is_gap = idx % 20 == 19
        src_start = (idx % 20) * 12_000
        slots.append(
            {
                "slot_id": f"slot_{idx:06d}",
                "classification": "missing" if is_gap else "mapped",
                "auxiliary_ref": None
                if is_gap
                else {
                    "source_id": "src_aux",
                    "source_start_ticks": src_start,
                    "source_end_ticks": src_start + 12_000,
                },
                "video_frame_start": frame_cursor,
                "video_frame_end": frame_cursor + frames,
                "video_frame_quota": frames,
                "audio_sample_start": sample_cursor,
                "audio_sample_end": sample_cursor + samples,
                "audio_sample_quota": samples,
            }
        )
        frame_cursor += frames
        sample_cursor += samples

    source = SimpleNamespace(
        probe=SimpleNamespace(video_codec="h264", audio_codec="aac", rotation_degrees=0)
    )
    settings = {
        "width": 320,
        "height": 180,
        "frame_rate": {"numerator": 50, "denominator": 1},
        "audio_sample_rate": 48_000,
    }
    staging = tmp_path / "staging"
    staging.mkdir()
    output_mp4 = staging / "camera_aux_1.mp4"
    single_cmd = mp_adapter._build_command(
        slots,
        source_paths={"src_aux": src_mp4},
        sources={"src_aux": source},  # type: ignore[dict-item]
        output_path=output_mp4,
        settings=settings,
        ffmpeg=ToolResolution(str(ffmpeg), str(ffmpeg), "ffmpeg"),
        total_frames=frame_cursor,
        total_samples=sample_cursor,
        filter_script=staging / ".camera_aux_1.mp4.filter.txt",
    )
    assert len(subprocess.list2cmdline(single_cmd)) > 32_767

    mp_adapter.render_parallel_camera(
        {"slots": slots},
        source_paths={"src_aux": src_mp4},
        sources={"src_aux": source},  # type: ignore[dict-item]
        output_path=output_mp4,
        settings=settings,
        ffmpeg=ToolResolution(str(ffmpeg), str(ffmpeg), "ffmpeg"),
    )
    verification = mp_adapter.verify_parallel_camera(
        {"slots": slots},
        output_path=output_mp4,
        settings=settings,
        ffmpeg=ToolResolution(str(ffmpeg), str(ffmpeg), "ffmpeg"),
        ffprobe=ToolResolution(str(ffprobe), str(ffprobe), "ffprobe"),
    )
    assert verification.accepted is True
    assert verification.frame_count == frame_cursor == 960
    assert sorted(p.name for p in staging.iterdir()) == ["camera_aux_1.mp4"]

    # Also verify a 1-frame final chunk boundary directly on native Windows FFmpeg.
    tail_slots = [
        {
            "slot_id": "slot_tail_0",
            "classification": "mapped",
            "auxiliary_ref": {
                "source_id": "src_aux",
                "source_start_ticks": 0,
                "source_end_ticks": 16_800,
            },
            "video_frame_start": 0,
            "video_frame_end": 7,
            "video_frame_quota": 7,
            "audio_sample_start": 0,
            "audio_sample_end": 6_912,
            "audio_sample_quota": 6_912,
        },
        {
            "slot_id": "slot_tail_1",
            "classification": "mapped",
            "auxiliary_ref": {
                "source_id": "src_aux",
                "source_start_ticks": 24_000,
                "source_end_ticks": 26_400,
            },
            "video_frame_start": 7,
            "video_frame_end": 8,
            "video_frame_quota": 1,
            "audio_sample_start": 6_912,
            "audio_sample_end": 7_680,
            "audio_sample_quota": 768,
        },
    ]
    tail_out = staging / "camera_aux_tail_1f.mp4"
    with monkeypatch.context() as mp:
        mp.setattr(
            mp_adapter,
            "_needs_chunked_render",
            lambda _cmd, *, max_cmdline_chars: True,
        )
        mp.setattr(
            mp_adapter,
            "_partition_slots_for_command_limit",
            lambda chunk_slots, **_kwargs: [[chunk_slots[0]], [chunk_slots[1]]],
        )
        mp_adapter.render_parallel_camera(
            {"slots": tail_slots},
            source_paths={"src_aux": src_mp4},
            sources={"src_aux": source},  # type: ignore[dict-item]
            output_path=tail_out,
            settings=settings,
            ffmpeg=ToolResolution(str(ffmpeg), str(ffmpeg), "ffmpeg"),
        )
    tail_check = mp_adapter.verify_parallel_camera(
        {"slots": tail_slots},
        output_path=tail_out,
        settings=settings,
        ffmpeg=ToolResolution(str(ffmpeg), str(ffmpeg), "ffmpeg"),
        ffprobe=ToolResolution(str(ffprobe), str(ffprobe), "ffprobe"),
    )
    assert tail_check.accepted is True
    assert tail_check.frame_count == 8


def test_w8_windows_multicam_continuation_fcp7_and_parallel_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native Windows mainline: adopt -> continuation -> alignment_read -> FCP7 + parallel MP4."""
    runtime = build_persistent_runtime(tmp_path / "rt")
    monkeypatch.setenv("ROUGHCUT_RUNTIME_BINDING", str(runtime))
    media_dir = tmp_path / "素材 中文"
    media_dir.mkdir()
    main_mp4 = media_dir / "主机位 50p.mp4"
    aux_mp4 = media_dir / "副机位 50p.mp4"
    _make_50p_av(main_mp4, color="navy", frequency=440, duration=4.0)
    _make_50p_av(aux_mp4, color="darkgreen", frequency=440, duration=4.0)
    project_path, run_id, main_id, aux_id = _seed_multicam_25p_50p_project(
        tmp_path, main_media=main_mp4, aux_media=aux_mp4
    )

    # Publish a deterministic schema-1 v5 alignment artifact through the continuation seam
    # (independent of whether optional managed audalign is installed on a clean CI runner).
    def stub_align(
        root: Path,
        *,
        operation_id: str,
        alignment_id: str,
        expected_revision: int,
        main_camera: dict[str, object],
        auxiliary_cameras: list[dict[str, object]],
        main_audio_stable: bool,
        max_temporary_disk_bytes: int,
        max_analysis_memory_bytes: int,
        max_runtime_seconds: int,
    ) -> AlignmentOutcome:
        del expected_revision, main_camera, auxiliary_cameras, main_audio_stable
        del max_temporary_disk_bytes, max_analysis_memory_bytes, max_runtime_seconds
        proj = ProjectStore(root).load()
        m_src, a_src = proj.sources[0], proj.sources[1]
        wf_run = WorkflowStore(root).read_run(run_id)
        cont = wf_run.multicam_alignment_continuation
        assert cont is not None and cont.request_hash is not None
        store = MediaOperationStore(root, proj.project_id)
        offset_ticks = 24_000  # aux starts 0.2s earlier -> main_tick = aux_tick - 24_000
        mapped_end = min(m_src.probe.duration_ticks, a_src.probe.duration_ticks - offset_ticks)
        profile = AlignmentVerificationProfile(
            name=AUDALIGN_CORRELATION_PROFILE_NAME,
            version=AUDALIGN_TWO_STAGE_PROFILE_VERSION,
        )
        mapped_evidence = {
            **alignments_module._overlap_evidence(
                "fixed_offset_verified",
                records=[
                    {
                        "percentage": pct,
                        "main_start_ticks": st,
                        "auxiliary_start_ticks": st + offset_ticks,
                        "auxiliary_end_ticks": st + offset_ticks + AUDALIGN_OVERLAP_PROBE_TICKS,
                        "native_offset_seconds": "0",
                        "derived_b_ticks": -offset_ticks,
                    }
                    for pct, st in ((20, 12_000), (50, 132_000), (80, 252_000))
                ],
                offsets=[-offset_ticks, -offset_ticks, -offset_ticks],
            ),
            "verification_profile": profile.to_dict(),
        }
        unmapped_evidence = {
            **alignments_module._overlap_evidence("no_candidate"),
            "verification_profile": profile.to_dict(),
        }
        main_fp = AlignmentSourceFingerprint(
            m_src.fingerprint.size,
            m_src.fingerprint.mtime_ns,
            m_src.fingerprint.sha256_head_tail,
        )
        aux_fp = AlignmentSourceFingerprint(
            a_src.fingerprint.size,
            a_src.fingerprint.mtime_ns,
            a_src.fingerprint.sha256_head_tail,
        )
        artifact = MulticamAlignmentArtifact(
            schema_version=1,
            alignment_id=alignment_id,
            project_id=proj.project_id,
            producer_operation_id=operation_id,
            created_at="2026-12-10T00:00:00.000000Z",
            request_hash=cont.request_hash,
            input_hash="d" * 64,
            algorithm=AlignmentAlgorithm(
                name=AUDALIGN_CORRELATION_ALGORITHM_NAME,
                version=AUDALIGN_TWO_STAGE_ALGORITHM_VERSION,
                upstream_commit=AUDALIGN_CORRELATION_UPSTREAM_COMMIT,
                accuracy=None,
                num_processors=None,
                mapping_model="fixed_offset_equal_speed",
                ticks_per_second=120_000,
                verification_profile=profile,
            ),
            main_camera=AlignmentCameraGroup("main", (main_id,)),
            auxiliary_cameras=(
                AlignmentCamera(
                    camera_id="aux_1",
                    ordered_source_ids=(aux_id,),
                    status="partial",
                    mapped_ticks=mapped_end,
                    missing_ticks=0,
                    uncertain_ticks=m_src.probe.duration_ticks - mapped_end,
                    conflict_ticks=0,
                    errors=(),
                ),
            ),
            source_basis=(
                AlignmentSourceBasis("aux_1", aux_id, aux_fp, a_src.probe.duration_ticks),
                AlignmentSourceBasis("main", main_id, main_fp, m_src.probe.duration_ticks),
            ),
            intervals=(
                AlignmentInterval(
                    interval_id="ali_w8_map",
                    auxiliary_camera_id="aux_1",
                    classification="mapped",
                    main={"source_id": main_id, "start_ticks": 0, "end_ticks": mapped_end},
                    auxiliary={
                        "source_id": aux_id,
                        "start_ticks": offset_ticks,
                        "end_ticks": mapped_end + offset_ticks,
                    },
                    evidence=mapped_evidence,
                ),
                AlignmentInterval(
                    interval_id="ali_w8_unc",
                    auxiliary_camera_id="aux_1",
                    classification="uncertain",
                    main={
                        "source_id": main_id,
                        "start_ticks": mapped_end,
                        "end_ticks": m_src.probe.duration_ticks,
                    },
                    auxiliary=None,
                    evidence=unmapped_evidence,
                ),
            ),
            summary=AlignmentSummary(
                total_main_ticks=m_src.probe.duration_ticks,
                camera_count=1,
                mapped_ticks=mapped_end,
                missing_ticks=0,
                uncertain_ticks=m_src.probe.duration_ticks - mapped_end,
                conflict_ticks=0,
            ),
        )
        AlignmentStore(root).publish(alignment_id, artifact)
        record = MediaOperationRecord(
            operation_id=operation_id,
            scope=store.scope,
            operation_type="align_multicam",
            request_hash=cont.request_hash,
            input_hash="d" * 64,
            status="succeeded",
            phase_message_code="alignment_succeeded",
            created_at="2026-12-10T00:00:00.000000Z",
            started_at="2026-12-10T00:00:00.000000Z",
            updated_at="2026-12-10T00:00:01.000000Z",
            finished_at="2026-12-10T00:00:01.000000Z",
            result_ref=AlignmentOperationResult(
                alignment_id=alignment_id,
                schema_version=1,
                content_hash=canonical_sha256_v1(artifact.to_dict()),
            ),
            error=None,
            schema_version=2,
        )
        with store.writer(operation_id, create=True) as acquired:
            assert acquired
            store.write_locked(record)
        return AlignmentOutcome(record, artifact, False)

    monkeypatch.setattr(continuation_module, "run_align_multicam", stub_align)
    status_before = workflow_status(project_path, run_id)
    proposal_ref = status_before["workflow_run"]["artifact_refs"]["proposal"]
    adopted = workflow_action(
        project_path,
        run_id,
        "act_w8_adopt",
        "adopt_roughcut",
        {"schema_version": 1, "proposal_ref": proposal_ref},
    )
    mc_status = adopted.status["multicam_alignment"]
    assert mc_status["status"] == "partial"
    alignment_ref = mc_status["alignment_ref"]
    assert alignment_ref is not None

    # Read back coverage via alignment_read
    decision_id = adopted.workflow_run.artifact_refs["decision"].artifact_id  # type: ignore[union-attr]
    read_state = read_alignment(
        project_path,
        alignment_ref["alignment_id"],
        edit_version_id=decision_id,
    )
    assert read_state.alignment_ref == alignment_ref
    assert read_state.decision_coverage is not None
    assert read_state.decision_coverage["auxiliary_cameras"][0]["empty_track"] is False

    # Export synced 25p x 50p FCP7 XML for Premiere Pro
    export_xml = tmp_path / "export_w8_synced.xml"
    current_rev = ProjectStore(project_path).load().revision
    nle = approve_nle_export(
        project_path,
        run_id=run_id,
        action_id="act_w8_nle",
        edit_version_id=decision_id,
        expected_revision=current_rev,
        route="fcp7_xml",
        destination=export_xml,
        alignment_artifact_id=alignment_ref["alignment_id"],
    )
    assert nle.receipt.alignment_artifact_id == alignment_ref["alignment_id"]
    xml_root = ET.fromstring(export_xml.read_bytes())
    assert xml_root.tag == "xmeml"
    assert len(xml_root.findall("./sequence/media/video/track")) == 2
    assert len(xml_root.findall("./sequence/media/audio/track")) == 4

    # Prepare + start Windows parallel MP4 render via real FFmpeg
    prepared = prepare_multicam_parallel_render(
        project_path,
        edit_version_id=decision_id,
        alignment_ref=alignment_ref,
        auxiliary_camera_ids=["aux_1"],
        expected_revision=current_rev,
    )
    parallel_op_id = "op_00000000000040008000000000000802"
    rendered = start_multicam_parallel_render(
        project_path,
        operation_id=parallel_op_id,
        prepare_ref=prepared.prepare_ref,
    )
    assert rendered.record.status == "succeeded"
    assert rendered.result is not None
    out_mp4 = (
        project_path
        / "renders"
        / "multicam"
        / rendered.result["parallel_render_id"]
        / "camera_aux_1.mp4"
    )
    assert out_mp4.is_file() and out_mp4.stat().st_size > 0


def _build_managed_audalign_runtime(root: Path, audalign_py: Path) -> Path:
    """Publish a self-contained schema-2 RuntimeBinding for any clean Windows runner."""
    base_path = build_persistent_runtime(root / "base")
    base_binding = RuntimeBinding.from_dict(
        json.loads(base_path.read_text(encoding="utf-8"))
    )
    resolved_py = audalign_py.resolve()
    venv_root = resolved_py.parent.parent
    platform_name = current_platform()
    catalog_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "roughcut"
        / "component_catalog"
        / "audalign"
    )
    lock_file = catalog_dir / "audalign-windows-x64-py311.lock"
    license_file = catalog_dir / "audalign-licenses-windows-x64-py311.json"
    manifest_file = catalog_dir / "audalign-windows-x64-py311-artifacts.json"
    versions = audalign_distribution_versions_for(platform_name)
    alignment_python = RuntimeAlignmentPython(
        source_type="managed",
        ownership="roughcut_managed",
        interpreter=str(resolved_py),
        python_version="3.11",
        distributions=tuple(
            {"name": name, "version": versions[name]}
            for name in audalign_distributions_for(platform_name)
        ),
        dependency_lock_receipt={
            "algorithm": "sha256",
            "value": hashlib.sha256(lock_file.read_bytes()).hexdigest(),
        },
        license_notice_receipt={
            "algorithm": "sha256",
            "value": hashlib.sha256(license_file.read_bytes()).hexdigest(),
        },
        component_manifest_receipt={
            "algorithm": "sha256",
            "value": hashlib.sha256(manifest_file.read_bytes()).hexdigest(),
        },
        provider=AUDALIGN_PROVIDER,
        provider_version=AUDALIGN_VERSION,
        upstream_commit=AUDALIGN_UPSTREAM_COMMIT,
    )
    binding = replace(
        base_binding,
        schema_version=2,
        evidence=replace(base_binding.evidence, managed_root=str(venv_root)),
        alignment_python=alignment_python,
    )
    publish_runtime_binding(base_path, binding)
    return base_path


def test_w8_windows_real_managed_audalign_and_openblas_job_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real Windows managed Audalign 1.3.1 + Win64 Job BLAS commit-charge gate."""
    audalign_py = os.environ.get("ROUGHCUT_TEST_AUDALIGN_PYTHON")
    if not audalign_py:
        if (
            os.environ.get("ROUGHCUT_W8_REQUIRE_AUDALIGN") == "1"
            or os.environ.get("CI", "").lower() == "true"
        ):
            pytest.fail(
                "W8 CI requires ROUGHCUT_TEST_AUDALIGN_PYTHON pointing at the hash-locked "
                "Audalign 1.3.1 interpreter"
            )
        pytest.skip("set ROUGHCUT_TEST_AUDALIGN_PYTHON for real managed Audalign W8 gate")
    binding_path = _build_managed_audalign_runtime(tmp_path / "rt_aud", Path(audalign_py))
    monkeypatch.setenv("ROUGHCUT_RUNTIME_BINDING", str(binding_path))
    from roughcut.adapters import child_budget as cb_module
    from roughcut.adapters.child_budget import run_bounded_child

    # 1) Verify single-thread BLAS keeps Win64 Job commit charge well under 128 MiB.
    peak_holder: list[int] = []
    real_job = _WindowsJob

    class _RecordingJob(real_job):
        def verify_empty(self) -> None:
            peak_holder.append(self.peak_job_memory_used())
            super().verify_empty()

    budget = ChildBudget(alignments_module._Deadline(30), 512 * 1024 * 1024)
    saved = cb_module._WindowsJob
    cb_module._WindowsJob = _RecordingJob  # type: ignore[misc]
    try:
        completed = run_bounded_child(
            [audalign_py, "-I", "-c", "import numpy as np; print(np.__version__)"],
            budget=budget,
        )
    finally:
        cb_module._WindowsJob = saved  # type: ignore[misc]
    assert completed.returncode == 0
    assert peak_holder and peak_holder[0] < 128 * 1024 * 1024, peak_holder

    # 2) Real end-to-end managed Audalign 1.3.1 v5 alignment through adopt_roughcut -> FCP7 XML
    #    using WPC's live persistent runtime binding (zero mocks).
    synth = (
        "import sys, wave, numpy as np; from pathlib import Path; "
        "out = Path(sys.argv[1]); sr = 48000; rng = np.random.default_rng(8808); "
        "y = np.zeros(22 * sr, dtype=np.float64); p = int(0.2 * sr)\n"
        "while p < 21 * sr:\n"
        "  p += int(rng.uniform(0.06, 0.30) * sr)\n"
        "  if p >= 21 * sr: break\n"
        "  m = min(21 * sr - p, int(rng.uniform(0.12, 0.32) * sr))\n"
        "  tt = np.arange(m) / sr; f0 = rng.uniform(120, 200); ph = 2 * np.pi * f0 * tt\n"
        "  s = sum((1.0 / h**0.7) * np.sin(h * ph + rng.uniform(0, 6.28)) for h in range(1, 12))\n"
        "  s += rng.normal(0, 0.25, m); y[p:p+m] += s * (np.hanning(m) ** 0.6); p += m\n"
        "y = y / (np.max(np.abs(y)) + 1e-9) * 0.7\n"
        "def wr(path, arr):\n"
        "  pcm = np.clip(arr * 32767.0, -32768, 32767).astype(np.int16)\n"
        "  with wave.open(str(path), 'wb') as wf:\n"
        "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr); wf.writeframes(pcm.tobytes())\n"
        "wr(out / 'm.wav', y[int(1.5*sr):int(13.5*sr)])\n"
        "wr(out / 'a.wav', y[int((1.5-0.42)*sr):int((13.5-0.42)*sr)])\n"
    )
    media_dir = tmp_path / "real_media"
    media_dir.mkdir()
    subprocess.run([audalign_py, "-I", "-c", synth, str(media_dir)], check=True)
    main_mp4 = media_dir / "真机主轨 50p.mp4"
    aux_mp4 = media_dir / "真机副轨 50p.mp4"
    for wav_name, mp4_out, col in (("m.wav", main_mp4, "navy"), ("a.wav", aux_mp4, "darkgreen")):
        run_ffmpeg(
            "-f", "lavfi", "-i", f"color=c={col}:s=320x180:r=50:d=12",
            "-i", str(media_dir / wav_name),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-fps_mode", "cfr",
            "-c:a", "aac", "-ac", "2", "-ar", "48000", "-shortest",
            str(mp4_out),
        )
    project_path, run_id, _main_id, _aux_id = _seed_multicam_25p_50p_project(
        tmp_path / "real_proj", main_media=main_mp4, aux_media=aux_mp4
    )
    proposal_ref = workflow_status(project_path, run_id)["workflow_run"]["artifact_refs"][
        "proposal"
    ]
    adopted = workflow_action(
        project_path,
        run_id,
        "act_w8_real_adopt",
        "adopt_roughcut",
        {"schema_version": 1, "proposal_ref": proposal_ref},
    )
    mc_status = adopted.status["multicam_alignment"]
    assert mc_status["status"] in {"succeeded", "partial"}, mc_status
    alignment_ref = mc_status["alignment_ref"]
    assert alignment_ref is not None
    decision_id = adopted.workflow_run.artifact_refs["decision"].artifact_id  # type: ignore[union-attr]
    read_state = read_alignment(
        project_path,
        alignment_ref["alignment_id"],
        edit_version_id=decision_id,
    )
    assert read_state.alignment_ref == alignment_ref
    assert read_state.decision_coverage is not None
    assert read_state.decision_coverage["auxiliary_cameras"][0]["empty_track"] is False
    export_xml = tmp_path / "real_w8_synced.xml"
    current_rev = ProjectStore(project_path).load().revision
    approve_nle_export(
        project_path,
        run_id=run_id,
        action_id="act_w8_real_nle",
        edit_version_id=decision_id,
        expected_revision=current_rev,
        route="fcp7_xml",
        destination=export_xml,
        alignment_artifact_id=alignment_ref["alignment_id"],
    )
    xml_root = ET.fromstring(export_xml.read_bytes())
    assert xml_root.tag == "xmeml"
    assert len(xml_root.findall("./sequence/media/video/track")) == 2
    assert len(xml_root.findall("./sequence/media/audio/track")) == 4
