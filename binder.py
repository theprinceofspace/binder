#!/usr/bin/env python3
"""
Binder - Audiobook multipart merger
Watches an audiobook library and merges multipart .m4b/.mp3 files into single .m4b files.
"""

import os
import sys
import time
import signal
import logging
import sqlite3
import hashlib
import subprocess
import threading
import json
import re
import shutil
import tempfile
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
from index_fix import index_at_front, make_fast

# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------

LIBRARY_ROOT     = os.environ.get("LIBRARY_ROOT", "/library")
CONFIG_ROOT      = os.environ.get("CONFIG_ROOT", "/config")
SCAN_INTERVAL    = int(os.environ.get("SCAN_INTERVAL", "3600"))
ENABLE_INOTIFY   = os.environ.get("ENABLE_INOTIFY", "true").lower() == "true"
FORCE_REPROCESS  = os.environ.get("FORCE_REPROCESS", "false").lower() == "true"
DRY_RUN          = os.environ.get("DRY_RUN", "false").lower() == "true"
MAX_JOBS         = int(os.environ.get("MAX_JOBS", "2"))
MIN_PARTS        = int(os.environ.get("MIN_PARTS", "2"))
STABILITY_SECS   = int(os.environ.get("STABILITY_SECONDS", "300"))
MERGE_DISC_SUBS  = os.environ.get("MERGE_DISC_SUBFOLDERS", "false").lower() == "true"
LOG_LEVEL        = os.environ.get("LOG_LEVEL", "INFO").upper()
WORK_ROOT        = os.environ.get("WORK_ROOT", "/work")
LOG_KEEP_DAYS    = int(os.environ.get("LOG_KEEP_DAYS", "14"))

_extra_ignore    = os.environ.get("IGNORE_DIRS", "")
IGNORE_DIRS      = {"@eaDir", ".Trash", "#recycle", ".DS_Store", ".merge-in-progress"}
if _extra_ignore:
    IGNORE_DIRS.update(d.strip() for d in _extra_ignore.split(",") if d.strip())

SUPPORTED_EXTS   = {".m4b", ".mp3", ".m4a"}  # .m4a kept for future use

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

LOG_DIR   = Path(CONFIG_ROOT) / "logs"
STATE_DB  = Path(CONFIG_ROOT) / "state.db"
LOCK_DIR  = Path(CONFIG_ROOT) / "locks"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_DIR.mkdir(parents=True, exist_ok=True)
LOCK_DIR.mkdir(parents=True, exist_ok=True)

log_file = LOG_DIR / "binder.log"

class StructuredFormatter(logging.Formatter):
    def format(self, record):
        event = getattr(record, "event", "log")
        extra = getattr(record, "extra", {})
        base = {
            "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "event": event,
            "msg": record.getMessage(),
        }
        base.update(extra)
        return json.dumps(base)

logger = logging.getLogger("binder")
logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))

# stdout handler
sh = logging.StreamHandler(sys.stdout)
sh.setFormatter(StructuredFormatter())
logger.addHandler(sh)

# file handler: rotates at midnight, keeps LOG_KEEP_DAYS days
fh = TimedRotatingFileHandler(log_file, when="midnight", backupCount=LOG_KEEP_DAYS)
fh.setFormatter(StructuredFormatter())
logger.addHandler(fh)

def log(event: str, msg: str, level: str = "info", **kwargs):
    extra = {"event": event, "extra": kwargs}
    getattr(logger, level)(msg, extra=extra)

