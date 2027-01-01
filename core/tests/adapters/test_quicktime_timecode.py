from __future__ import annotations

import struct
from pathlib import Path

import pytest

from roughcut.adapters.quicktime_timecode import read_quicktime_source_origin
from roughcut.domain.nle_handoff import NleHandoffError
from roughcut.domain.time import TICKS_PER_SECOND, RationalRate


def atom(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", len(body) + 8, kind) + body


def local_dinf(kind: bytes = b"url ") -> bytes:
    return atom(b"dinf", atom(b"dref", struct.pack(">II", 0, 1) + atom(kind, struct.pack(">I", 1))))


def media_track(handler: bytes = b"vide", sample: bytes = b"avc1") -> bytes:
    padding = 70 if handler == b"vide" else 20 if handler == b"soun" else 0
    description = atom(sample, bytes(6) + b"\x00\x01" + bytes(padding))
    stsd = atom(b"stsd", struct.pack(">II", 0, 1) + description)
    return atom(
        b"trak",
        atom(
            b"mdia",
            atom(b"hdlr", bytes(8) + handler) + atom(b"minf", local_dinf() + atom(b"stbl", stsd)),
        ),
    )


def timecode_movie(
    *,
    counter: int = 2_297_222,
    rate: int = 50,
    co64: bool = False,
    edit_time: int = 0,
    duplicate: bool = False,
    audio_only: bool = False,
) -> bytes:
    """Synthetic standard tmcd metadata and a four-byte media sample; no video."""
    ftyp = atom(b"ftyp", b"isom\x00\x00\x00\x00isom")
    sample_offset = len(ftyp) + 8
    mdat = atom(b"mdat", struct.pack(">i", counter))
    description = atom(
        b"tmcd", bytes(6) + struct.pack(">HIIIIB", 1, 0, 2, rate * 1000, 1000, rate) + bytes(3)
    )
    table = atom(b"stsd", struct.pack(">II", 0, 1) + description)
    table += atom(b"stts", struct.pack(">IIII", 0, 1, 1, 5_000_000))
    table += atom(b"stsc", struct.pack(">IIIII", 0, 1, 1, 1, 1))
    table += atom(b"stsz", struct.pack(">III", 0, 4, 1))
    table += atom(
        b"co64" if co64 else b"stco",
        struct.pack(">II", 0, 1) + sample_offset.to_bytes(8 if co64 else 4, "big"),
    )
    handler = atom(b"hdlr", struct.pack(">II4s", 0, 0, b"tmcd"))
    media = atom(b"mdia", handler + atom(b"minf", local_dinf() + atom(b"stbl", table)))
    edits = atom(b"edts", atom(b"elst", struct.pack(">IIIiI", 0, 1, 100, edit_time, 0x10000)))
    track = atom(b"trak", edits + media)
    av = media_track(b"soun", b"mp4a") if audio_only else media_track()
    return ftyp + mdat + atom(b"moov", av + track + (track if duplicate else b""))


@pytest.mark.parametrize("co64", [False, True])
def test_standard_50fps_timecode_origin_is_exact(tmp_path: Path, co64: bool) -> None:
    path = tmp_path / "arbitrary-name.mp4"
    path.write_bytes(timecode_movie(co64=co64))
    before = path.read_bytes()
    assert read_quicktime_source_origin(path, RationalRate(50, 1)) == 5_513_332_800
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "payload",
    [
        atom(b"moov", media_track()),
        atom(b"moov", media_track() + media_track(b"meta", b"rtmd")),
    ],
    ids=["no-timecode-track", "private-rtmd-only"],
)
def test_absent_standard_timecode_is_zero(tmp_path: Path, payload: bytes) -> None:
    path = tmp_path / "source.mov"
    path.write_bytes(payload)
    assert read_quicktime_source_origin(path, RationalRate(50, 1)) == 0


