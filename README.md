# Cadence

Turn messy multi-file MP3 audiobooks into one Plex-ready `.m4b` — sorted first, then merged.
Self-hosted, Docker, LAN-only (no login — don't expose it to the internet).

## Install

Needs Docker Engine + Docker Compose v2 on a machine that can see your Plex library folders.

```bash
git clone https://github.com/cecildwarf/cadence.git
cd cadence
docker compose up -d --build
```

Then open `http://<server-ip>:8285` from any phone or PC on your home network.
The first-run wizard asks for your inbox and Plex library folders — pick them and you're done.
Or run `bash install.sh` instead of the `docker compose` line: same steps, with checks and a clear error if Docker is missing.

No `.env` file needed. Every setting has a working default (port `8285`, timezone UTC, user `1000:1000`).

## Update

```bash
cd cadence
bash update.sh
```

Or by hand: `git pull --ff-only && docker compose up -d --build`

This pulls the latest code from GitHub and rebuilds the container. Your settings, jobs, and logs in `./data` are kept. (`docker compose pull` does not update Cadence — the image is built locally, so `git pull` is what fetches the new version.) There is no Update button in the web UI — the container has no git repo in it.

## How to use

The tabs run in the order a book moves: Browse → Current book → Queue → Health check → Cleanup → Jobs → Logs → Settings.

1. **Browse** — pick book folders anywhere under the media root, not just the inbox. Browse starts in the inbox; ⬆ Up walks up to the media root, 📂 Change folder jumps to any folder (a Completed folder, the Plex library tree, Processed), and ▶ Process this folder turns the folder you are in — loose audio files, no subfolder needed — into one book. "Queue all in this folder" queues each subfolder as its own book. Your phone is a remote control; no file upload from it is needed. A folder that's already queued, building, or waiting for review can't be queued again — Cadence refuses it with "Already queued" and points at the Queue tab instead, so the same book never builds twice. A failed or cancelled book can be queued again.
2. **Review the order** (multi-file books) — auto-sort guesses the order and shows its confidence per file (green HIGH = confident in that file's position, from tags first, then filename disc/track numbers). A summary above the list totals high / medium / low and names exactly the unsure files — if it reads all-high, spot-check the first few and build without reading all 208. Fix order with ↑ ↓ buttons or drag, then confirm. Single-file books are validated first instead of skipping this step (see below). The chapter title on each file is what Plex shows as that chapter in the finished `.m4b` (it is not used for sorting); files default to Chapter 1, Chapter 2, … by position. Rename them all at once with 📖 Rename from book (real chapter titles from the metadata, when the book has a chapter list) or 🔢 Rename Chapter 1… (numbered fallback) — both show the full planned list to verify the order before you apply. Blank metadata fields are highlighted amber, so missing info is easy to spot. Errors never appear on the main pages — a past error used to sit at the top of every screen long after the failure. They live only in the Logs tab, where Recent errors lists each one with a ≤5-word summary ("Metadata lookup failed") plus the full message and everything needed to fix it.
3. **Build** — one `.m4b` with a chapter per file, tags and cover art. Watch the live progress bar in the Queue tab.
4. **Rescan Plex** — point Plex at the output folder as a **Music** library ("Prefer local metadata" on).

Nothing moves until the book is successfully in Plex — only then are the originals moved to `Processed/<Author>/<Book>/`, so you can re-process later. A failed, cancelled, held, or rejected book leaves its originals in the source folder.

**Health check:** after every build, the finished file is checked against the book's published length and chapter list. A file that looks wrong never reaches Plex — it waits in the Review folder until you approve it or reject it, from the 🩺 Health check tab.

**Single files:** every lone file is validated before it queues — probe, embedded title/author, cover, chapters. A complete `.m4b` (its own title + author + cover) is placed in its Plex folder as-is, no encode; a file with confirmed title/author that only needs converting queues directly; a file with missing metadata (or a lookup whose runtime doesn't match the file) goes to Current book to fix first. The narrator is best-effort, never a blocker — when several editions exist, the one whose runtime matches the file wins, so a re-recorded book gets the right narrator. Chapters are checked on every file, including `.m4b`s: the book's real chapter list is used when it fits the file, otherwise the file's own embedded chapters are kept — a single file is never flattened to one "Chapter 1".

**Cleanup:** the Cleanup tab lists processed originals whose finished `.m4b` is verified safe to delete, biggest first. Keep any you want, confirm, and it deletes the rest — only ever inside Processed.

## When the server is busy

Cadence works when it's quiet and backs off when it's not: if the server load tops 70% of its CPU cores, or Plex starts transcoding, queued books wait and a running encode pauses (its % freezes) until things have been quiet for 2 minutes — then it carries on where it stopped. Add your Plex URL + token in ⚙️ Settings (there's a Test button) so it can see transcodes; without them, load alone decides. The "Only run between" window in Settings is the backup — outside it, builds wait. It doesn't watch Tdarr or the GPU directly; Tdarr's load shows up in the server load anyway.

## Folders

One media mount: `MEDIA_ROOT` on the host is mounted at `/disks` in the container (default `MEDIA_ROOT=/disks`). Inbox, output, Processed, and Review are all folders under it.

Change any of them in ⚙️ Settings — no restart, as long as the new folder is under `/disks`. A folder outside it is rejected: a running container can't gain a new host folder, so changing `MEDIA_ROOT` itself needs `docker compose up -d` to recreate it. Settings shows a **Mounted folders** readout of what the container can actually see.

`.env` is optional overrides only — copy `.env.example` to `.env` only if you want to change a default (`MEDIA_ROOT`, `PORT`, `TZ`, `PUID`/`PGID`). The first-run wizard is the default path for folders.

Port `8285` by default. If it's taken, set `PORT=8286` in `.env` and restart.

## If it fails

A failed job says exactly why in the UI (file, step, ffmpeg error) — never just "something went wrong". For help, Logs tab → pick the job → **Copy log** → paste it in chat. Or on the server: `docker logs cadence --tail 50`.

Container restart-looping with `Permission denied: '/app/data/logs'`? The host `./data` folder was created owned by root — fix it with `docker compose down && sudo chown -R 1000:1000 ./data && docker compose up -d --build` (or just run `bash install.sh` / `bash update.sh` — they fix the ownership first).

## Develop / test

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest tests/ -q
```

Stack: Python 3.12 + Flask + mutagen + ffmpeg. No database — jobs are JSON files under `data/jobs/`.
