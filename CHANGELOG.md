# Changelog

## v1.0.1 (2026-12-21)

- Merged books now have their index at the front of the file, so players can start streaming right away instead of downloading the whole book first
- New `fix_index.py` command fixes books bound by earlier versions, checking each one before replacing it and keeping file dates; only one copy runs at a time

## v1.0.0 (2026-12-21)

First public release.

- Merges multipart audiobooks (.mp3, .m4b, .m4a) into a single `<Folder>.m4b` and deletes the original parts once the merged file is verified
- Only merges folders whose files form a numbered sequence; skips folders that look like separate books, series, or author folders
- Verifies every merge: all parts must be readable, and the merged file's length must match the parts combined, before anything is deleted
- Never treats its own merged file as a part
- Real-time watching with a periodic rescan fallback; files untouched for `STABILITY_SECONDS` are ready immediately
- Dry-run mode reports what would be merged and what was skipped, and why
- Daily log rotation (`LOG_KEEP_DAYS`), stale lock cleanup at startup
- Prebuilt image on GitHub Container Registry