# ---------------------------------------------------------------------------
# State DB
# ---------------------------------------------------------------------------

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(STATE_DB), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_folders (
            folder_path TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            output_file TEXT,
            source_hash TEXT,
            processed_at TEXT,
            error TEXT
        )
    """)
    conn.commit()
    return conn

_db_lock = threading.Lock()
_db_conn: Optional[sqlite3.Connection] = None

def get_db() -> sqlite3.Connection:
    global _db_conn
    if _db_conn is None:
        _db_conn = db_connect()
    return _db_conn

def db_get(folder: str) -> Optional[sqlite3.Row]:
    with _db_lock:
        return get_db().execute(
            "SELECT * FROM processed_folders WHERE folder_path = ?", (folder,)
        ).fetchone()

def db_set(folder: str, status: str, output_file: str = None,
           source_hash: str = None, error: str = None):
    with _db_lock:
        get_db().execute("""
            INSERT INTO processed_folders (folder_path, status, output_file, source_hash, processed_at, error)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(folder_path) DO UPDATE SET
                status=excluded.status,
                output_file=excluded.output_file,
                source_hash=excluded.source_hash,
                processed_at=excluded.processed_at,
                error=excluded.error
        """, (folder, status, output_file, source_hash,
              datetime.now(timezone.utc).isoformat(), error))
        get_db().commit()

# ---------------------------------------------------------------------------
# Natural sort
# ---------------------------------------------------------------------------

def natural_key(s: str):
    return [int(c) if c.isdigit() else c.lower() for c in re.split(r"(\d+)", s)]

# ---------------------------------------------------------------------------
# File stability check
# ---------------------------------------------------------------------------

def files_are_stable(files: list[Path], wait_secs: int = STABILITY_SECS) -> bool:
    """Return True once no file has changed for wait_secs seconds.

    Files that were last modified longer ago than wait_secs are ready right
    away; otherwise we wait out the remainder and confirm nothing changed.
    """
    if wait_secs <= 0:
        return True
    snapshots = {}
    newest = 0.0
    for f in files:
        try:
            st = f.stat()
            snapshots[f] = (st.st_size, st.st_mtime)
            newest = max(newest, st.st_mtime)
        except OSError:
            return False
    remaining = wait_secs - (time.time() - newest)
    if remaining <= 0:
        return True
    log("stability_check", f"Waiting {int(remaining)}s to confirm file stability",
        files=[str(f) for f in files])
    time.sleep(remaining)
    for f, (size, mtime) in snapshots.items():
        try:
            st = f.stat()
            if st.st_size != size or st.st_mtime != mtime:
                return False
        except OSError:
            return False
    return True

# ---------------------------------------------------------------------------
# Folder detection
# ---------------------------------------------------------------------------

DISC_PATTERN = re.compile(
    r"^(cd|disc|disk|part)\s*\d+$", re.IGNORECASE
)

def is_ignored(path: Path) -> bool:
    return path.name in IGNORE_DIRS or path.name.startswith(".")

def folder_source_hash(files: list[Path]) -> str:
    h = hashlib.sha256()
    for f in sorted(files, key=lambda p: p.name):
        try:
            st = f.stat()
            h.update(f"{f.name}:{st.st_size}:{st.st_mtime}".encode())
        except OSError:
            pass
    return h.hexdigest()

def output_path(folder: Path) -> Path:
    return folder / f"{folder.name}.m4b"

def find_part_files(folder: Path) -> list[Path]:
    """Return sorted list of audiobook part files in folder (non-recursive).
    The folder's own merged output (<FolderName>.m4b) is never a part."""
    out = output_path(folder)
    files = []
    for ext in SUPPORTED_EXTS:
        files.extend(f for f in folder.glob(f"*{ext}") if f != out)
    return sorted(files, key=lambda p: natural_key(p.name))

def has_valid_merged_file(folder: Path, part_files: list[Path] = None) -> bool:
    """True if the folder already has its merged <FolderName>.m4b."""
    return output_path(folder).exists()

# ---------------------------------------------------------------------------
# One-book check
# ---------------------------------------------------------------------------
# Book files are rarely tagged, so this looks at filenames only. Files are
# treated as parts of one book when they form a numbered sequence:
#   A) the names are identical apart from their numbers
#      ("01.mp3", "Dune Part 2.mp3", "Disc 1 Track 04.mp3"), or
#   B) every name starts with a number and those numbers run in order
#      ("001 - Chapter One.mp3", "002 - The Storm.mp3").
# Series numbering that differs between files ("Book 1 - ...", "Book 2 - ...",
# "Vol. 3", "#4") means separate books, so the folder is skipped.

_DIGITS = re.compile(r"\d+")
_SERIES = re.compile(r"\b(?:book|bk|vol(?:ume)?)\.?\s*#?\s*(\d+)|#\s*(\d+)", re.IGNORECASE)

def _series_numbers(stem: str) -> tuple:
    return tuple(a or b for a, b in _SERIES.findall(stem))

