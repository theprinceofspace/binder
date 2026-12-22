"""Move an M4B's index (the "moov" atom) to the front of the file.

With the index at the end, a player streaming the book has to download the
whole file before it can start. With it at the front, playback starts at once.
The audio is copied as-is; nothing is re-encoded.
"""

import json
import os
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Optional


def index_at_front(path: Path) -> Optional[bool]:
    """True if the index comes before the audio, False if after, None if not an MP4 or unreadable.
    Reads only the box headers, so it's fast even for huge files."""
    try:
        with open(path, "rb") as f:
            total = os.fstat(f.fileno()).st_size
            pos = 0
            for _ in range(64):
                if pos + 8 > total:
                    return None
                f.seek(pos)
                size, kind = struct.unpack(">I4s", f.read(8))
                if size == 1:
                    size = struct.unpack(">Q", f.read(8))[0]
                elif size == 0:
                    size = total - pos
                if kind == b"moov":
                    return True
                if kind == b"mdat":
                    return False
                if size < 8:
                    return None
                pos += size
    except OSError:
        return None
    return None


def _ffprobe_bin() -> str:
    return shutil.which("ffprobe") or "ffprobe"


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def describe(path: Path) -> Optional[dict]:
    """Length, chapter count and whether there's cover art, from ffprobe."""
    try:
        r = subprocess.run([_ffprobe_bin(), "-v", "quiet", "-print_format", "json",
                            "-show_format", "-show_streams", "-show_chapters", str(path)],
                           capture_output=True, text=True, timeout=120)
        d = json.loads(r.stdout or "{}")
        streams = d.get("streams", [])
        return {
            "duration": float(d.get("format", {}).get("duration") or 0),
            "chapters": len(d.get("chapters", [])),
            "audio": sum(1 for s in streams if s.get("codec_type") == "audio"),
            "cover": any(s.get("codec_type") == "video" for s in streams),
        }
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


def make_fast(src: Path, dst: Path) -> tuple[bool, str]:
    """Write a copy of src to dst with the index at the front, then check it.
    Returns (ok, reason). dst is removed if the check fails."""
    before = describe(src)
    if not before or before["audio"] == 0 or before["duration"] <= 0:
        return False, "couldn't read the original"
    cmd = [_ffmpeg_bin(), "-v", "error", "-y", "-i", str(src),
           "-map", "0:a", "-map", "0:v?", "-map_metadata", "0", "-map_chapters", "0",
           "-c", "copy", "-disposition:v", "attached_pic",
           "-movflags", "+faststart", "-f", "mp4", str(dst)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    except subprocess.TimeoutExpired:
        dst.unlink(missing_ok=True)
        return False, "took longer than an hour"
    if r.returncode != 0 or not dst.exists():
        dst.unlink(missing_ok=True)
        return False, (r.stderr or "ffmpeg failed").strip()[-300:]
    after = describe(dst)
    problems = []
    if not after:
        problems.append("the new copy can't be read")
    else:
        if abs(after["duration"] - before["duration"]) > max(2.0, before["duration"] * 0.001):
            problems.append(f"length changed ({before['duration']:.0f}s to {after['duration']:.0f}s)")
        if after["chapters"] < before["chapters"]:
            problems.append(f"chapters went from {before['chapters']} to {after['chapters']}")
        if before["cover"] and not after["cover"]:
            problems.append("cover art was lost")
        if after["audio"] == 0:
            problems.append("no audio in the new copy")
    if index_at_front(dst) is not True:
        problems.append("index still isn't at the front")
    if problems:
        dst.unlink(missing_ok=True)
        return False, "; ".join(problems)
    return True, ""
