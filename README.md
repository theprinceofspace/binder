# Binder

Binder watches your audiobook library and merges multipart books (`.mp3`, `.m4b`, `.m4a`) into a single `.m4b`, named after the book's folder and saved in that folder. Once the merged file is verified, the original parts are deleted, leaving one clean file per book.

It runs unattended in Docker and was built for a Synology NAS, but works on any Linux machine with Docker.

> **Binder replaces your original files.** Run it in dry-run mode first (the default) and check what it plans to do. If you need the originals later, keep your own copies.

## What it does

- Scans your whole library when it starts, then watches for new files in real time
- Rescans periodically as a fallback (every hour by default)
- Finds folders whose files are parts of one book (see [How Binder decides](#how-binder-decides-what-to-merge))
- Merges them with [m4b-tool](https://github.com/sandreas/m4b-tool): lossless when possible, re-encoding only if needed
- Adds a chapter for each part, named after its file
- Puts the file's index at the front, so podcast and audiobook players can start streaming right away
- Verifies the merged file, then deletes the parts
- Remembers what it has merged, so it never processes a book twice

## Quick start

You need Docker and Docker Compose.

```bash
git clone https://github.com/theprinceofspace/binder.git
cd binder
cp .env.example .env
```

Edit `.env`:

1. Set `LIBRARY_PATH` to your audiobook folder
2. Set `PUID` and `PGID` to the user that owns your library (run `id your-username` to find them; Synology is usually `1026` and `100`)
3. Leave `DRY_RUN=true` for now

Start it:

```bash
docker compose up -d --build
docker logs -f binder
```

This uses the prebuilt image when it's available and otherwise builds it on your machine (a few minutes the first time).

The log lists every book Binder **would** merge, and every folder it skipped and why. When it looks right, set `DRY_RUN=false` in `.env` and run `docker compose up -d` again.

You can also get a readable summary at any time:

```bash
docker exec binder python3 /app/scan.py
```

## How Binder decides what to merge

Audiobook files are rarely tagged, so Binder looks at filenames. A folder is merged when it has at least 2 audio files that form a numbered sequence:

- The names are identical apart from their numbers: `01.mp3`, `02.mp3` · `Dune Part 1.m4b`, `Dune Part 2.m4b` · `Disc 1 Track 04.mp3`
- Or every name starts with a number, in order: `001 - Chapter One.mp3`, `002 - Roast Mutton.mp3`

A folder is **skipped** when:

- The files are numbered as different books: `Book 1 - ...`, `Book 2 - ...`, `Vol. 3`, `#4`
- The names don't share a numbering pattern: `Dune.m4b`, `The Hobbit.m4b`
- Some files have no number at all, such as `Opening Credits.mp3` (the play order would be a guess)
- The folder also has subfolders containing audio (usually an author or series folder)
- It already contains `<FolderName>.m4b`
- Files are still being copied or downloaded

When in doubt, Binder skips. Dry-run mode and `scan.py` show every skipped folder with its reason. To merge a skipped folder, rename its files into a numbered sequence; to keep Binder out of a folder, add its name to `IGNORE_DIRS`.

## Safety checks

Before deleting anything, Binder confirms that:

- Every part can be read (one bad file means the whole folder is skipped, so you never end up with a book missing a piece)
- The merged file is readable, and its length matches the parts combined (within 1% or 30 seconds)
- The merged file arrived intact in the book's folder

If any check fails, the originals are left alone and the failure is logged.

## Running on a Synology NAS

Over SSH:

```bash
mkdir -p /volume1/docker/binder && cd /volume1/docker/binder
curl -L https://github.com/theprinceofspace/binder/archive/refs/heads/main.tar.gz | tar xz --strip-components=1
cp .env.example .env
```

In `.env`, set `LIBRARY_PATH` (for example `/volume1/media/audiobooks`), `PUID=1026` and `PGID=100` (confirm with `id your-username`). Then run `docker compose up -d --build`, or use **Container Manager → Project → Create** and point it at the folder.

## Updating

```bash
docker compose pull
docker compose up -d
```

Your settings, history, and logs in `CONFIG_PATH` are kept.

## Settings

All settings live in `.env`. See [`.env.example`](.env.example) for comments.

| Setting | Default | What it does |
|---|---|---|
| `LIBRARY_PATH` | (required) | Your audiobook library on the host |
| `CONFIG_PATH` | `./config` | Where Binder keeps its log, history, and temp files (the included `config` folder) |
| `DRY_RUN` | `true` in `.env.example` | Report only; nothing is merged or deleted |
| `PUID` / `PGID` | `1000` | User and group Binder runs as |
| `SCAN_INTERVAL` | `3600` | Seconds between full rescans |
| `ENABLE_INOTIFY` | `true` | Watch for new files in real time |
| `STABILITY_SECONDS` | `300` | How long files must be unchanged before merging |
| `MIN_PARTS` | `2` | Minimum part files to merge a folder |
| `MAX_JOBS` | `2` | Parallel merges (keep at 1 or 2 on a NAS) |
| `MERGE_DISC_SUBFOLDERS` | `false` | Merge `CD 1` / `Disc 2` subfolders into one book |
| `FORCE_REPROCESS` | `false` | Reprocess folders even if marked done |
| `IGNORE_DIRS` | (none) | Extra folder names to skip, comma-separated |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |
| `LOG_KEEP_DAYS` | `14` | Days of daily logs to keep |

## Disc subfolders

Some books are organized like this:

```
Book Title/
  CD 1/
    track01.mp3
  CD 2/
    track01.mp3
```

Set `MERGE_DISC_SUBFOLDERS=true` to merge these into `Book Title/Book Title.m4b`. Emptied disc folders are removed.

## Fixing books bound before 1.0.1

Older versions saved each book's index at the end of the file, so some players download the whole
book before they start playing. One command fixes every book in your library that needs it:

```bash
docker compose exec -d binder python3 /app/fix_index.py
tail -f config/logs/fix_index.log
```

It checks every `.m4b` and `.m4a` (only the first few kilobytes, so that part is quick), then rewrites
just the ones with the index at the end. The audio is copied, not re-encoded. Each new copy must have the
same length, the same chapters and the same cover before it replaces the original; anything that doesn't
check out is left as it was. File dates and owners are kept, so your other apps don't see these as new books.

Each book takes about as long as copying it, so a big library can take a few hours. It's safe to stop and
run again: fixed books are skipped. Add `--dry-run` to only list what would be fixed.

## The scan helper

`scan.py` never changes anything:

```bash
# Everything Binder would merge, and everything it would skip
docker exec binder python3 /app/scan.py

# One folder
docker exec binder python3 /app/scan.py "/library/Author/Book Name"

# What has been processed
docker exec binder python3 /app/scan.py --status

# Forget a folder so it can be processed again
docker exec binder python3 /app/scan.py --reset "/library/Author/Book Name"
```

## Troubleshooting

**Permission denied.** `PUID`/`PGID` must match the user that owns your library. Run `id your-username` and update `.env`.

**"upper limit on inotify watches reached".** Large libraries can hit the system's watch limit. Raise it on the host:

```bash
echo fs.inotify.max_user_watches=524288 | sudo tee -a /etc/sysctl.conf
sudo sysctl -p
```

Or set `ENABLE_INOTIFY=false` and rely on periodic rescans.

**A folder isn't being merged.** Run `scan.py` on it to see the reason.

**A merge is slow.** Lossless merges are quick. If the parts use mixed formats, Binder re-encodes (logged as `merge_retry_transcode`), which takes much longer.

## Logs

Logs go to `docker logs binder` and to `CONFIG_PATH/logs/binder.log`, rotated daily. Each line is JSON; useful events:

| Event | Meaning |
|---|---|
| `scan_completed` | Scan finished, with candidate and skipped counts |
| `candidate_detected` | Folder queued for merging |
| `candidate_skipped` | Folder not merged, with the reason |
| `merge_succeeded` | Merge complete and verified |
| `merge_failed` | Merge failed; originals kept |
| `source_invalid` | A part couldn't be read; folder skipped |
| `cleanup_completed` | An original part was deleted |

## Building from source

`docker compose up -d --build` builds from the source in this folder. To always build locally and never use the prebuilt image, remove the `image:` line from `docker-compose.yml`.

## Notes

Binder merges files you already have. It doesn't download, convert DRM-protected books, or remove DRM.

## How this was built

I built Binder with Claude, an AI assistant, to solve a problem in my own library: audiobooks that arrive as dozens of separate files. I decided what it should do and tested it on my Synology NAS, and Claude wrote the code. We worked through the bugs together as they showed up on real books.

It has been merging books in my library every day since spring 2026. Before the public release it got a full safety review: merged files are checked before any originals are removed, and the index fix in 1.0.1 came from a problem a friend spotted in real use.

The full breakdown is in [ai-declaration.md](ai-declaration.md).

If something breaks or a book gets merged wrong, please [open an issue](https://github.com/theprinceofspace/binder/issues).

## License

[MIT](LICENSE). Binder builds on [m4b-tool](https://github.com/sandreas/m4b-tool) by sandreas.
