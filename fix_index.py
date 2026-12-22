"""One-time fix for books bound before Binder 1.0.1.

Finds every .m4b/.m4a in the library whose index is at the end of the file and
rewrites it with the index at the front, so players can start streaming at once.

Run it inside the binder container:
    docker compose exec -d binder python3 /app/fix_index.py
and follow progress with:
    tail -f config/logs/fix_index.log

Safe to stop and run again: books already fixed are skipped.
Each new copy is checked (same length, same chapters, cover kept) before it
replaces the original. Anything that doesn't check out is left untouched.
The file's date and owner are kept, so other apps don't see it as a new book.
"""

import argparse
import fcntl
import hashlib
import logging
import os
import shutil
import sys
import time
from pathlib import Path

from index_fix import index_at_front, make_fast

LIBRARY = Path(os.environ.get("LIBRARY_ROOT", "/library"))
CONFIG = Path(os.environ.get("CONFIG_ROOT", "/config"))
WORK = Path(os.environ.get("WORK_ROOT", "/work"))
LOGS = CONFIG / "logs"
LOCKS = CONFIG / "locks"
EXTS = (".m4b", ".m4a")

def _match_owner(path: Path) -> None:
    """`docker compose exec` runs as root. Give anything we create to the same owner as the
    config folder, so Binder itself (running as PUID/PGID) can still write there."""
    if os.geteuid() == 0 and CONFIG.exists():
        st = CONFIG.stat()
        try:
            os.chown(path, st.st_uid, st.st_gid)
        except OSError:
            pass


for _d in (LOGS, WORK):
    _new = not _d.exists()
    _d.mkdir(parents=True, exist_ok=True)
    if _new:
        _match_owner(_d)
_logfile = LOGS / "fix_index.log"
_logfile.touch()
_match_owner(_logfile)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout),
                              logging.FileHandler(LOGS / "fix_index.log")])
log = logging.info


def find_books(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not d.startswith("@"))
        for name in sorted(filenames):
            if name.lower().endswith(EXTS) and not name.startswith("."):
                yield Path(dirpath) / name


def busy(book: Path) -> bool:
    """Binder is working on this folder right now."""
    folder_hash = hashlib.md5(str(book.parent).encode()).hexdigest()[:16]
    return (LOCKS / f"{folder_hash}.lock").exists() or any(book.parent.glob(".*.partial"))


def enough_space(book: Path) -> bool:
    need = book.stat().st_size * 1.1
    return shutil.disk_usage(WORK).free > need and shutil.disk_usage(book.parent).free > need


def fix(book: Path) -> tuple[bool, str]:
    st = book.stat()
    tmp = WORK / f"fix_{os.getpid()}{book.suffix}"
    ok, why = make_fast(book, tmp)
    if not ok:
        return False, why
    partial = book.parent / f".{book.name}.partial"
    try:
        shutil.copyfile(tmp, partial)
        if partial.stat().st_size != tmp.stat().st_size:
            raise OSError("copy into the book folder came out the wrong size")
        shutil.copymode(book, partial)
        try:
            os.chown(partial, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.utime(partial, (st.st_atime, st.st_mtime))
        os.replace(partial, book)
        return True, ""
    except OSError as e:
        partial.unlink(missing_ok=True)
        return False, f"couldn't save into the folder ({e})"
    finally:
        tmp.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="only list the books that need fixing")
    args = ap.parse_args()

    if not LIBRARY.is_dir():
        log(f"Library folder not found: {LIBRARY}")
        sys.exit(1)

    # Only one copy at a time: two would rewrite the same books together.
    global _run_lock
    _run_lock = open(CONFIG / "fix_index.lock", "w")
    try:
        fcntl.flock(_run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("The fix is already running. Follow it with: tail -f config/logs/fix_index.log")
        sys.exit(0)

    log(f"Checking {LIBRARY} ...")
    todo, checked = [], 0
    for book in find_books(LIBRARY):
        checked += 1
        if index_at_front(book) is False:
            todo.append(book)
    size_gb = sum(b.stat().st_size for b in todo) / 1e9
    log(f"Checked {checked} books. {len(todo)} need fixing ({size_gb:.1f} GB).")
    if args.dry_run or not todo:
        for b in todo if args.dry_run else []:
            log(f"  would fix: {b.relative_to(LIBRARY)}")
        return

    fixed = skipped = 0
    started = time.time()
    for i, book in enumerate(todo, 1):
        name = book.relative_to(LIBRARY)
        if busy(book):
            log(f"[{i}/{len(todo)}] Skipped (Binder is working on this folder): {name}")
            skipped += 1
            continue
        if not enough_space(book):
            log(f"[{i}/{len(todo)}] Stopping: not enough free space to fix {name}. Free some space and run again.")
            break
        t = time.time()
        ok, why = fix(book)
        if ok:
            fixed += 1
            log(f"[{i}/{len(todo)}] Fixed in {time.time() - t:.0f}s: {name}")
        else:
            skipped += 1
            log(f"[{i}/{len(todo)}] Left as is ({why}): {name}")
    mins = (time.time() - started) / 60
    log(f"Done in {mins:.0f} min. Fixed {fixed}, left {skipped} as they were.")


if __name__ == "__main__":
    main()