def looks_like_one_book(parts: list[Path]) -> tuple[bool, str]:
    """Return (True, "") if the files look like parts of one book,
    otherwise (False, reason)."""
    stems = [p.stem for p in parts]

    series = {_series_numbers(s) for s in stems}
    if len(series) > 1:
        return False, "series numbering differs between files (looks like separate books)"

    numbers = [tuple(int(n) for n in _DIGITS.findall(s)) for s in stems]
    if any(not n for n in numbers):
        return False, "not every file name has a part number"

    # A) same name apart from the numbers, and every file numbered differently
    texts = {" ".join(_DIGITS.sub("#", s).lower().split()) for s in stems}
    if len(texts) == 1 and len(set(numbers)) == len(numbers):
        return True, ""

    # B) every name starts with a number, numbers distinct and roughly in order
    if all(re.match(r"\s*\d", s) for s in stems):
        lead = [n[0] for n in numbers]
        if len(set(lead)) == len(lead) and max(lead) - min(lead) <= 2 * len(lead) + 2:
            return True, ""

    return False, "file names don't form a numbered sequence"

def _has_audio_subfolders(folder: Path, dirnames: list[str]) -> bool:
    """True if a non-disc subfolder contains audio (likely an author/series folder)."""
    for d in dirnames:
        if DISC_PATTERN.match(d):
            continue
        sub = folder / d
        try:
            if any(f.suffix.lower() in SUPPORTED_EXTS for f in sub.rglob("*") if f.is_file()):
                return True
        except OSError:
            continue
    return False

def check_folder(folder: Path, parts: list[Path], dirnames: list[str] = None) -> tuple[bool, str]:
    """Decide whether a folder should be merged. Returns (ok, reason_if_not)."""
    if len(parts) < MIN_PARTS:
        return False, f"only {len(parts)} part file(s)"
    if has_valid_merged_file(folder):
        return False, "already merged"
    if dirnames is None:
        try:
            dirnames = [d.name for d in folder.iterdir() if d.is_dir()
                        and d.name not in IGNORE_DIRS and not d.name.startswith(".")]
        except OSError:
            dirnames = []
    if _has_audio_subfolders(folder, dirnames):
        return False, "folder has subfolders with audio (looks like an author or series folder)"
    return looks_like_one_book(parts)

def scan_for_candidates(root: Path, skipped: list = None) -> list[tuple[Path, list[Path]]]:
    """
    Recursively scan root for merge candidates.
    Returns list of (folder, sorted_part_files). If a list is passed as
    `skipped`, folders with audio that were not merged are added to it as
    (folder, reason).
    """
    candidates = []

    for dirpath, dirnames, _ in os.walk(root):
        # Prune ignored dirs in-place
        dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS and not d.startswith(".")]

        folder = Path(dirpath)

        # Handle disc subfolders mode
        if MERGE_DISC_SUBS:
            disc_children = [
                folder / d for d in dirnames if DISC_PATTERN.match(d)
            ]
            if disc_children:
                all_parts = []
                for dc in sorted(disc_children, key=lambda p: natural_key(p.name)):
                    all_parts.extend(find_part_files(dc))
                if len(all_parts) >= MIN_PARTS and not has_valid_merged_file(folder):
                    candidates.append((folder, all_parts))
                    continue

        parts = find_part_files(folder)
        if not parts:
            continue
        ok, reason = check_folder(folder, parts, dirnames)
        if ok:
            candidates.append((folder, parts))
        elif skipped is not None and reason != "already merged" and len(parts) >= MIN_PARTS:
            skipped.append((folder, reason))

    return candidates

# ---------------------------------------------------------------------------
# ffprobe validation
# ---------------------------------------------------------------------------

def _find_ffprobe() -> str:
    """Find ffprobe binary; location varies by base image."""
    import shutil
    for candidate in ("ffprobe", "/usr/bin/ffprobe", "/usr/local/bin/ffprobe",
                      "/opt/ffmpeg/bin/ffprobe", "/usr/local/m4b-tool/ffprobe"):
        if shutil.which(candidate) or Path(candidate).exists():
            return candidate
    return ""

_FFPROBE_BIN = _find_ffprobe()

