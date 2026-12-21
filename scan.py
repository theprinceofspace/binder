#!/usr/bin/env python3
"""
scan.py - Manual scan/test helper for Binder.
Run inside the container or directly on host with same env vars.

Usage (always a dry run, changes nothing):
  # Scan the entire library
  docker exec binder python3 /app/scan.py

  # Dry-run a specific folder
  docker exec binder python3 /app/scan.py /library/Author/BookName

  # Show state DB summary
  docker exec binder python3 /app/scan.py --status

  # Reset state for a folder (force reprocess on next run)
  docker exec binder python3 /app/scan.py --reset /library/Author/BookName
"""

import os
import sys
import sqlite3
from pathlib import Path

# Reuse binder config
os.environ.setdefault("DRY_RUN", "true")

sys.path.insert(0, "/app")

from binder import (
    LIBRARY_ROOT, STATE_DB, scan_for_candidates,
    find_part_files, check_folder, db_get,
)

def cmd_status():
    db = sqlite3.connect(str(STATE_DB))
    db.row_factory = sqlite3.Row
    rows = db.execute(
        "SELECT * FROM processed_folders ORDER BY processed_at DESC"
    ).fetchall()
    if not rows:
        print("No entries in state DB.")
        return
    print(f"{'STATUS':<12} {'PROCESSED_AT':<22} {'FOLDER'}")
    print("-" * 80)
    for r in rows:
        print(f"{r['status']:<12} {(r['processed_at'] or ''):<22} {r['folder_path']}")

def cmd_reset(folder: str):
    db = sqlite3.connect(str(STATE_DB))
    db.execute("DELETE FROM processed_folders WHERE folder_path = ?", (folder,))
    db.commit()
    print(f"Reset state for: {folder}")

def cmd_scan(target: str = None):
    root = Path(target) if target else Path(LIBRARY_ROOT)
    if target:
        # Single folder scan
        parts = find_part_files(root)
        ok, reason = check_folder(root, parts)
        if not ok:
            print(f"Not merging {root}: {reason}")
            for p in parts:
                print(f"  {p.name}")
            return
        print(f"\nCandidate: {root}")
        for p in parts:
            print(f"  {p.name}")
        print(f"  -> Would merge into: {root.name}.m4b (originals then deleted)")
    else:
        skipped = []
        candidates = scan_for_candidates(root, skipped)
        if not candidates:
            print("No merge candidates found.")
        else:
            print(f"\nFound {len(candidates)} merge candidate(s):\n")
            for folder, parts in candidates:
                row = db_get(str(folder))
                status = row["status"] if row else "new"
                print(f"[{status}] {folder}")
                for p in parts:
                    print(f"    {p.name}")
                print(f"    -> {folder.name}.m4b")
                print()
        if skipped:
            print(f"\nSkipped {len(skipped)} folder(s) with several audio files:\n")
            for folder, reason in skipped:
                print(f"  {folder}\n    reason: {reason}")

def main():
    args = sys.argv[1:]

    if not args:
        cmd_scan()
    elif args[0] == "--status":
        cmd_status()
    elif args[0] == "--reset" and len(args) > 1:
        cmd_reset(args[1])
    elif args[0].startswith("-"):
        print(__doc__)
    else:
        cmd_scan(args[0])

if __name__ == "__main__":
    main()