@pytest.mark.parametrize(
    "payload",
    [
        timecode_movie(counter=-1),
        timecode_movie(edit_time=1),
        timecode_movie(duplicate=True),
        timecode_movie()[:-1],
        timecode_movie().replace(
            struct.pack(">IIIII", 0, 1, 1, 1, 1), struct.pack(">IIIII", 0, 1, 1, 2, 1)
        ),
        timecode_movie().replace(
            b"tmcd\x00\x00\x00\x00\x00\x00\x00\x01", b"tmcd\x00\x00\x00\x00\x00\x00\x00\x02"
        ),
    ],
    ids=[
        "negative-counter",
        "shifted-edit",
        "duplicate-timecode-track",
        "truncated-movie",
        "multiple-samples-per-chunk",
        "external-sample-reference",
    ],
)
def test_invalid_or_ambiguous_timecode_fails_closed(tmp_path: Path, payload: bytes) -> None:
    path = tmp_path / "source.mp4"
    path.write_bytes(payload)
    with pytest.raises(NleHandoffError) as failure:
        read_quicktime_source_origin(path, RationalRate(50, 1))
    assert failure.value.code == "nle_export_source_timecode_unsupported"


def test_timecode_rate_mismatch_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "source.mov"
    path.write_bytes(timecode_movie())
    with pytest.raises(NleHandoffError, match="rate differs"):
        read_quicktime_source_origin(path, RationalRate(25, 1))


def test_25fps_timecode_has_no_filename_dependency(tmp_path: Path) -> None:
    path = tmp_path / "unrelated.bin"
    path.write_bytes(timecode_movie(counter=25, rate=25))
    assert read_quicktime_source_origin(path, RationalRate(25, 1)) == TICKS_PER_SECOND


@pytest.mark.parametrize(
    "payload",
    [
        atom(b"ftyp", b"isom")
        + atom(b"moov", atom(b"trak", atom(b"mdia", atom(b"hdlr", bytes(4_000_001))))),
        atom(b"ftyp", b"isom") + atom(b"free", b"") * 10_001,
        timecode_movie().replace(struct.pack(">III", 0, 4, 1), struct.pack(">III", 0, 4, 2)),
        timecode_movie().replace(
            struct.pack(">IIII", 0, 1, 1, 5_000_000), struct.pack(">IIII", 0, 1, 2, 5_000_000)
        ),
    ],
    ids=[
        "metadata-read-limit",
        "atom-count-limit",
        "multiple-sample-sizes",
        "multiple-sample-times",
    ],
)
def test_excessive_metadata_and_multiple_samples_fail_closed(
    tmp_path: Path, payload: bytes
) -> None:
    path = tmp_path / "source.mp4"
    path.write_bytes(payload)
    with pytest.raises(NleHandoffError):
        read_quicktime_source_origin(path, RationalRate(50, 1))


def test_extended_atom_is_supported(tmp_path: Path) -> None:
    payload = timecode_movie()
    movie_start = payload.index(b"moov") - 4
    movie_body = payload[movie_start + 8 :]
    extended_movie = struct.pack(">I4sQ", 1, b"moov", 16 + len(movie_body)) + movie_body
    path = tmp_path / "source.mp4"
    path.write_bytes(payload[:movie_start] + extended_movie)
    assert read_quicktime_source_origin(path, RationalRate(50, 1)) == 5_513_332_800


