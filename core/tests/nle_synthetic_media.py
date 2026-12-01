"""FFmpeg generator for the repository's synthetic 50p source files."""

import shutil
import struct
import subprocess
from pathlib import Path


def make_50p_movie(path: Path, *, auxiliary: bool = False) -> None:
    """Mux 250 video frames, a longer stereo stream and a standard 25 fps tmcd."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    filters = "hue=h=90" if auxiliary else "null"
    subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=50:duration=5",
            "-f", "lavfi", "-i",
            "aevalsrc=0.1*sin(2*PI*440*t)|0.1*sin(2*PI*770*t):sample_rate=48000:duration=5.06",
            "-vf", filters, "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le",
            "-timecode", "01:00:00:02", "-use_editlist", "0", str(path),
        ],
        check=True,
    )
    contents = bytearray(path.read_bytes())
    description = b"tmcd" + bytes(6) + struct.pack(">HIIIIB", 1, 0, 0, 12_800, 256, 50)
    index = contents.find(description)
    assert index != -1, "fixture requires FFmpeg MOV muxer 50 fps tmcd description"
    contents[index + 20:index + 24] = struct.pack(">I", 6_400)
    contents[index + 28] = 25
    counter = contents.index(b"mdat") + 4
    assert contents[counter:counter + 4] == struct.pack(">i", 180_002)
    contents[counter:counter + 4] = struct.pack(">i", 90_001)
    path.write_bytes(contents)


def sony_rtmd_movie(timecode: tuple[int, int, int, int, int], *, co64: bool = False) -> bytes:
    """Build an ISO BMFF fixture with its first timed-metadata sample in mdat."""
    def atom(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I4s", len(body) + 8, kind) + body

    def track(handler: bytes, sample: bytes, padding: int, table: bytes = b"") -> bytes:
        stsd = atom(b"stsd", struct.pack(">II", 0, 1)
                    + atom(sample, bytes(6) + b"\x00\x01" + bytes(padding)))
        dref = atom(b"dref", struct.pack(">II", 0, 1) + atom(b"url ", struct.pack(">I", 1)))
        info = atom(b"minf", atom(b"dinf", dref) + atom(b"stbl", stsd + table))
        return atom(b"trak", atom(b"mdia", atom(b"hdlr", bytes(8) + handler) + info))

    ftyp = atom(b"ftyp", b"isom" + bytes(4) + b"isom")
    packet = b"\x00\x1c" + bytes(11) + bytes(timecode) + bytes(10)
    width = 8 if co64 else 4
    table = atom(b"stsc", struct.pack(">IIIII", 0, 1, 1, 2, 1))
    table += atom(b"stsz", struct.pack(">IIIII", 0, 0, 2, len(packet), len(packet)))
    table += atom(b"co64" if co64 else b"stco", struct.pack(">II", 0, 1)
                  + (len(ftyp) + 8).to_bytes(width, "big"))
    movie = track(b"vide", b"avc1", 70) + track(b"soun", b"mp4a", 20)
    movie += track(b"meta", b"rtmd", 0, table)
    return ftyp + atom(b"mdat", packet + packet) + atom(b"moov", movie)