def probe_duration(path: Path) -> Optional[float]:
    """Return the file's duration in seconds, or None if ffprobe can't read it."""
    try:
        result = subprocess.run(
            [_FFPROBE_BIN, "-v", "error", "-show_entries",
             "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            return None
        value = float(result.stdout.strip())
        return value if value > 0 else None
    except Exception as e:
        log("ffprobe_error", f"ffprobe failed: {e}", level="warning", path=str(path))
        return None

def ffprobe_valid(path: Path) -> bool:
    """Return True if ffprobe can read the file and it has a duration.
    Originals are deleted after a merge, so an unreadable file is never
    treated as valid."""
    return probe_duration(path) is not None

def durations_match(expected: float, actual: float) -> bool:
    """Merged length must be within 1% (or 30 seconds) of the parts' total."""
    return abs(actual - expected) <= max(30.0, expected * 0.01)

def ffprobe_source_info(path: Path) -> dict:
    """
    Extract bitrate and metadata tags from a source file using ffprobe.
    Returns a dict with bitrate_kbps and any available tags.
    Falls back gracefully if anything is missing.
    """
    info = {"bitrate_kbps": None}
    try:
        result = subprocess.run(
            [
                _FFPROBE_BIN or "ffprobe", "-v", "quiet",
                "-print_format", "json",
                "-show_format", "-show_streams",
                str(path)
            ],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            return info
        data = json.loads(result.stdout)

        # Bitrate: prefer audio stream bitrate, fall back to format bitrate
        bitrate = None
        for stream in data.get("streams", []):
            if stream.get("codec_type") == "audio":
                bitrate = stream.get("bit_rate")
                break
        if not bitrate:
            bitrate = data.get("format", {}).get("bit_rate")
        if bitrate:
            info["bitrate_kbps"] = max(32, int(int(bitrate) / 1000))

        # Metadata tags from format level, normalised to lowercase keys
        tags = {k.lower(): v for k, v in data.get("format", {}).get("tags", {}).items()}
        for field in ("title", "artist", "album_artist", "album", "date", "comment", "genre"):
            if field in tags:
                info[field] = tags[field]

        # Detect embedded cover art
        for stream in data.get("streams", []):
            if stream.get("codec_type") == "video" and stream.get("disposition", {}).get("attached_pic"):
                info["has_cover"] = True
                break

    except Exception as e:
        log("ffprobe_info_error", f"Could not read source info: {e}",
            level="warning", path=str(path))
    return info

# ---------------------------------------------------------------------------
# Lock file helpers
# ---------------------------------------------------------------------------

def lock_path(folder: Path) -> Path:
    # Use a short hash to avoid filesystem filename length limits
    import hashlib
    folder_hash = hashlib.md5(str(folder).encode()).hexdigest()[:16]
    return LOCK_DIR / f"{folder_hash}.lock"

def acquire_lock(folder: Path) -> bool:
    lp = lock_path(folder)
    try:
        lp.write_text(str(os.getpid()))
        return True
    except OSError as e:
        log("lock_error", f"Could not write lock file: {e}", level="warning",
            folder=str(folder))
        return False

def release_lock(folder: Path):
    lp = lock_path(folder)
    try:
        lp.unlink(missing_ok=True)
    except OSError:
        pass

def is_locked(folder: Path) -> bool:
    return lock_path(folder).exists()

# ---------------------------------------------------------------------------
# Merge job
# ---------------------------------------------------------------------------

def build_chapter_list(parts: list[Path], tmp_dir: Path) -> Path:
    """Write a filelist for m4b-tool (one file per line)."""
    filelist = tmp_dir / "filelist.txt"
    with open(filelist, "w") as f:
        for p in parts:
            f.write(str(p) + "\n")
    return filelist

class PlacementError(Exception):
    """The merge worked but the result couldn't be saved into the library
    (usually permissions). Re-encoding wouldn't help, so don't retry."""


def run_merge(folder: Path, parts: list[Path], expected_secs: float,
              lossless: bool = True) -> tuple[bool, str]:
    """
    Run m4b-tool merge. Returns (success, error_message).
    Reads bitrate and metadata from the first part file and passes them
    to m4b-tool so transcoded output matches source quality and retains
    title, artist, album, cover art, etc.
    """
    folder_name = folder.name
    output_name = f"{folder_name}.m4b"
    path_hash = hashlib.sha1(str(folder).encode()).hexdigest()[:12]
    tmp_dir = Path(WORK_ROOT) / f"binder_{path_hash}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_output = tmp_dir / output_name

    # Read source info from the first part
    src_info = ffprobe_source_info(parts[0])
    log("source_info", f"Source info from first part",
        folder=str(folder),
        bitrate_kbps=src_info.get("bitrate_kbps"),
        has_cover=src_info.get("has_cover", False),
        title=src_info.get("album", src_info.get("title", "")))

    try:
        cmd = [
            "m4b-tool", "merge",
            "--output-file", str(tmp_output),
            "--use-filenames-as-chapters",
            "--jobs", str(MAX_JOBS),
        ]

        if lossless:
            cmd.append("--no-conversion")
        else:
            # Match source bitrate for transcoded output
            bitrate = src_info.get("bitrate_kbps")
            if bitrate:
                cmd += ["--audio-bitrate", f"{bitrate}k"]
            else:
                # Safe fallback for audiobooks
                cmd += ["--audio-bitrate", "128k"]

        # Preserve metadata: pull from first file
        # m4b-tool accepts these as tag overrides; we only set them if present
        # so we don't overwrite good existing tags with blanks
        tag_map = {
            "album":        "--name",
            "artist":       "--artist",
            "genre":        "--genre",
            "date":         "--year",
            "comment":      "--comment",
        }
        for tag_key, flag in tag_map.items():
            val = src_info.get(tag_key)
            if val:
                cmd += [flag, val]

        # Embed cover art from first file if present
        if src_info.get("has_cover"):
            cmd += ["--cover", str(parts[0])]

        # Add all source files
        cmd.extend(str(p) for p in parts)

        log("merge_cmd", f"Running m4b-tool merge", folder=str(folder),
            lossless=lossless, cmd=" ".join(cmd))

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(tmp_dir),
            timeout=7200  # 2 hour max
        )

        if result.returncode != 0:
            err = result.stderr[-2000:] if result.stderr else result.stdout[-2000:]
            return False, err

        if not tmp_output.exists():
            return False, "Output file not created"

        # Validate output: readable, and as long as the parts combined
        out_secs = probe_duration(tmp_output)
        if out_secs is None:
            return False, "Output file failed ffprobe validation"
        if not durations_match(expected_secs, out_secs):
            return False, (f"Output length {out_secs:.0f}s doesn't match parts total "
                           f"{expected_secs:.0f}s")

        # Put the index at the front so players can start streaming right away.
        # If that fails its checks for any reason, keep the merged file as it is.
        if index_at_front(tmp_output) is False:
            fast = tmp_dir / f"fast_{output_name}"
            ok, why = make_fast(tmp_output, fast)
            if ok:
                os.replace(str(fast), str(tmp_output))
                log("index_front", "Moved the index to the front", folder=str(folder))
            else:
                log("index_front_skipped", f"Kept the index where it was: {why}",
                    level="warning", folder=str(folder))

        # Copy into the book folder under a hidden temp name, confirm it
        # arrived intact, then rename. A failed copy never leaves a file
        # named <Folder>.m4b behind.
        final_output = folder / output_name
        partial = folder / f".{output_name}.partial"
        tmp_size = tmp_output.stat().st_size
        try:
            shutil.copyfile(str(tmp_output), str(partial))
            if partial.stat().st_size != tmp_size:
                raise OSError("size mismatch after copy")
            os.replace(str(partial), str(final_output))
        except OSError as e:
            partial.unlink(missing_ok=True)
            raise PlacementError(
                f"Couldn't save the merged file into the book folder: {e}. "
                f"Check that PUID/PGID can write to your library."
            )
        return True, ""

    except PlacementError:
        raise
    except subprocess.TimeoutExpired:
        return False, "merge timed out after 2 hours"
    except Exception as e:
        return False, str(e)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

def process_folder(folder: Path, parts: list[Path]):
    """Full merge pipeline for one folder."""
    folder_str = str(folder)

    if DRY_RUN:
        log("dry_run", f"Would merge {len(parts)} files",
            folder=folder_str, parts=[p.name for p in parts])
        return

    if is_locked(folder):
        log("candidate_skipped", "Folder is locked (merge in progress)",
            folder=folder_str)
        return

    # Stability check
    log("stability_check", "Checking file stability", folder=folder_str)
    if not files_are_stable(parts):
        log("candidate_skipped", "Files not yet stable, skipping",
            folder=folder_str)
        return

    # Every part must be readable: merging around a bad file would leave
    # the book with a missing piece once the originals are deleted.
    total_secs = 0.0
    for p in parts:
        secs = probe_duration(p)
        if secs is None:
            log("source_invalid", f"Unreadable part, skipping this folder: {p.name}",
                level="warning", folder=folder_str, file=p.name)
            db_set(folder_str, "skipped_bad_sources", error=f"unreadable: {p.name}")
            return
        total_secs += secs
    valid_parts = parts

    src_hash = folder_source_hash(valid_parts)

    # Check state
    if not FORCE_REPROCESS:
        row = db_get(folder_str)
        if row and row["status"] == "success":
            if row["source_hash"] == src_hash:
                log("candidate_skipped", "Already processed (hash match)",
                    folder=folder_str)
                return
            else:
                log("candidate_detected", "Source files changed, reprocessing",
                    folder=folder_str)

    if not acquire_lock(folder):
        log("candidate_skipped", "Could not acquire lock", folder=folder_str)
        return

    try:
        log("merge_started", f"Merging {len(valid_parts)} parts",
            folder=folder_str, parts=[p.name for p in valid_parts])
        db_set(folder_str, "in_progress", source_hash=src_hash)

        # Try lossless first
        try:
            success, error = run_merge(folder, valid_parts, total_secs, lossless=True)
        except PlacementError as e:
            db_set(folder_str, "failed", error=str(e))
            log("merge_failed", str(e), level="error", folder=folder_str)
            return

        if not success:
            log("merge_retry_transcode",
                f"Lossless merge failed, retrying with transcode: {error}",
                level="warning", folder=folder_str)
            try:
                success, error = run_merge(folder, valid_parts, total_secs, lossless=False)
            except PlacementError as e:
                success, error = False, str(e)

        if success:
            output_file = str(folder / f"{folder.name}.m4b")
            db_set(folder_str, "success", output_file=output_file, source_hash=src_hash)
            log("merge_succeeded", "Merge complete",
                folder=folder_str, output=output_file)

            # The merged file is verified, so replace the originals
            log("cleanup_started", "Deleting source parts", folder=folder_str)
            for p in valid_parts:
                try:
                    p.unlink()
                    log("cleanup_completed", f"Deleted {p.name}", folder=folder_str)
                except OSError as e:
                    log("cleanup_error", f"Could not delete {p.name}: {e}",
                        level="warning", folder=folder_str)
            # Disc mode: remove disc subfolders that are now empty
            for sub in {p.parent for p in valid_parts if p.parent != folder}:
                try:
                    sub.rmdir()
                except OSError:
                    pass
        else:
            db_set(folder_str, "failed", error=error)
            log("merge_failed", f"Merge failed: {error}",
                level="error", folder=folder_str)

    finally:
        release_lock(folder)

# ---------------------------------------------------------------------------
# Job queue / worker pool
# ---------------------------------------------------------------------------

from queue import Queue, Empty

_job_queue: Queue = Queue()
_shutdown = threading.Event()

_queued: set = set()
_queued_lock = threading.Lock()

def worker():
    while not _shutdown.is_set():
        try:
            folder, parts = _job_queue.get(timeout=1)
            try:
                process_folder(folder, parts)
            finally:
                with _queued_lock:
                    _queued.discard(str(folder))
                _job_queue.task_done()
        except Empty:
            continue
        except Exception as e:
            log("worker_error", f"Unhandled exception in worker: {e}",
                level="error")

def enqueue(folder: Path, parts: list[Path]):
    """Queue a folder unless it's already waiting or being merged."""
    with _queued_lock:
        if str(folder) in _queued:
            return
        _queued.add(str(folder))
    _job_queue.put((folder, parts))

# ---------------------------------------------------------------------------
# Full scan
# ---------------------------------------------------------------------------

def full_scan():
    log("scan_started", "Starting full library scan", root=LIBRARY_ROOT)
    root = Path(LIBRARY_ROOT)
    skipped: list = []
    candidates = scan_for_candidates(root, skipped)
    log("scan_completed", f"Found {len(candidates)} merge candidates",
        count=len(candidates), skipped=len(skipped))
    for folder, reason in skipped:
        log("candidate_skipped", f"Not merging: {reason}",
            level="info" if DRY_RUN else "debug", folder=str(folder))
    for folder, parts in candidates:
        log("candidate_detected", f"Queuing: {folder.name}",
            folder=str(folder), parts=[p.name for p in parts])
        enqueue(folder, parts)

# ---------------------------------------------------------------------------
# inotify watcher
# ---------------------------------------------------------------------------

def inotify_watcher():
    """Watch library root with inotifywait, enqueue changed folders."""
    cmd = [
        "inotifywait", "-m", "-r",
        "-e", "close_write,moved_to,create,moved_from,delete",
        "--format", "%w%f",
        LIBRARY_ROOT
    ]
    log("watcher_started", "Starting inotify watcher", root=LIBRARY_ROOT)

    pending: dict[str, float] = {}  # folder -> last event time
    pending_lock = threading.Lock()
    debounce_secs = 10

    def flush_pending():
        # Runs on a timer so the last change is handled without waiting
        # for another file event.
        while not _shutdown.is_set():
            time.sleep(2)
            now = time.time()
            with pending_lock:
                ready = [f for f, t in pending.items() if now - t >= debounce_secs]
                for f in ready:
                    del pending[f]
            for f in ready:
                fp = Path(f)
                if not fp.is_dir():
                    continue
                parts = find_part_files(fp)
                ok, _ = check_folder(fp, parts)
                if ok:
                    log("candidate_detected", f"inotify triggered: {fp.name}",
                        folder=f, parts=[p.name for p in parts])
                    enqueue(fp, parts)

    threading.Thread(target=flush_pending, name="inotify-flush", daemon=True).start()

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        while not _shutdown.is_set():
            line = proc.stdout.readline()
            if not line:
                break
            changed_path = Path(line.strip())
            # Ignore dirs we don't care about
            if any(part in IGNORE_DIRS for part in changed_path.parts):
                continue
            if changed_path.suffix.lower() not in SUPPORTED_EXTS:
                continue
            folder = changed_path.parent
            with pending_lock:
                pending[str(folder)] = time.time()

        proc.terminate()
    except FileNotFoundError:
        log("watcher_error",
            "inotifywait not found, falling back to periodic scan only",
            level="warning")
    except Exception as e:
        log("watcher_error", f"inotify watcher error: {e}", level="error")

# ---------------------------------------------------------------------------
# Periodic rescan loop
# ---------------------------------------------------------------------------

def periodic_scanner():
    while not _shutdown.is_set():
        for _ in range(SCAN_INTERVAL):
            if _shutdown.is_set():
                return
            time.sleep(1)
        log("rescan_triggered", "Periodic rescan starting")
        full_scan()

# ---------------------------------------------------------------------------
# Healthcheck
# ---------------------------------------------------------------------------

def write_healthcheck():
    hc = Path(CONFIG_ROOT) / "health"
    while not _shutdown.is_set():
        try:
            hc.write_text(datetime.now(timezone.utc).isoformat())
        except Exception:
            pass
        time.sleep(30)

# ---------------------------------------------------------------------------
# Signal handling
# ---------------------------------------------------------------------------

def handle_signal(signum, frame):
    log("shutdown", f"Signal {signum} received, shutting down")
    _shutdown.set()

signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)

# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def main():
    log("startup", "Binder starting up",
        library=LIBRARY_ROOT, dry_run=DRY_RUN,
        stability_secs=STABILITY_SECS, scan_interval=SCAN_INTERVAL)

    if not _FFPROBE_BIN:
        log("startup_error", "ffprobe not found; binder needs it to verify merges "
            "before deleting originals. Exiting.", level="error")
        sys.exit(1)

    # Only one binder runs per config folder, so any lock left here is from
    # an interrupted run (crash, restart) and would block that folder forever.
    for stale in LOCK_DIR.glob("*.lock"):
        try:
            stale.unlink()
            log("lock_cleared", f"Removed stale lock {stale.name}")
        except OSError:
            pass

    if DRY_RUN:
        log("dry_run_mode", "DRY RUN: reporting only. Nothing will be merged or deleted. "
            "Review the log, then set DRY_RUN=false.")

    Path(WORK_ROOT).mkdir(parents=True, exist_ok=True)

    # Start worker threads
    workers = []
    for i in range(max(1, MAX_JOBS)):
        t = threading.Thread(target=worker, name=f"worker-{i}", daemon=True)
        t.start()
        workers.append(t)

    # Initial full scan
    full_scan()

    # inotify watcher thread
    if ENABLE_INOTIFY:
        wt = threading.Thread(target=inotify_watcher, name="inotify", daemon=True)
        wt.start()

    # Periodic rescan thread
    pt = threading.Thread(target=periodic_scanner, name="periodic", daemon=True)
    pt.start()

    # Healthcheck thread
    ht = threading.Thread(target=write_healthcheck, name="health", daemon=True)
    ht.start()

    # Main thread: wait for shutdown
    while not _shutdown.is_set():
        time.sleep(1)

    log("shutdown", "Waiting for jobs to finish")
    _job_queue.join()
    log("shutdown", "Binder stopped")

if __name__ == "__main__":
    main()
