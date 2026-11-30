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