def test_ntsc_2997_drop_frame_tmcd_propagates_flag_and_rejects_non_df_rates(tmp_path: Path) -> None:
    from roughcut.adapters.quicktime_timecode import inspect_quicktime_source_origin

    def ntsc_tmcd_movie(*, counter: int, flags: int, scale: int, duration: int, frames: int) -> bytes:
        ftyp = atom(b"ftyp", b"isom\x00\x00\x00\x00isom")
        sample_offset = len(ftyp) + 8
        mdat = atom(b"mdat", struct.pack(">i", counter))
        description = atom(
            b"tmcd", bytes(6) + struct.pack(">HIIIIB", 1, 0, flags, scale, duration, frames) + bytes(3)
        )
        table = atom(b"stsd", struct.pack(">II", 0, 1) + description)
        table += atom(b"stts", struct.pack(">IIII", 0, 1, 1, 5_000_000))
        table += atom(b"stsc", struct.pack(">IIIII", 0, 1, 1, 1, 1))
        table += atom(b"stsz", struct.pack(">III", 0, 4, 1))
        table += atom(b"stco", struct.pack(">II", 0, 1) + sample_offset.to_bytes(4, "big"))
        handler = atom(b"hdlr", struct.pack(">II4s", 0, 0, b"tmcd"))
        media = atom(b"mdia", handler + atom(b"minf", local_dinf() + atom(b"stbl", table)))
        track = atom(b"trak", media)
        return ftyp + mdat + atom(b"moov", media_track() + track)

    # DJI 29.97 DF (23:11:34;09 -> counter 2_502_325, 4004 ticks/frame)
    df_path = tmp_path / "dji_df.mp4"
    df_path.write_bytes(
        ntsc_tmcd_movie(counter=2_502_325, flags=1, scale=30_000, duration=1_001, frames=30)
    )
    res_df = inspect_quicktime_source_origin(df_path, RationalRate(30_000, 1_001))
    assert res_df.status == "known_origin"
    assert res_df.origin_ticks == 2_502_325 * 4_004
    assert res_df.is_drop_frame is True

    # Same 29.97 rate with flags=0 -> NDF
    ndf_path = tmp_path / "dji_ndf.mp4"
    ndf_path.write_bytes(
        ntsc_tmcd_movie(counter=100, flags=0, scale=30_000, duration=1_001, frames=30)
    )
    res_ndf = inspect_quicktime_source_origin(ndf_path, RationalRate(30_000, 1_001))
    assert res_ndf.status == "known_origin"
    assert res_ndf.origin_ticks == 100 * 4_004
    assert res_ndf.is_drop_frame is False

    # Drop-frame flag on 25p must fail closed
    bad_25p = tmp_path / "bad_25p_df.mp4"
    bad_25p.write_bytes(
        ntsc_tmcd_movie(counter=25, flags=1, scale=25_000, duration=1_000, frames=25)
    )
    res_bad = inspect_quicktime_source_origin(bad_25p, RationalRate(25, 1))
    assert res_bad.status == "unsupported"
    assert res_bad.origin_ticks is None
    assert res_bad.is_drop_frame is False

    # Half-rate tmcd: 59.94p video with 29.97 DF and 29.97 NDF timecode tracks (4004 ticks/count)
    half_5994_df = tmp_path / "half_5994_df.mp4"
    half_5994_df.write_bytes(
        ntsc_tmcd_movie(counter=12_345, flags=1, scale=30_000, duration=1_001, frames=30)
    )
    res_5994_df = inspect_quicktime_source_origin(half_5994_df, RationalRate(60_000, 1_001))
    assert res_5994_df.status == "known_origin"
    assert res_5994_df.origin_ticks == 12_345 * 4_004
    assert res_5994_df.is_drop_frame is True

    half_5994_ndf = tmp_path / "half_5994_ndf.mp4"
    half_5994_ndf.write_bytes(
        ntsc_tmcd_movie(counter=54_321, flags=0, scale=30_000, duration=1_001, frames=30)
    )
    res_5994_ndf = inspect_quicktime_source_origin(half_5994_ndf, RationalRate(60_000, 1_001))
    assert res_5994_ndf.status == "known_origin"
    assert res_5994_ndf.origin_ticks == 54_321 * 4_004
    assert res_5994_ndf.is_drop_frame is False

    # Half-rate tmcd: 60p video with 30 NDF timecode track (4000 ticks/count)
    half_60_ndf = tmp_path / "half_60_ndf.mp4"
    half_60_ndf.write_bytes(
        ntsc_tmcd_movie(counter=9_000, flags=0, scale=30_000, duration=1_000, frames=30)
    )
    res_60_ndf = inspect_quicktime_source_origin(half_60_ndf, RationalRate(60, 1))
    assert res_60_ndf.status == "known_origin"
    assert res_60_ndf.origin_ticks == 9_000 * 4_000
    assert res_60_ndf.is_drop_frame is False

    # Non-half-rate mismatches MUST remain fail-closed
    for source_rate, tmcd_args in (
        (
            RationalRate(60, 1),
            {"counter": 25, "flags": 0, "scale": 25_000, "duration": 1_000, "frames": 25},
        ),
        (
            RationalRate(60_000, 1_001),
            {"counter": 30, "flags": 0, "scale": 30_000, "duration": 1_000, "frames": 30},
        ),
        (
            RationalRate(60, 1),
            {"counter": 30, "flags": 1, "scale": 30_000, "duration": 1_000, "frames": 30},
        ),
    ):
        mismatch_path = tmp_path / f"mismatch_{source_rate.numerator}_{tmcd_args['scale']}_{tmcd_args['flags']}.mp4"
        mismatch_path.write_bytes(ntsc_tmcd_movie(**tmcd_args))
        res_mismatch = inspect_quicktime_source_origin(mismatch_path, source_rate)
        assert res_mismatch.status == "unsupported"
        assert res_mismatch.origin_ticks is None
