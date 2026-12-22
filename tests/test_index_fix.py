"""Tests for moving the index to the front. Needs ffmpeg and ffprobe installed."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import index_fix  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
HERE = Path(__file__).parent


@pytest.fixture
def late_book(tmp_path):
    """A 20-second book with 2 chapters and cover art, index at the end."""
    cover = tmp_path / "c.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=300x300", "-frames:v", "1", str(cover)], check=True)
    meta = tmp_path / "m.txt"
    meta.write_text(";FFMETADATA1\ntitle=T\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=8000\ntitle=One\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=8000\nEND=20000\ntitle=Two\n")
    front = tmp_path / "front.m4b"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=20", "-i", str(cover), "-i", str(meta),
                    "-map", "0", "-map", "1", "-map_metadata", "2", "-map_chapters", "2", "-c:a", "aac", "-c:v", "png",
                    "-disposition:v", "attached_pic", "-movflags", "+faststart", str(front)], check=True)
    late = tmp_path / "Book.m4b"
    subprocess.run([sys.executable, str(HERE / "move_moov_to_end.py"), str(front), str(late)], check=True)
    assert index_fix.index_at_front(late) is False
    return late


def test_make_fast_keeps_everything(late_book, tmp_path):
    out = tmp_path / "out.m4b"
    ok, why = index_fix.make_fast(late_book, out)
    assert ok, why
    assert index_fix.index_at_front(out) is True
    before, after = index_fix.describe(late_book), index_fix.describe(out)
    assert after["chapters"] == before["chapters"] == 2
    assert after["cover"] and abs(after["duration"] - before["duration"]) < 1


def test_failed_check_leaves_nothing_behind(late_book, tmp_path, monkeypatch):
    real = index_fix.describe
    calls = {"n": 0}

    def fake(path):
        calls["n"] += 1
        d = real(path)
        if calls["n"] == 2:
            d["duration"] -= 60  # pretend the copy came out shorter
        return d

    monkeypatch.setattr(index_fix, "describe", fake)
    out = tmp_path / "out.m4b"
    ok, why = index_fix.make_fast(late_book, out)
    assert not ok and "length" in why
    assert not out.exists()


def test_fix_command_keeps_date_and_skips_good_files(late_book, tmp_path):
    lib = tmp_path / "lib" / "Author" / "Book"
    lib.mkdir(parents=True)
    book = lib / "Book.m4b"
    shutil.copy(late_book, book)
    os.utime(book, (1_700_000_000, 1_700_000_000))
    env = {**os.environ, "LIBRARY_ROOT": str(tmp_path / "lib"), "CONFIG_ROOT": str(tmp_path / "cfg"),
           "WORK_ROOT": str(tmp_path / "work")}
    script = str(HERE.parent / "fix_index.py")
    r = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True)
    assert "Fixed 1" in r.stdout, r.stdout + r.stderr
    assert index_fix.index_at_front(book) is True
    assert int(book.stat().st_mtime) == 1_700_000_000
    assert not list(lib.glob(".*partial"))
    r = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True)
    assert "0 need fixing" in r.stdout


def test_second_copy_refuses_to_start(tmp_path):
    import fcntl
    (tmp_path / "lib").mkdir()
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    held = open(cfg / "fix_index.lock", "w")
    fcntl.flock(held, fcntl.LOCK_EX)
    env = {**os.environ, "LIBRARY_ROOT": str(tmp_path / "lib"), "CONFIG_ROOT": str(cfg), "WORK_ROOT": str(tmp_path / "w")}
    r = subprocess.run([sys.executable, str(HERE.parent / "fix_index.py")], env=env, capture_output=True, text=True)
    assert "already running" in r.stdout
