"""
Cadence — self-hosted audiobook tool (Bragi Books replacement).

Mobile-first, LAN-only web UI. The phone is a remote control, NOT a
file source: the app browses server-side folders anywhere under the
mounted media root (the inbox is just where Browse starts), so
there is no file upload from the phone in the main flow.

Workflows (all work end-to-end on phone AND desktop — no step is
desktop-only):
  Browse any folder -> auto-sort review/reorder -> metadata
  (ASIN / audnexus, editable) -> queue -> Build single .m4b ->
  HEALTH CHECK (against the metadata runtime/chapters) -> Plex tree,
  or the Review folder when the check holds the file for a human.

Health check: after every build, the finished .m4b is compared
against the metadata runtime and chapter list. A mismatch (wrong
total length, missing/short chapter, bad file count) does NOT go
to Plex — it goes to the Review folder and the job becomes
"needs_health_review" until you approve it or reject it.

Move timing — the rule: NOTHING moves until a book is
successfully in Plex. Originals move to Processed only after the
finished .m4b is placed in Plex (health pass, or approve from
Review). A failed, cancelled, held, or rejected book leaves its
source files exactly where they were, in the source folder.

Queue rules (also in cadence_queue.py, the UI and the README):
  * 1 audio file  -> auto-queued straight away (no sorting to do).
  * >1 files      -> organisation/review flow first.
  * 0 files       -> no job at all, clear message.
  * Bulk queueing creates one entry per book; the runner builds
    them ONE AT A TIME (never ffmpeg jobs in parallel).

First run: no paths are assumed. On first open (or if a saved path
later breaks) the setup wizard asks for the inbox (input) and
output (Plex audiobook library) folders, with a server-side folder
picker — no Linux path typing on a phone keyboard required.

Logging rule (non-negotiable): never silently fail. Every stage
logs with timestamp (local time + UTC), level, stage, job id and
per-file outcome. Any failure marks the job FAILED in the UI with
the exact reason shown — never "something went wrong", never a
partial job marked done. Logs live in data/logs/ (volume-mounted)
and are copyable from the Logs view on a phone.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import threading
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, render_template, request, Response, send_file

import backoff as backoff_mod
import batch_update as batch_mod
import plex_collections as plex_coll
import build as build_mod
import chapters as chapters_mod
import cleanup as cleanup_mod
import cadence_logging as flog
import cadence_queue as queue_mod
import health as health_mod
import metadata as meta_mod
import plex_output
import single_file as single_mod
from sort import auto_sort

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("CADENCE_DATA_DIR") or os.path.join(BASE_DIR, "data")
JOBS_DIR = os.path.join(DATA_DIR, "jobs")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")

def _env_int(name: str, default: int) -> int:
    """Int from the environment, or the default when unset/garbage."""
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


# No assumed paths: inbox/output come ONLY from the first-run
# prompt (saved to data/settings.json) or from the environment
# (.env) if the installer sets them. Empty until the user picks.
DEFAULTS = {
    "inbox_dir": os.environ.get("INBOX_DIR", ""),
    "output_dir": os.environ.get("OUTPUT_DIR", ""),
    # Processed folder: empty = <inbox>/Processed (set in first-run
    # or Settings; .env PROCESSED_DIR also works).
    "processed_dir": os.environ.get("PROCESSED_DIR", ""),
    # Review folder: empty = <inbox>/Review (set in first-run or
    # Settings; .env REVIEW_DIR also works). Health-held files go
    # here — it MUST be outside the Plex output library, so Plex
    # never scans a bad file.
    "review_dir": os.environ.get("REVIEW_DIR", ""),
    "temp_dir": os.environ.get("TEMP_DIR", os.path.join(DATA_DIR, "temp")),
    "bitrate": os.environ.get("AAC_BITRATE", "96k"),
    "audnexus_url": os.environ.get("AUDNEXUS_URL", "https://api.audnex.us"),
    # processed (default: move originals to Processed/<Author>/<Book>/)
    # or keep (leave originals in place). Originals are NEVER
    # deleted automatically at build time.
    "keep_originals": os.environ.get("KEEP_ORIGINALS", "processed"),
    "timezone": os.environ.get("TZ", "UTC"),
    # --- Server-busy backoff (see backoff.py) ----------------------
    # On by default: when the server gets busy (high host load, or
    # Plex transcoding), queued builds wait and a running encode is
    # frozen with SIGSTOP until things have been quiet for the
    # grace period. Plex fields are empty by default — until they
    # are filled in, load alone governs.
    "backoff_enabled": os.environ.get("BACKOFF_ENABLED", "1") not in ("0", "false", "False"),
    "load_threshold_pct": _env_int("LOAD_THRESHOLD_PCT", 70),
    "quiet_grace_seconds": _env_int("QUIET_GRACE_SECONDS", 120),
    "backoff_check_seconds": _env_int("BACKOFF_CHECK_SECONDS", 30),
    "plex_url": os.environ.get("PLEX_URL", ""),
    "plex_token": os.environ.get("PLEX_TOKEN", ""),
    # Optional backup window, "HH:MM"–"HH:MM" in the app timezone.
    # Empty = no window, run any time.
    "run_start": os.environ.get("RUN_START", ""),
    "run_end": os.environ.get("RUN_END", ""),
    # Batch-update categories: the named genres ("Fantasy; LitRPG"),
    # written into each book's Genre tag by the batch scan,
    # ";"-separated, merged with the genres already on the file.
    # Empty = the scan leaves Genre tags alone.
    "categories": os.environ.get("CATEGORIES", ""),
}

AUDIO_EXTS = {".mp3", ".m4a", ".m4b", ".flac", ".aac", ".ogg", ".wav", ".opus"}

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

flog.init_logging(DATA_DIR)
os.makedirs(JOBS_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)
# Prune orphaned per-job logs older than 30 days, once at startup.
# The global app.log is capped by rotation, but per-job logs were
# never deleted — not even when the job was cleared. Logs for jobs
# that still exist are never touched.
_pruned = flog.prune_job_logs(DATA_DIR)
if _pruned["deleted_count"]:
    flog.log_info(None, "startup",
                  f"Pruned {_pruned['deleted_count']} old orphaned "
                  f"job log(s).")


# ---------------------------------------------------------------------------
# Settings + first-run setup
# ---------------------------------------------------------------------------

def load_settings() -> dict:
    settings = dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        settings.update({k: v for k, v in saved.items() if v not in (None, "")})
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError) as exc:
        flog.log_error(None, "startup",
                       f"Settings file {SETTINGS_PATH} unreadable — using defaults. "
                       f"Exact error: {exc!r}")
    # Migrate the dead audnexus host: api.audnexus.com stopped
    # answering (empty replies; the container could not even resolve
    # it), and its /books?title= search route 404s on the current
    # API. The live host is api.audnex.us. A saved old URL in
    # settings.json would otherwise keep overriding the new default
    # forever, so it is rewritten here and logged.
    old_api = (settings.get("audnexus_url") or "").strip().rstrip("/")
    if old_api in ("https://api.audnexus.com", "http://api.audnexus.com",
                   "api.audnexus.com"):
        settings["audnexus_url"] = "https://api.audnex.us"
        flog.log_warn(None, "startup",
                      "audnexus_url pointed at the dead host "
                      "api.audnexus.com — moved to the live host "
                      "https://api.audnex.us (no API key needed).",
                      outcome="warning")
    # Migrate the old originals behaviour: 'move_done' is the old
    # name for 'processed'; 'delete' is no longer offered — originals
    # are never deleted automatically at build time, so an old
    # 'delete' setting becomes 'keep' (safest) and is logged.
    old_keep = settings.get("keep_originals")
    if old_keep == "move_done":
        settings["keep_originals"] = "processed"
    elif old_keep == "delete":
        settings["keep_originals"] = "keep"
        flog.log_warn(None, "startup",
                      "Old setting keep_originals='delete' is no longer "
                      "supported — originals are never deleted at build "
                      "time. Changed to 'keep'.", outcome="warning")
    elif old_keep not in ("processed", "keep"):
        settings["keep_originals"] = "processed"
    # Timezone: UI-saved settings win; an unknown name falls back
    # to UTC and is logged, never silently accepted.
    if not flog.set_timezone(settings.get("timezone") or "UTC"):
        flog.log_warn(None, "startup",
                      f"Unknown timezone {settings.get('timezone')!r} — using UTC.",
                      outcome="warning")
        settings["timezone"] = "UTC"
    return settings


def save_settings(settings: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(SETTINGS_PATH, "w", encoding="utf-8") as fh:
        json.dump(settings, fh, indent=2)


def _mask_token(token: str) -> str:
    """Plex token as shown to the UI / API: last 4 chars only,
    or '' when none is set. The full token is never returned by
    an endpoint and never written to a log."""
    tok = (token or "").strip()
    if not tok:
        return ""
    if len(tok) <= 4:
        return "••••••••"
    return "••••" + tok[-4:]


def _public_settings(settings: dict | None = None) -> dict:
    """Settings safe to send to a browser: the Plex token masked,
    plus a flag saying whether one is set at all."""
    s = dict(settings if settings is not None else SETTINGS)
    s["plex_token"] = _mask_token(s.get("plex_token") or "")
    s["plex_token_set"] = bool((settings if settings is not None
                                else SETTINGS).get("plex_token"))
    return s


def _redacted_settings_for_log(settings: dict | None = None) -> dict:
    """Settings safe to write to the log: token replaced, not masked."""
    s = dict(settings if settings is not None else SETTINGS)
    s["plex_token"] = "<set>" if s.get("plex_token") else "<not set>"
    return s


SETTINGS = load_settings()
STARTUP_ERRORS: list[dict] = []


def _processed_dir(settings: dict | None = None) -> str:
    """The Processed folder: the configured path, or
    <inbox>/Processed when nothing is configured."""
    s = settings or SETTINGS
    custom = (s.get("processed_dir") or "").strip()
    if custom:
        return custom
    inbox = (s.get("inbox_dir") or "").strip()
    return os.path.join(inbox, "Processed") if inbox else ""


def _review_dir(settings: dict | None = None) -> str:
    """The Review folder: the configured path, or <inbox>/Review
    when nothing is configured. Health-held files live here, next
    to Processed and outside the Plex output library."""
    s = settings or SETTINGS
    custom = (s.get("review_dir") or "").strip()
    if custom:
        return custom
    inbox = (s.get("inbox_dir") or "").strip()
    return os.path.join(inbox, "Review") if inbox else ""


def _is_inside(base: str, path: str) -> bool:
    """True when path resolves inside base (path-traversal guard)."""
    if not base or not path:
        return False
    base_real = os.path.realpath(base)
    target = os.path.realpath(path)
    return os.path.commonpath([base_real, target]) == base_real


# ---------------------------------------------------------------------------
# Mounted folders — what the container can actually see
# ---------------------------------------------------------------------------
# The honest Docker answer to "can I change folder mappings from
# Settings?": NO, not for new host folders — a running container
# cannot gain a new host bind-mount from inside itself; mounts are
# fixed at `docker compose up` time. What CAN change live in
# Settings is which subfolder *inside an already-mounted parent*
# the app uses. So the container mounts ONE media parent
# (MOUNTED_ROOT, e.g. the container's media mount point — see
# docker-compose.yml, MEDIA_ROOT on the host) and every media path
# must live under it. MOUNTED_ROOT is unset when the app runs
# without Docker (dev / tests), in which case there is no mount
# restriction to enforce.
MOUNT_NOT_MOUNTED_MSG = (
    "That folder isn't mounted into the container. Add it under "
    "MEDIA_ROOT on the host — change MEDIA_ROOT in .env and run "
    "`docker compose up -d`, then pick it here."
)


def mounted_root() -> str:
    """Container-side media parent, or '' when the app runs
    without Docker and no mount restriction applies."""
    root = os.environ.get("MOUNTED_ROOT", "").strip()
    return os.path.realpath(root) if root else ""


def mount_error(path: str) -> str | None:
    """Error message when path is outside the mounted media root,
    or None when the path is fine (inside the root, or no root is
    configured). Empty paths are the caller's problem, not this
    check's — they get their own 'choose a folder' error."""
    root = mounted_root()
    if not root or not (path or "").strip():
        return None
    if _is_inside(root, path):
        return None
    return f"{MOUNT_NOT_MOUNTED_MSG} ({path} is outside {root}.)"


def _proc_mount_source(path: str) -> str | None:
    """Device/source backing a mount point, from /proc/mounts
    (Linux containers). None when unavailable — never raises."""
    try:
        target = os.path.realpath(path)
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and os.path.realpath(parts[1]) == target:
                    return parts[0]
    except OSError:
        pass
    return None


def mount_info() -> list[dict]:
    """Live readout of what the container can actually see: the
    mounted media root (when configured) and the app-data folder.
    Used by Settings so a wrong path is visible before a job
    fails against it."""
    info: list[dict] = []
    root = mounted_root()
    if root:
        info.append({"label": "Media root",
                     "path": root,
                     "source": _proc_mount_source(root),
                     "exists": os.path.isdir(root),
                     "readable": os.access(root, os.R_OK),
                     "writable": os.access(root, os.W_OK)})
    info.append({"label": "App data",
                 "path": os.path.realpath(DATA_DIR),
                 "source": _proc_mount_source(DATA_DIR),
                 "exists": os.path.isdir(DATA_DIR),
                 "readable": os.access(DATA_DIR, os.R_OK),
                 "writable": os.access(DATA_DIR, os.W_OK)})
    return info


def validate_paths(inbox: str, output: str, create_output: bool = False) -> list[dict]:
    """Validate the two paths. Returns a list of {field, message}
    errors (empty = valid). Never raises. If create_output is True,
    a missing output folder is created when its parent allows it."""
    errors: list[dict] = []
    inbox = (inbox or "").strip()
    output = (output or "").strip()
    # Mount check first: a path the container cannot see is the
    # most useful error — existence/permissions after that are
    # moot, and a missing folder must never be created outside
    # the mounted root.
    for field, value in (("inbox_dir", inbox), ("output_dir", output)):
        err = mount_error(value)
        if err:
            errors.append({"field": field, "message": err})
    if errors:
        return errors
    if not inbox:
        errors.append({"field": "inbox_dir",
                       "message": "Choose an inbox folder."})
    elif not os.path.isdir(inbox):
        errors.append({"field": "inbox_dir",
                       "message": f"Inbox folder does not exist: {inbox}."})
    elif not os.access(inbox, os.R_OK):
        errors.append({"field": "inbox_dir",
                       "message": f"Inbox folder is not readable: {inbox}."})
    if not output:
        errors.append({"field": "output_dir",
                       "message": "Choose a Plex library folder."})
    elif not os.path.isdir(output):
        parent = os.path.dirname(output.rstrip("/")) or "/"
        if create_output and os.path.isdir(parent) and os.access(parent, os.W_OK):
            try:
                os.makedirs(output, exist_ok=True)
            except OSError as exc:
                errors.append({"field": "output_dir",
                               "message": f"Could not create output folder "
                                          f"{output}: {exc}"})
        else:
            errors.append({"field": "output_dir",
                           "message": f"Output folder does not exist: {output}. "
                                      f"Pick an existing folder, or tick "
                                      f"'Create output folder if missing'."})
    elif not os.access(output, os.W_OK):
        errors.append({"field": "output_dir",
                       "message": f"Output folder is not writable: {output}."})
    return errors


def settings_path_errors(settings: dict | None = None) -> list[dict]:
    """Path errors for the current settings (no creation attempt).

    The Processed folder only errors when explicitly configured and
    unusable; when unset it defaults to <inbox>/Processed, which is
    created on demand at build time."""
    s = settings or SETTINGS
    errors = validate_paths(s.get("inbox_dir", ""), s.get("output_dir", ""))
    # Custom Processed / Review folders must also live under the
    # mounted media root — a path outside it can never be reached
    # by the running container, however valid it looks on the host.
    for field in ("processed_dir", "review_dir"):
        custom = (s.get(field) or "").strip()
        err = mount_error(custom)
        if err:
            errors.append({"field": field, "message": err})
    processed = (s.get("processed_dir") or "").strip()
    if processed and not os.path.isdir(processed):
        parent = os.path.dirname(processed.rstrip("/")) or "/"
        if not (os.path.isdir(parent) and os.access(parent, os.W_OK)):
            errors.append({"field": "processed_dir",
                           "message": f"Processed folder cannot be created: "
                                      f"{processed} (parent folder is missing "
                                      f"or not writable)."})
    review = (s.get("review_dir") or "").strip()
    if review and not os.path.isdir(review):
        parent = os.path.dirname(review.rstrip("/")) or "/"
        if not (os.path.isdir(parent) and os.access(parent, os.W_OK)):
            errors.append({"field": "review_dir",
                           "message": f"Review folder cannot be created: "
                                      f"{review} (parent folder is missing "
                                      f"or not writable)."})
    # A Review folder inside the Plex output tree would let Plex
    # scan health-held files — refuse that configuration outright.
    output = (s.get("output_dir") or "").strip()
    if review and output and _is_inside(output, review):
        errors.append({"field": "review_dir",
                       "message": "Review folder must be outside the Plex "
                                  f"library folder ({output})."})
    return errors


def setup_status(settings: dict | None = None) -> dict:
    """First-run / broken-path status. setup_required is True when
    no paths are saved yet, or a saved path is missing/unusable —
    the UI then shows the setup wizard / banner, never silently
    fails a job against a wrong default."""
    errors = settings_path_errors(settings)
    tz = (settings or SETTINGS).get("timezone") or "UTC"
    try:
        ZoneInfo(tz)
    except Exception:
        errors.append({"field": "timezone",
                       "message": f"Unknown timezone: {tz} — pick a valid name."})
    return {"setup_required": bool(errors), "setup_errors": errors}


def run_startup_checks() -> list[dict]:
    """Check everything the app needs at boot; log + surface in UI.

    Bad paths, missing ffmpeg/ffprobe and unwritable output dirs
    are shown in the UI banner, not just in the container log.
    """
    errors: list[dict] = []
    s = SETTINGS

    for err in settings_path_errors():
        errors.append({"code": "bad_path", "path": err["field"],
                       "message": err["message"]})
        flog.log_error(None, "startup", err["message"], outcome="FAIL")
    if not settings_path_errors():
        flog.log_info(None, "startup",
                      f"Paths OK: inbox={s['inbox_dir']} output={s['output_dir']}",
                      outcome="pass")

    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            errors.append({"code": "missing_tool", "path": tool,
                           "message": f"{tool} not found in PATH — install ffmpeg."})
            flog.log_error(None, "startup", f"Missing tool: {tool}", outcome="FAIL")
        else:
            flog.log_info(None, "startup", f"{tool} found: {shutil.which(tool)}", outcome="pass")

    try:
        os.makedirs(s["temp_dir"], exist_ok=True)
        probe_file = os.path.join(s["temp_dir"], ".write-test")
        with open(probe_file, "w") as fh:
            fh.write("ok")
        os.remove(probe_file)
    except OSError as exc:
        errors.append({"code": "temp_unwritable", "path": s["temp_dir"],
                       "message": f"TEMP_DIR {s['temp_dir']} is not writable: {exc}"})
        flog.log_error(None, "startup", f"TEMP_DIR unwritable: {s['temp_dir']}: {exc}", outcome="FAIL")

    flog.log_info(None, "startup",
                  f"Startup checks finished: {len(errors)} error(s)",
                  outcome="FAIL" if errors else "pass",
                  extra={"errors": errors})
    return errors


STARTUP_ERRORS = run_startup_checks()


# ---------------------------------------------------------------------------
# Job persistence
# ---------------------------------------------------------------------------

def job_path(job_id: str) -> str:
    return os.path.join(JOBS_DIR, f"{job_id}.json")


def save_job(job: dict) -> None:
    os.makedirs(JOBS_DIR, exist_ok=True)
    with open(job_path(job["id"]), "w", encoding="utf-8") as fh:
        json.dump(job, fh, indent=2)


def _update_job(job_id: str, **fields) -> dict | None:
    """Persist fields onto the FRESH job record and return it.

    Always load-then-save: a long-running build holds a stale local
    copy, and a blind save_job() of that copy would clobber fields
    another thread/request changed meanwhile (notably
    cancel_requested, set by the Cancel button)."""
    job = load_job(job_id)
    if job is None:
        return None
    job.update(fields)
    save_job(job)
    return job


def load_job(job_id: str) -> dict | None:
    try:
        with open(job_path(job_id), encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def list_jobs() -> list[dict]:
    jobs = []
    try:
        names = os.listdir(JOBS_DIR)
    except FileNotFoundError:
        return []
    for name in sorted(names, reverse=True):
        if name.endswith(".json"):
            job = load_job(name[:-5])
            if job:
                jobs.append(job)
    jobs.sort(key=lambda j: j.get("created", ""), reverse=True)
    return jobs


def _remove_downloaded_cover_temp(path: str | None, job_id: str,
                                  temp_dir: str) -> None:
    """Remove a job's downloaded cover from temp, if it is exactly
    that job's temp file. By the time a runner exits, the cover has
    been embedded and/or copied beside the output (or into Review
    for a held book, where Approve reads that copy) — the temp
    original has no further use in any end state. The exact-path
    check means a sibling cover from the source folder, which the
    direct-place path also passes around as ``cover_path``, can
    never be deleted here."""
    if not path:
        return
    expected = os.path.join(temp_dir, f"{job_id}-cover.jpg")
    if os.path.normpath(path) != os.path.normpath(expected):
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        flog.log_warn(job_id, "build",
                      f"Could not remove downloaded cover temp "
                      f"{path}: {exc}")


def fail_job(job: dict, reason: str, stage: str = "build") -> dict:
    """Mark a job FAILED with the exact reason — never generic."""
    job["status"] = "failed"
    job["stage"] = "failed"
    job["error"] = reason
    job["failed_at"] = datetime.now(timezone.utc).isoformat()
    save_job(job)
    flog.log_error(job["id"], stage, f"Job FAILED: {reason}", outcome="FAIL")
    return job


def _with_live_position(job: dict) -> dict:
    """Attach the live queue position (#1, #2, …) to a queued /
    building job; None for anything not in the build queue."""
    if job.get("status") in ("queued", "building"):
        ordered = _queue_order()
        for i, j in enumerate(ordered):
            if j["id"] == job["id"]:
                job["queue_position"] = i + 1
                return job
    job["queue_position"] = job.get("queue_position")
    return job


# ---------------------------------------------------------------------------
# Queue — one build at a time, real progress, cancel / clear
# ---------------------------------------------------------------------------

QUEUE_POLL_SECONDS = 1.0   # tests may raise this to freeze the runner
QUEUE_RUNNER_ENABLED = True
_runner_thread: threading.Thread | None = None
_procs: dict[str, object] = {}
_procs_lock = threading.Lock()
_progress_cache: dict[str, tuple[int, str]] = {}


def _queue_order() -> list[dict]:
    """Queued + building jobs, oldest first — the build order."""
    active = [j for j in list_jobs() if j.get("status") in ("queued", "building")]
    active.sort(key=lambda j: j.get("created", ""))
    return active


def _refresh_queue_positions() -> None:
    """Persist #1, #2, … onto the queued/building job records."""
    for i, job in enumerate(_queue_order()):
        if job.get("queue_position") != i + 1:
            job["queue_position"] = i + 1
            save_job(job)


def _set_progress(job_id: str, pct: int, stage: str, force: bool = False) -> None:
    """Persist real progress on the job record (page reloads keep
    it). Writes are throttled to actual changes; stage changes and
    25% milestones are logged so the log shows the job working."""
    pct = int(max(0, min(100, pct)))
    cache = _progress_cache.get(job_id)
    if cache == (pct, stage) and not force:
        return
    job = load_job(job_id)
    if job is None:
        return
    old_pct = int(job.get("progress_pct") or 0)
    old_stage = job.get("stage") or ""
    # Progress never goes backwards within one job (except a reset).
    if pct < old_pct and not force:
        pct = old_pct
    job["progress_pct"] = pct
    job["stage"] = stage
    save_job(job)
    _progress_cache[job_id] = (pct, stage)
    if stage != old_stage:
        flog.log_info(job_id, "progress",
                      f"Stage: {queue_mod.stage_label(stage)} ({pct}%)",
                      outcome="success")
    elif pct // 25 != old_pct // 25 and pct not in (0, 100):
        flog.log_info(job_id, "progress",
                      f"Progress milestone: {pct}% — {queue_mod.stage_label(stage)}")


def _set_job_status(job_id: str, status: str, stage: str, pct: int) -> None:
    job = load_job(job_id)
    if job is None:
        return
    job["status"] = status
    job["stage"] = stage
    job["progress_pct"] = int(max(0, min(100, pct)))
    save_job(job)
    _progress_cache[job_id] = (job["progress_pct"], stage)


def _is_cancel_requested(job_id: str) -> bool:
    job = load_job(job_id)
    return bool(job and job.get("cancel_requested"))


def _register_proc(job_id: str, proc) -> None:
    with _procs_lock:
        if proc is None:
            _procs.pop(job_id, None)
        else:
            _procs[job_id] = proc


def _mark_cancelled(job_id: str, reason: str) -> bool:
    """Mark a job Cancelled (NOT failed, NOT done). Returns False
    if the job was already finished."""
    job = load_job(job_id)
    if job is None or job.get("status") in ("done", "failed", "cancelled"):
        return False
    job["status"] = "cancelled"
    job["stage"] = "cancelled"
    job["cancelled_reason"] = reason
    job["finished_at"] = datetime.now(timezone.utc).isoformat()
    save_job(job)
    _progress_cache.pop(job_id, None)
    flog.log_info(job_id, "queue", f"Job CANCELLED: {reason}", outcome="success")
    _refresh_queue_positions()
    return True


def _cancel_job(job_id: str) -> tuple[bool, str]:
    """Cancel / clear a queued or running job.

    Queued (or still in review): marked Cancelled immediately.
    Building: a cancel is requested, the live ffmpeg process is
    stopped, and the runner marks it Cancelled and deletes any
    partial output. Finished jobs: nothing to cancel.
    Returns (ok, message)."""
    job = load_job(job_id)
    if job is None:
        return False, f"Job {job_id} not found."
    status = job.get("status")
    if status in ("done", "failed", "cancelled", "rejected"):
        return False, f"Job is already {status} — nothing to cancel."
    if status == "needs_health_review":
        return False, ("Job is waiting in Review — use Approve or Reject "
                       "there instead; cancelling would leave the held "
                       "file with no decision.")
    if status == "building":
        job["cancel_requested"] = True
        save_job(job)
        with _procs_lock:
            proc = _procs.get(job_id)
        if proc is not None:
            try:
                # A paused encode is SIGSTOPped: a SIGTERM alone
                # would sit pending until it is thawed, so thaw it
                # first, then stop it.
                if job.get("paused"):
                    proc.send_signal(signal.SIGCONT)
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass
        flog.log_info(job_id, "queue",
                      "Cancel requested for running job — stopping the "
                      "encode and deleting any partial output.",
                      outcome="success")
        return True, "Cancelling — the running encode is being stopped."
    _mark_cancelled(job_id, "Cancelled by user before it started.")
    return True, "Cancelled."


def _remove_job(job_id: str) -> tuple[bool, str]:
    """Clear a job from the queue / job list. A running job must be
    cancelled first (409). Never deletes source files or finished
    Plex output — only the job record itself. The per-job log file
    is kept on disk as an audit trail."""
    job = load_job(job_id)
    if job is None:
        return False, f"Job {job_id} not found."
    if job.get("status") == "building":
        return False, "Job is building right now — Cancel it first, then clear it."
    if job.get("status") == "needs_health_review":
        return False, ("Job is waiting in Review — Approve it (places the "
                       "file in Plex) or Reject it (deletes the held file) "
                       "there instead. Clearing the record would orphan "
                       "the held file.")
    title = (job.get("metadata") or {}).get("title") or job.get("folder", job_id)
    try:
        os.remove(job_path(job_id))
    except FileNotFoundError:
        pass
    except OSError as exc:
        return False, f"Could not remove job {job_id}: {exc}"
    _progress_cache.pop(job_id, None)
    flog.log_info(None, "queue",
                  f"Job removed from queue: {job_id} "
                  f"('{title}', was {job.get('status')}). "
                  f"Source files and finished Plex output were NOT touched.",
                  outcome="success")
    _refresh_queue_positions()
    return True, f"Removed '{title}' from the queue."


def _enqueue_job(job: dict) -> dict:
    """Put a job in the build queue (status queued, position set),
    log it, and make sure the runner is going."""
    job["status"] = "queued"
    job["stage"] = "queued"
    job["progress_pct"] = 0
    job["error"] = ""
    job["cancel_requested"] = False
    save_job(job)
    _refresh_queue_positions()
    job = load_job(job["id"]) or job
    title = (job.get("metadata") or {}).get("title") or job.get("folder", job["id"])
    flog.log_info(job["id"], "queue",
                  f"Queued #{job.get('queue_position')} (one at a time): "
                  f"'{title}' — {len(job.get('files') or [])} file(s).",
                  outcome="success")
    _ensure_runner()
    return job


def _ensure_runner() -> None:
    global _runner_thread
    if _runner_thread is not None and _runner_thread.is_alive():
        return
    _runner_thread = threading.Thread(target=_queue_loop, daemon=True,
                                      name="cadence-queue-runner")
    _runner_thread.start()


def _queue_loop() -> None:
    """Runner: take the oldest queued job, build it, then the next.
    One build at a time — never parallel ffmpeg. Never dies on an
    unexpected error (logs it and retries)."""
    while True:
        try:
            if QUEUE_RUNNER_ENABLED:
                ordered = _queue_order()
                nxt = next((j for j in ordered if j.get("status") == "queued"), None)
                if nxt is not None:
                    if _is_cancel_requested(nxt["id"]):
                        _mark_cancelled(nxt["id"],
                                        "Cancel requested while queued.")
                    else:
                        ok, gate_reason = _start_gate()
                        if not ok:
                            _note_waiting(nxt["id"], gate_reason)
                            time.sleep(QUEUE_POLL_SECONDS)
                            continue
                        _clear_waiting(nxt["id"])
                        _set_job_status(nxt["id"], "building", "scanning", 0)
                        if nxt.get("direct_place"):
                            _place_direct(nxt["id"])
                        else:
                            _run_build(nxt["id"])
                    _refresh_queue_positions()
                    continue
            time.sleep(QUEUE_POLL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — the runner must not die
            flog.log_error(None, "queue",
                           f"Queue runner error (will retry): {exc!r}",
                           outcome="FAIL")
            time.sleep(QUEUE_POLL_SECONDS)


def _requeue_interrupted_builds() -> None:
    """A restart mid-build must not wedge the queue: jobs left in
    'building' with no runner go back to 'queued'."""
    for job in list_jobs():
        if job.get("status") == "building":
            job["status"] = "queued"
            job["stage"] = "queued"
            job["progress_pct"] = 0
            job["cancel_requested"] = False
            # A restart kills any live ffmpeg process, so a paused
            # flag from before the restart would be a lie.
            job["paused"] = False
            job["paused_reason"] = ""
            job["wait_reason"] = ""
            save_job(job)
            flog.log_warn(job["id"], "queue",
                          "Build was interrupted by a restart — "
                          "re-queued instead of stuck on 'building'.",
                          outcome="warning")


_requeue_interrupted_builds()
_ensure_runner()


# ---------------------------------------------------------------------------
# Server-busy backoff — work when quiet, pause when busy (see backoff.py)
# ---------------------------------------------------------------------------
# The monitor thread checks the host load (+ Plex transcodes, when
# configured) every backoff_check_seconds and keeps the latest
# verdict in _SERVER_STATUS, which the queue loop and the UI read.
# It never touches a job record on every tick — only on real
# transitions (pause / resume / gate), so the log stays readable.
_SERVER_STATUS: dict = {
    "busy": False, "reason": "", "quiet": True,
    "load1": None, "cores": None, "load_pct": None,
    "mem_available_pct": None, "load_summary": "",
    "plex_sessions": None, "plex_transcodes": None, "plex_ok": None,
    "schedule_active": True, "updated_at": None,
}
_server_status_lock = threading.Lock()
_backoff_state = backoff_mod.BackoffState()
_backoff_thread: threading.Thread | None = None
_plex_warn_logged = False
_load_warn_logged = False


def _server_status_snapshot() -> dict:
    with _server_status_lock:
        return dict(_SERVER_STATUS)


def _run_window_ok(now=None) -> tuple[bool, str]:
    """The optional backup schedule: True when inside the run
    window (or when no window is set). Timezone-aware, uses the
    app timezone; a window crossing midnight works."""
    start = (SETTINGS.get("run_start") or "").strip()
    end = (SETTINGS.get("run_end") or "").strip()
    if not start or not end:
        return True, ""
    try:
        tz = ZoneInfo(SETTINGS.get("timezone") or "UTC")
    except Exception:
        tz = timezone.utc
    now = now or datetime.now(tz)
    if backoff_mod.in_run_window(now, start, end):
        return True, ""
    return False, f"outside run hours {start}–{end} ({SETTINGS.get('timezone') or 'UTC'})"


def _start_gate() -> tuple[bool, str]:
    """May the next queued job start? No while the server is busy
    or outside the run window — the job stays queued with the
    reason shown in the UI. Load rules still apply inside the
    window; if load detection is unavailable, the schedule alone
    governs."""
    if not SETTINGS.get("backoff_enabled", True):
        ok, why = _run_window_ok()
        return (True, "") if ok else (False, f"Waiting — {why}")
    status = _server_status_snapshot()
    if status.get("busy"):
        return False, f"Waiting — server busy ({status.get('reason') or 'high load'})"
    ok, why = _run_window_ok()
    if not ok:
        return False, f"Waiting — {why}"
    return True, ""


def _note_waiting(job_id: str, reason: str) -> None:
    """Stamp the wait reason on the queued job — once per change,
    not once per second, so the log doesn't fill up while waiting."""
    job = load_job(job_id)
    if job is None or job.get("wait_reason") == reason:
        return
    _update_job(job_id, wait_reason=reason)
    flog.log_info(job_id, "backoff",
                  f"Not starting yet: {reason}. Job stays queued; "
                  f"it starts automatically when things quiet down.",
                  outcome="warning")


def _clear_waiting(job_id: str) -> None:
    job = load_job(job_id)
    if job is not None and job.get("wait_reason"):
        _update_job(job_id, wait_reason="")


def _pause_job(job_id: str, reason: str) -> bool:
    """Freeze the live ffmpeg encode with SIGSTOP. The partial
    .m4b stays on disk and ffmpeg resumes exactly where it stopped
    on SIGCONT — the job is NOT failed, NOT cancelled, and its %
    simply freezes. Returns False when no live process exists
    (job is between stages, not encoding yet)."""
    with _procs_lock:
        proc = _procs.get(job_id)
    if proc is None:
        return False
    try:
        if proc.poll() is not None:
            return False
        proc.send_signal(signal.SIGSTOP)
    except Exception as exc:
        flog.log_warn(job_id, "backoff",
                      f"Could not pause the encode (SIGSTOP failed: {exc}) — "
                      f"letting it finish instead.",
                      outcome="warning")
        return False
    grace = int(SETTINGS.get("quiet_grace_seconds") or 120)
    _update_job(job_id, paused=True, paused_reason=reason,
                paused_at=datetime.now(timezone.utc).isoformat())
    flog.log_info(job_id, "backoff",
                  f"Paused — server busy: {reason}. Encode frozen "
                  f"(SIGSTOP); partial output kept, job NOT failed. "
                  f"Resumes automatically after {grace}s quiet.",
                  outcome="warning")
    return True


def _resume_job(job_id: str) -> bool:
    """Thaw a paused encode with SIGCONT — it picks up exactly
    where it stopped."""
    with _procs_lock:
        proc = _procs.get(job_id)
    if proc is None:
        # Process is gone (restart / finished meanwhile): just
        # clear the flag so the job isn't stuck showing paused.
        _update_job(job_id, paused=False, paused_reason="")
        return False
    try:
        if proc.poll() is not None:
            _update_job(job_id, paused=False, paused_reason="")
            return False
        proc.send_signal(signal.SIGCONT)
    except Exception as exc:
        flog.log_warn(job_id, "backoff",
                      f"Could not resume the encode (SIGCONT failed: {exc}) — "
                      f"the job stays paused; cancel it and re-queue if needed.",
                      outcome="warning")
        return False
    _update_job(job_id, paused=False, paused_reason="")
    flog.log_info(job_id, "backoff",
                  "Resumed — server quiet again. Encode continuing "
                  "from where it stopped.",
                  outcome="success")
    return True


def _backoff_tick() -> None:
    """One check: load + Plex -> busy verdict -> pause/resume.
    Called by the monitor thread every backoff_check_seconds."""
    global _plex_warn_logged, _load_warn_logged
    enabled = bool(SETTINGS.get("backoff_enabled", True))
    if not enabled:
        with _server_status_lock:
            _SERVER_STATUS.update({"busy": False, "reason": "",
                                   "quiet": True, "load_summary": "",
                                   "updated_at": datetime.now(timezone.utc).isoformat()})
        # Switched off mid-pause: thaw anything frozen, or it would
        # sit paused forever with no monitor left to resume it.
        for job in [j for j in _queue_order() if j.get("status") == "building"]:
            if job.get("paused"):
                _resume_job(job["id"])
        _backoff_state.paused = False
        _backoff_state.quiet_since = None
        _backoff_state.consecutive_busy = 0
        return
    reasons: list[str] = []
    load = None
    try:
        load = backoff_mod.read_host_load()
        _load_warn_logged = False
    except OSError as exc:
        if not _load_warn_logged:
            flog.log_warn(None, "backoff",
                          f"Could not read host load (/proc unavailable: {exc}) — "
                          f"backoff falls back to Plex sessions only.",
                          outcome="warning")
            _load_warn_logged = True
    if load is not None:
        busy, why = backoff_mod.load_is_busy(
            load, float(SETTINGS.get("load_threshold_pct") or 70))
        if busy:
            reasons.append(why)
    plex_sessions = plex_transcodes = None
    plex_ok = None
    plex_url = (SETTINGS.get("plex_url") or "").strip()
    if plex_url:
        plex = backoff_mod.fetch_plex_sessions(
            plex_url, SETTINGS.get("plex_token") or "")
        plex_ok = bool(plex.get("ok"))
        plex_sessions = plex.get("sessions") if plex_ok else None
        plex_transcodes = plex.get("transcodes") if plex_ok else None
        if plex_ok:
            _plex_warn_logged = False
            busy, why = backoff_mod.plex_is_busy(plex)
            if busy:
                reasons.append(why)
        elif not _plex_warn_logged:
            flog.log_warn(None, "backoff",
                          f"Plex check failed ({plex.get('error')}) — "
                          f"ignoring Plex for now, load signal still governs.",
                          outcome="warning")
            _plex_warn_logged = True
    busy = bool(reasons)
    reason = "; ".join(reasons)
    window_ok, _why = _run_window_ok()
    action = _backoff_state.update(busy, reason, time.monotonic())
    was_busy = _server_status_snapshot().get("busy")
    with _server_status_lock:
        _SERVER_STATUS.update({
            "busy": busy, "reason": reason, "quiet": not busy,
            "load1": load.get("load1") if load else None,
            "cores": load.get("cores") if load else None,
            "load_pct": load.get("load_pct") if load else None,
            "mem_available_pct": load.get("mem_available_pct") if load else None,
            "load_summary": backoff_mod.describe_load(load) if load else "",
            "plex_sessions": plex_sessions,
            "plex_transcodes": plex_transcodes,
            "plex_ok": plex_ok,
            "schedule_active": window_ok,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
    if busy and not was_busy:
        flog.log_info(None, "backoff",
                      f"Server busy: {reason} — new builds wait, a running "
                      f"encode pauses.",
                      outcome="warning")
    elif not busy and was_busy:
        flog.log_info(None, "backoff",
                      "Server quiet again — builds resume once the quiet "
                      "grace period has passed.",
                      outcome="success")
    if action == "pause":
        building = [j for j in _queue_order() if j.get("status") == "building"]
        paused_any = False
        for job in building:
            if _pause_job(job["id"], reason):
                paused_any = True
        if building and not paused_any:
            flog.log_info(None, "backoff",
                          f"Server busy ({reason}) — a build is between "
                          f"stages, so there is no encode to freeze yet; "
                          f"it pauses as soon as ffmpeg starts.",
                          outcome="warning")
    elif action == "resume":
        for job in [j for j in _queue_order() if j.get("status") == "building"]:
            if job.get("paused"):
                _resume_job(job["id"])
    elif action == "hold" and busy:
        # Already paused from an earlier busy spell, but a new
        # encode has started since (e.g. backoff was off when it
        # began): freeze it too — "hold" must not leave a fresh
        # encode running through a busy period.
        for job in [j for j in _queue_order() if j.get("status") == "building"]:
            if not job.get("paused"):
                _pause_job(job["id"], reason)


def _backoff_loop() -> None:
    """Monitor thread: check, then sleep. Never dies on an error."""
    while True:
        try:
            _backoff_tick()
        except Exception as exc:  # noqa: BLE001 — the monitor must not die
            flog.log_error(None, "backoff",
                           f"Backoff check failed (will retry): {exc!r}",
                           outcome="FAIL")
        interval = int(SETTINGS.get("backoff_check_seconds") or 30)
        time.sleep(max(10, interval))


# The monitor starts with the server (see __main__ below), not at
# import — importing this module for tests must not start a thread
# that freezes test encodes on a busy sandbox.
def _ensure_backoff() -> None:
    global _backoff_thread
    if _backoff_thread is not None and _backoff_thread.is_alive():
        return
    _backoff_thread = threading.Thread(target=_backoff_loop, daemon=True,
                                       name="cadence-backoff-monitor")
    _backoff_thread.start()


# ---------------------------------------------------------------------------
# Scanning / tags
# ---------------------------------------------------------------------------

def read_tags(path: str) -> dict:
    """Embedded track/disc numbers via mutagen. Never raises."""
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(path, easy=True)
        if audio is None:
            return {}
        def _num(key):
            vals = audio.get(key) or []
            if not vals:
                return None
            try:
                return int(str(vals[0]).split("/")[0])
            except (ValueError, IndexError):
                return None
        return {"track": _num("tracknumber"), "disc": _num("discnumber")}
    except Exception as exc:  # noqa: BLE001 — a tag read must never kill a scan
        flog.log_warn(None, "scan", f"Could not read tags from {path}: {exc!r}")
        return {}


def scan_folder(folder: str, job_id: str) -> list[dict]:
    """Walk one book folder, probe each audio file, log per-file outcome."""
    found = []
    for root, _dirs, names in os.walk(folder):
        for name in sorted(names):
            if os.path.splitext(name)[1].lower() in AUDIO_EXTS:
                found.append(os.path.join(root, name))
    flog.log_info(job_id, "scan",
                  f"Scan found {len(found)} audio file(s) in {folder}",
                  outcome="success" if found else "FAIL — no audio files")
    files = []
    for path in found:
        tags = read_tags(path)
        try:
            info = build_mod.probe(path)
            files.append({"path": path, "name": os.path.basename(path),
                          "mtime": os.path.getmtime(path),
                          "duration": info["duration"], "size": info["size"],
                          "codec": info["codec"], "sample_rate": info["sample_rate"],
                          "track": tags.get("track"), "disc": tags.get("disc"),
                          "outcome": "probed OK"})
            flog.log_info(job_id, "scan",
                          f"Probed OK: {os.path.basename(path)} "
                          f"({info['duration']:.1f}s, {info['codec']})",
                          filename=os.path.basename(path), outcome="success")
        except build_mod.BuildError as exc:
            # Corrupt / empty file: record it, flag it, do NOT skip silently.
            files.append({"path": path, "name": os.path.basename(path),
                          "mtime": os.path.getmtime(path),
                          "duration": 0, "size": os.path.getsize(path) if os.path.exists(path) else 0,
                          "codec": "unknown", "sample_rate": 44100,
                          "track": tags.get("track"), "disc": tags.get("disc"),
                          "outcome": f"PROBE FAILED: {exc}"})
            flog.log_error(job_id, "scan",
                           f"Probe FAILED for {os.path.basename(path)}: {exc}",
                           filename=os.path.basename(path), outcome="FAIL")
    return files


def _safe_join(base: str, rel: str) -> str | None:
    """Resolve rel under base; return None on path-traversal attempt."""
    if not base:
        return None
    base_real = os.path.realpath(base)
    target = os.path.realpath(os.path.join(base_real, rel or ""))
    if os.path.commonpath([base_real, target]) != base_real:
        return None
    return target


def _resolve_source_path(value: str) -> str | None:
    """Resolve a Browse / job / queue path to an absolute folder or file.

    Browse is no longer locked to the inbox: a book can live in any
    folder the container can see (a Completed folder, the Plex
    library tree, Processed, anywhere under the mounted media root).
    * An absolute path must live under the mounted media root when
      one is configured (Docker); without a root (dev / tests) any
      absolute path is allowed.
    * A relative path is the old inbox-relative form, kept so saved
      flows and tests keep working.
    Returns the real path, or None when the value escapes its base
    (traversal / outside the media root)."""
    value = (value or "").strip()
    if not value:
        return None
    if os.path.isabs(value):
        target = os.path.realpath(value)
        root = mounted_root()
        if root and not _is_inside(root, target):
            return None
        return target
    return _safe_join(SETTINGS.get("inbox_dir", ""), value)


# Statuses where a job still owns its folder: it is waiting for
# order review, queued, building, or built and waiting for a health
# decision. A second job for the same folder in any of these states
# would build the same files twice — same output, sources moved
# twice. Terminal states (done / failed / cancelled / rejected) do
# NOT block a re-queue: a failed book must be retryable, and a
# cleared one is gone entirely.
ACTIVE_JOB_STATUSES = {"created", "queued", "building", "needs_health_review"}

_STATUS_WORDS = {
    "created": "waiting for order review",
    "queued": "already queued",
    "building": "already building",
    "needs_health_review": "waiting for health review",
}


def _active_job_for_folder(folder: str) -> dict | None:
    """The active job (if any) already owning this folder, matched
    on the resolved absolute path — so queueing the same folder
    from Browse, from "Queue all", or by tapping twice can never
    create a second job for it."""
    want = os.path.normpath(folder)
    for job in list_jobs():
        if job.get("status") in ACTIVE_JOB_STATUSES and \
                os.path.normpath(job.get("folder") or "") == want:
            return job
    return None


def _active_job_for_file(path: str) -> dict | None:
    """The active job (if any) already containing this exact file —
    either a single-file job for it, or a folder job whose file
    list includes it."""
    want = os.path.normpath(path)
    for job in list_jobs():
        if job.get("status") not in ACTIVE_JOB_STATUSES:
            continue
        for entry in job.get("files") or []:
            if os.path.normpath(entry.get("path") or "") == want:
                return job
    return None


def _duplicate_message(job: dict) -> str:
    """Plain refusal for a re-queue attempt, naming the existing job's
    state so the user knows where to find it instead."""
    title = (job.get("metadata") or {}).get("title") or job.get("folder", "")
    state = _STATUS_WORDS.get(job.get("status"), job.get("status"))
    return (f"Already queued: '{title}' is {state} — open it from "
            f"the Queue tab instead of queueing it again.")


def _create_job_record(folder: str) -> tuple[dict, str]:
    """Scan + auto-sort one folder into a job record (status
    'created', not yet queued). Returns (job, route) where route is
    'auto_queue' | 'review'. Raises ValueError on an empty folder —
    no empty job is ever created."""
    job_id = uuid.uuid4().hex[:12]
    flog.log_info(job_id, "scan", f"Job started for folder {folder}")
    files = scan_folder(folder, job_id)
    if not files:
        raise ValueError(
            f"No audio files found in {folder}. "
            f"Check the folder contains mp3/m4a/m4b/flac/opus files.")
    result = auto_sort(files)
    # Default chapter title: "Chapter 1", "Chapter 2", ... by
    # confirmed position. The title is only the .m4b chapter label
    # Plex shows — it plays no part in sorting — and the filename
    # stem ("Fyre D01 T01") is a poor label. Bulk rename or a
    # per-file edit can change it later; resort keeps it.
    for i, entry in enumerate(result["ordered"], start=1):
        entry.setdefault(
            "chapter_title",
            chapters_mod.numbered_title(i, len(result["ordered"])))
    for entry in result["ordered"]:
        flog.log_info(job_id, "sort",
                      f"Auto-sort #{entry['guessed_position']}: {entry['name']} — "
                      f"{entry['confidence']} confidence ({entry['reason']})",
                      filename=entry["name"], outcome="success")
    for w in result["warnings"]:
        flog.log_warn(job_id, "sort", f"Auto-sort warning: {w}", outcome="warning")
    route = queue_mod.route_for_count(len(files))
    metadata: dict = {"title": os.path.basename(folder.rstrip("/"))}
    validation_issues: list[str] = []
    direct_place = False
    if route == "auto_queue":
        # One file needs no sorting — but it still needs
        # validating, exactly like a lone file picked on its own:
        # a complete .m4b is placed as-is, a file with gaps goes
        # to review instead of straight to the queue.
        single_path = result["ordered"][0]["path"]
        validation = single_mod.validate_single_file(
            single_path, SETTINGS.get("audnexus_url", ""))
        route = validation["route"]
        direct_place = route == "direct"
        validation_issues = validation["issues"]
        for issue in validation_issues:
            flog.log_warn(job_id, "scan",
                          f"Single-file validation: {issue}",
                          outcome="warning")
        metadata = validation["metadata"]
        result["ordered"][0]["embedded_chapters"] = \
            validation["embedded_chapters"]
        result["ordered"][0]["reason"] = "Single file — no sorting needed"
        result["ordered"][0]["confidence"] = "high"
    job = {"id": job_id, "status": "created", "folder": folder,
           "created": datetime.now(timezone.utc).isoformat(),
           "files": result["ordered"],
           "warnings": list(result["warnings"]) + validation_issues,
           "validation_issues": validation_issues,
           "sort_summary": result["summary"],
           "metadata": metadata,
           "metadata_source": metadata.get("source", "folder-name"),
           "auto_queued": route in ("direct", "auto_queue"),
           "needs_review": route == "review",
           "direct_place": direct_place,
           "progress_pct": 0,
           "stage": "queued" if route in ("direct", "auto_queue") else "created",
           "queue_position": None, "cancel_requested": False,
           "error": "", "cancelled_reason": ""}
    save_job(job)
    return job, route


def _create_single_file_job(path: str) -> tuple[dict, str]:
    """A lone audio file picked on its own. Validated first (see
    single_file.validate_single_file) — returns (job, route) where
    route is "direct" (complete .m4b, placed as-is), "auto_queue"
    (needs only converting) or "review" (metadata missing or
    something else wrong — fix it in Current book first)."""
    folder = os.path.dirname(path)
    job_id = uuid.uuid4().hex[:12]
    flog.log_info(job_id, "scan", f"Single-file job for {path}")
    validation = single_mod.validate_single_file(
        path, SETTINGS.get("audnexus_url", ""))
    route = validation["route"]
    meta = validation["metadata"]
    for issue in validation["issues"]:
        flog.log_warn(job_id, "scan", f"Single-file validation: {issue}",
                      outcome="warning")
    if validation["route"] == "direct":
        flog.log_info(job_id, "scan",
                      f"Single file is a complete .m4b "
                      f"('{meta.get('title')}' by {meta.get('author')}) — "
                      f"will be placed in Plex as-is, no build.",
                      outcome="success")
    tags = read_tags(path)
    try:
        info = build_mod.probe(path)
        entry = {"path": path, "name": os.path.basename(path),
                 "mtime": os.path.getmtime(path),
                 "duration": info["duration"], "size": info["size"],
                 "codec": info["codec"], "sample_rate": info["sample_rate"],
                 "track": tags.get("track"), "disc": tags.get("disc"),
                 "guessed_position": 1, "confidence": "high",
                 "reason": "Single file — no sorting needed",
                 "embedded_chapters": validation["embedded_chapters"],
                 "outcome": "probed OK"}
    except build_mod.BuildError as exc:
        entry = {"path": path, "name": os.path.basename(path),
                 "mtime": os.path.getmtime(path),
                 "duration": 0, "size": os.path.getsize(path) if os.path.exists(path) else 0,
                 "codec": "unknown", "sample_rate": 44100,
                 "track": tags.get("track"), "disc": tags.get("disc"),
                 "guessed_position": 1, "confidence": "high",
                 "reason": "Single file — no sorting needed",
                 "embedded_chapters": validation["embedded_chapters"],
                 "outcome": f"PROBE FAILED: {exc}"}
        flog.log_error(job_id, "scan",
                       f"Probe FAILED for {os.path.basename(path)}: {exc}",
                       filename=os.path.basename(path), outcome="FAIL")
    job = {"id": job_id, "status": "created", "folder": folder,
           "created": datetime.now(timezone.utc).isoformat(),
           "files": [entry], "warnings": validation["issues"],
           "validation_issues": validation["issues"],
           "sort_summary": {},
           "metadata": meta,
           "metadata_source": validation["metadata_source"],
           "auto_queued": route in ("direct", "auto_queue"),
           "needs_review": route == "review",
           "direct_place": route == "direct",
           "progress_pct": 0,
           "stage": "queued" if route in ("direct", "auto_queue") else "created",
           "queue_position": None, "cancel_requested": False,
           "error": "", "cancelled_reason": ""}
    save_job(job)
    return job, route


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/logs/<job_id>/text")
def job_text_view(job_id):
    """Plain-text view, no site chrome: long-press > Select All > Copy
    on a phone. Lines wrap (pre-wrap) so iOS select-all works cleanly."""
    job = load_job(job_id)
    if job is None and job_id != "app":
        return Response("Job not found.\n", status=404, mimetype="text/plain")
    text = flog.build_pasteable_log(DATA_DIR, job_id, job) if job else ""
    html = ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>Log — {job_id}</title></head>"
            "<body style='margin:0;padding:12px;font-family:monospace;font-size:14px;"
            "line-height:1.45;background:#fff;color:#111'>"
            "<pre style='white-space:pre-wrap;word-wrap:break-word;margin:0'>"
            + _html_escape(text) + "</pre></body></html>")
    return Response(html, mimetype="text/html")


@app.route("/logs/app/text")
def global_text_view():
    text = flog.build_global_pasteable_log(DATA_DIR)
    html = ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>Global log — Cadence</title></head>"
            "<body style='margin:0;padding:12px;font-family:monospace;font-size:14px;"
            "line-height:1.45;background:#fff;color:#111'>"
            "<pre style='white-space:pre-wrap;word-wrap:break-word;margin:0'>"
            + _html_escape(text) + "</pre></body></html>")
    return Response(html, mimetype="text/html")


def _html_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;"))


# ---------------------------------------------------------------------------
# API — health / setup / folders / settings
# ---------------------------------------------------------------------------

@app.route("/api/health")
def health():
    status = setup_status()
    active = _queue_order()
    review_awaiting = [j for j in list_jobs()
                       if j.get("status") == "needs_health_review"]
    return jsonify({"status": "ok" if not STARTUP_ERRORS else "degraded",
                    "startup_errors": STARTUP_ERRORS,
                    "setup_required": status["setup_required"],
                    "setup_errors": status["setup_errors"],
                    "settings": _public_settings(),
                    "server_status": _server_status_snapshot(),
                    "queue": {"queued": sum(1 for j in active if j["status"] == "queued"),
                              "building": sum(1 for j in active if j["status"] == "building")},
                    "review_awaiting": len(review_awaiting),
                    "mounted_root": mounted_root(),
                    "mounts": mount_info(),
                    "ffmpeg": shutil.which("ffmpeg"),
                    "ffprobe": shutil.which("ffprobe")})


@app.route("/api/folders")
def folders_api():
    """Server-side folder picker: list subfolders of a server path
    (phone-friendly — tap to descend, no typing).

    The picker is rooted at the mounted media root when one is
    configured (Docker): a request outside it is clamped back to
    the root, and "Up" never escapes above it — the picker can
    only ever offer folders the container can actually see."""
    root = mounted_root()
    requested = os.path.realpath(request.args.get("path", "") or "")
    path = requested or (root or "/")
    if root and not _is_inside(root, path):
        path = root
    if not os.path.isabs(path) or not os.path.isdir(path):
        return jsonify({"ok": False,
                        "error": f"Folder not found on this server: {path}"}), 404
    entries = []
    try:
        names = sorted(os.listdir(path))
    except OSError as exc:
        return jsonify({"ok": False, "error": f"Cannot list {path}: {exc}"}), 403
    for name in names:
        full = os.path.join(path, name)
        if os.path.isdir(full) and not name.startswith("."):
            try:
                audio = sum(1 for f in os.listdir(full)
                            if os.path.isfile(os.path.join(full, f))
                            and os.path.splitext(f)[1].lower() in AUDIO_EXTS)
            except OSError:
                audio = 0
            entries.append({"name": name, "path": full, "audio_files": audio})
    parent = os.path.dirname(path.rstrip("/")) or "/"
    if root and not _is_inside(root, parent):
        parent = root
    return jsonify({"ok": True, "path": path, "parent": parent,
                    "root": root or "/", "entries": entries})


@app.route("/api/folders/suggestions")
def folder_suggestions():
    """One-tap path suggestions for the setup wizard: generic
    candidates that actually exist on this server, plus anything
    already configured. Never assumes a particular disk layout.

    When a mounted media root is configured (Docker), suggestions
    come from under it only — a suggestion the container cannot
    see would be a trap, not a shortcut."""
    root = mounted_root()
    if root:
        candidates = [root,
                      os.path.join(root, "Audiobooks"),
                      os.path.join(root, "Audiobooks", "Inbox"),
                      os.path.join(root, "Audiobooks", "Processed"),
                      os.path.join(root, "Audiobooks", "Review"),
                      os.path.join(root, "audiobooks"),
                      os.path.join(root, "audiobooks", "in"),
                      os.path.join(root, "audiobooks", "out"),
                      os.path.join(root, "audiobooks", "processed"),
                      os.path.join(root, "audiobooks", "review")]
    else:
        candidates = ["/audiobooks", "/audiobooks/in", "/audiobooks/out",
                      "/audiobooks/processed", "/audiobooks/review",
                      "/data", "/data/audiobooks", "/data/inbox", "/data/processed",
                      "/data/review",
                      "/media", "/mnt", "/srv", "/home"]
    for env_key in ("INBOX_DIR", "OUTPUT_DIR"):
        val = os.environ.get(env_key)
        if val:
            candidates.append(val)
    for key in ("inbox_dir", "output_dir"):
        val = SETTINGS.get(key)
        if val:
            candidates.append(val)
    seen: set[str] = set()
    suggestions = []
    for cand in candidates:
        cand = os.path.realpath(cand)
        if cand in seen or not os.path.isdir(cand):
            continue
        seen.add(cand)
        base = os.path.basename(cand.rstrip("/")).lower()
        if base in ("in", "inbox", "input"):
            label = "Inbox folder"
        elif base in ("out", "output", "audiobooks"):
            label = "Plex library folder"
        elif base == "review":
            label = "Review folder"
        elif base == "processed":
            label = "Processed folder"
        else:
            label = "Folder on this server"
        suggestions.append({"path": cand, "label": label})
    if root:
        suggestions.append({"path": root,
                            "label": "Media root"})
    else:
        suggestions.append({"path": "/", "label": "Server root"})
    return jsonify({"ok": True, "suggestions": suggestions,
                    "mounted_root": root or ""})


@app.route("/api/settings", methods=["GET", "POST"])
def settings_api():
    global SETTINGS, STARTUP_ERRORS
    if request.method == "GET":
        status = setup_status()
        return jsonify({**_public_settings(),
                        "setup_required": status["setup_required"],
                        "setup_errors": status["setup_errors"],
                        "mounted_root": mounted_root(),
                        "mounts": mount_info(),
                        "server_status": _server_status_snapshot()})
    data = request.get_json(force=True) or {}
    was_required = setup_status()["setup_required"]
    merged = dict(SETTINGS)
    for key in ("inbox_dir", "output_dir", "processed_dir", "review_dir",
                "temp_dir", "bitrate",
                "audnexus_url", "keep_originals", "timezone", "categories"):
        if key in data and str(data[key]).strip():
            merged[key] = str(data[key]).strip()
    # Explicitly clearing the categories means "no categories" —
    # the whitelist loop above only writes non-empty values.
    if "categories" in data and not str(data["categories"]).strip():
        merged["categories"] = ""
    # --- Backoff settings (see backoff.py) --------------------------
    if "backoff_enabled" in data:
        merged["backoff_enabled"] = bool(data["backoff_enabled"])
    for key, lo, hi in (("load_threshold_pct", 10, 100),
                        ("quiet_grace_seconds", 0, 3600),
                        ("backoff_check_seconds", 10, 300)):
        if key in data:
            try:
                val = int(data[key])
            except (TypeError, ValueError):
                val = None
            if val is None or not lo <= val <= hi:
                errors_pre = [{"field": key,
                               "message": f"{key} must be a whole number "
                                          f"between {lo} and {hi}."}]
                flog.log_warn(None, "settings",
                              "Settings save rejected: "
                              + errors_pre[0]["message"], outcome="FAIL")
                return jsonify({"ok": False, "errors": errors_pre,
                                "error": errors_pre[0]["message"]}), 400
            merged[key] = val
    if "plex_url" in data:
        merged["plex_url"] = str(data["plex_url"] or "").strip()
    if "run_start" in data:
        merged["run_start"] = str(data["run_start"] or "").strip()
    if "run_end" in data:
        merged["run_end"] = str(data["run_end"] or "").strip()
    # Plex token: the UI sends back the masked value when the user
    # didn't touch the field — that means "keep the saved token".
    # An empty value clears it; anything else replaces it.
    if "plex_token" in data:
        val = str(data["plex_token"] or "")
        if not val:
            merged["plex_token"] = ""
        elif val == _mask_token(SETTINGS.get("plex_token") or ""):
            merged["plex_token"] = SETTINGS.get("plex_token") or ""
        else:
            merged["plex_token"] = val.strip()
    # Explicitly clearing the Processed / Review path means "use the default".
    if "processed_dir" in data and not str(data["processed_dir"]).strip():
        merged["processed_dir"] = ""
    if "review_dir" in data and not str(data["review_dir"]).strip():
        merged["review_dir"] = ""
    # Migrate legacy values the same way load_settings does.
    if merged.get("keep_originals") == "move_done":
        merged["keep_originals"] = "processed"
    elif merged.get("keep_originals") == "delete":
        merged["keep_originals"] = "keep"
    create_output = bool(data.get("create_output"))
    errors = validate_paths(merged.get("inbox_dir", ""),
                            merged.get("output_dir", ""),
                            create_output=create_output)
    # Processed / Review folders must live under the mounted media
    # root too — checked BEFORE any create attempt, so a path
    # outside the mount is never created (or silently accepted).
    for field in ("processed_dir", "review_dir"):
        custom = (merged.get(field) or "").strip()
        err = mount_error(custom)
        if err:
            errors.append({"field": field, "message": err})
    # Processed folder: create it on save when its parent allows it.
    processed = (merged.get("processed_dir") or "").strip()
    if processed and not os.path.isdir(processed) and \
            not any(e["field"] == "processed_dir" for e in errors):
        parent = os.path.dirname(processed.rstrip("/")) or "/"
        if os.path.isdir(parent) and os.access(parent, os.W_OK):
            try:
                os.makedirs(processed, exist_ok=True)
            except OSError as exc:
                errors.append({"field": "processed_dir",
                               "message": f"Could not create Processed folder "
                                          f"{processed}: {exc}"})
        else:
            errors.append({"field": "processed_dir",
                           "message": f"Processed folder does not exist and "
                                      f"cannot be created: {processed}."})
    # Review folder: same treatment — and it must stay OUTSIDE the
    # Plex output tree, or Plex would scan held, unchecked files.
    review = (merged.get("review_dir") or "").strip()
    output = (merged.get("output_dir") or "").strip()
    if review and output and _is_inside(output, review):
        errors.append({"field": "review_dir",
                       "message": "Review folder must be OUTSIDE the Plex "
                                  f"output folder — otherwise Plex would scan "
                                  f"held, unchecked files."})
    elif review and not os.path.isdir(review) and \
            not any(e["field"] == "review_dir" for e in errors):
        parent = os.path.dirname(review.rstrip("/")) or "/"
        if os.path.isdir(parent) and os.access(parent, os.W_OK):
            try:
                os.makedirs(review, exist_ok=True)
            except OSError as exc:
                errors.append({"field": "review_dir",
                               "message": f"Could not create Review folder "
                                          f"{review}: {exc}"})
        else:
            errors.append({"field": "review_dir",
                           "message": f"Review folder does not exist and "
                                      f"cannot be created: {review}."})
    tz = merged.get("timezone") or "UTC"
    try:
        ZoneInfo(tz)
    except Exception:
        errors.append({"field": "timezone",
                       "message": f"Unknown timezone: {tz}. Use a valid "
                                  f"timezone name (e.g. UTC, America/New_York)."})
    # Plex URL must be a real http(s) URL when set; the run window
    # must be HH:MM or empty (empty = no window).
    plex_url = (merged.get("plex_url") or "").strip()
    if plex_url and not plex_url.startswith(("http://", "https://")):
        errors.append({"field": "plex_url",
                       "message": "Plex server URL must start with http:// "
                                  "or https://, e.g. http://<server-ip>:32400."})
    for field in ("run_start", "run_end"):
        val = (merged.get(field) or "").strip()
        if val and backoff_mod.parse_hhmm(val) is None:
            errors.append({"field": field,
                           "message": f"Run window {field} must be HH:MM "
                                      f"(24-hour, e.g. 22:00) or empty."})
    if errors:
        # Rejected, clearly — bad paths are never silently saved.
        flog.log_warn(None, "settings",
                      "Settings save rejected: "
                      + "; ".join(e["message"] for e in errors),
                      outcome="FAIL")
        return jsonify({"ok": False, "errors": errors,
                        "error": errors[0]["message"]}), 400
    SETTINGS = merged
    save_settings(SETTINGS)
    if not flog.set_timezone(SETTINGS.get("timezone") or "UTC"):
        flog.log_warn(None, "settings",
                      f"Timezone {SETTINGS.get('timezone')!r} not applied — using UTC.",
                      outcome="warning")
    STARTUP_ERRORS = run_startup_checks()
    # The token is never written to the log, even masked-out here
    # it is replaced entirely — a log line must not carry it.
    flog.log_info(None, "settings",
                  f"Settings updated: {_redacted_settings_for_log()}",
                  outcome="success")
    if was_required and not setup_status()["setup_required"]:
        flog.log_info(None, "setup",
                      f"First-run setup completed: inbox={SETTINGS['inbox_dir']} "
                      f"output={SETTINGS['output_dir']} "
                      f"processed={_processed_dir()} "
                      f"review={_review_dir()} "
                      f"timezone={SETTINGS.get('timezone', 'UTC')}",
                      outcome="success")
    status = setup_status()
    return jsonify({"ok": True, "settings": _public_settings(),
                    "startup_errors": STARTUP_ERRORS,
                    "setup_required": status["setup_required"],
                    "setup_errors": status["setup_errors"],
                    "mounted_root": mounted_root(),
                    "mounts": mount_info()})


@app.route("/api/server-status")
def server_status_api():
    """Latest backoff verdict: quiet or busy, and why. The Queue
    tab polls this with the queue (2s); the monitor refreshes it
    every backoff_check_seconds."""
    status = _server_status_snapshot()
    window_ok, _why = _run_window_ok()
    return jsonify({"ok": True, "server_status": status,
                    "backoff_enabled": bool(SETTINGS.get("backoff_enabled", True)),
                    "schedule_active": window_ok,
                    "run_start": SETTINGS.get("run_start") or "",
                    "run_end": SETTINGS.get("run_end") or ""})


@app.route("/api/settings/plex-test", methods=["POST"])
def plex_test_api():
    """Test the Plex connection with the URL/token from the
    request (or the saved ones when the fields are blank). Reports
    how many sessions are playing and how many are transcoding —
    and never returns the token."""
    data = request.get_json(force=True) or {}
    url = (str(data.get("plex_url") or "").strip()
           or (SETTINGS.get("plex_url") or "").strip())
    token = data.get("plex_token")
    if token is None or token == "" or token == _mask_token(SETTINGS.get("plex_token") or ""):
        token = SETTINGS.get("plex_token") or ""
    else:
        token = str(token).strip()
    result = backoff_mod.fetch_plex_sessions(url, token)
    if not result.get("ok"):
        return jsonify({"ok": False, "error": result.get("error")}), 400
    busy, why = backoff_mod.plex_is_busy(result)
    return jsonify({"ok": True, "sessions": result["sessions"],
                    "transcodes": result["transcodes"],
                    "busy": busy, "reason": why})


# ---------------------------------------------------------------------------
# API — browse (setup guard: no paths, no browsing)
# ---------------------------------------------------------------------------

# Regenerable OS junk: does not count as contents. A folder holding
# only these counts as empty, and they go with it when it is removed.
TIDY_JUNK_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}

# Book leftovers: what stays behind when a processed book's audio
# moves to its correct location — cover art, info files, playlists.
# A folder holding only these (plus OS junk, plus subfolders that
# are themselves empty/leftover-only) is cleaned up on Refresh.
# Anything else — an unknown extension, a .pdf/.epub/.zip/.srt/.aax
# — keeps the folder exactly as it is. When in doubt, keep.
TIDY_LEFTOVER_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp",
    ".nfo", ".txt", ".cue", ".log", ".m3u", ".m3u8", ".opf",
}


def _is_leftover_file(name: str) -> bool:
    """True when ``name`` is OS junk or a book leftover — a file
    that means nothing once the book's audio is gone."""
    return name in TIDY_JUNK_NAMES or \
        os.path.splitext(name)[1].lower() in TIDY_LEFTOVER_EXTS


def _tidy_empty_folders(target: str) -> list[str]:
    """Delete folders under ``target`` whose book is gone.

    A folder is removed when nothing but book leftovers remains
    in it (see TIDY_LEFTOVER_EXTS, plus regenerable OS junk),
    recursively: subfolders are tidied bottom-up first, so an
    author folder whose book folders all emptied cleans up in
    the same pass. A folder holding audio at any depth, or any
    file that is not a leftover, is never touched.

    Guards at every level: never the browsed folder itself, never
    a protected root (inbox/output/temp/Processed/Review/media
    root/app data) or an ancestor of one, never descend into a
    protected root, never a live job's folder, an ancestor of
    one, or anything inside one, never symlinks or hidden
    dot-folders. Returns the removed folders' paths relative to
    ``target``, children before parents.
    """
    protected = set()
    for key in ("inbox_dir", "output_dir", "temp_dir"):
        val = (SETTINGS.get(key) or "").strip()
        if val:
            protected.add(os.path.realpath(val))
    for helper in (_processed_dir, _review_dir):
        try:
            val = helper()
        except Exception:
            val = ""
        if val:
            protected.add(os.path.realpath(val))
    root = mounted_root()
    if root:
        protected.add(os.path.realpath(root))
    if DATA_DIR:
        # The app's own data (jobs, settings, logs): managed
        # content, same class as temp — tidy never reaches in.
        protected.add(os.path.realpath(DATA_DIR))
    live_folders = set()
    for job in list_jobs():
        if job.get("status") in ACTIVE_JOB_STATUSES and job.get("folder"):
            live_folders.add(os.path.realpath(job["folder"]))
    target_real = os.path.realpath(target)
    removed: list[str] = []

    def _may_descend(full_real: str) -> bool:
        """False when tidy must not enter this folder at all: it
        is a protected root, or it is / sits inside a live job's
        folder."""
        if full_real in protected:
            return False
        return not any(_is_inside(live, full_real)
                       for live in live_folders)

    def _may_delete(full_real: str) -> bool:
        """False when this folder itself must survive even if it
        ends up empty: a protected root or an ancestor of one, a
        live job's folder or an ancestor of one."""
        if full_real in protected:
            return False
        if any(_is_inside(full_real, root) for root in protected):
            return False
        if any(_is_inside(full_real, live) for live in live_folders):
            return False
        return True

    def _tidy_folder(folder: str) -> None:
        """Tidy subfolders bottom-up, then remove ``folder``
        itself if only leftovers remain in it."""
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return
        for name in names:
            if name.startswith("."):
                continue
            full = os.path.join(folder, name)
            if os.path.islink(full) or not os.path.isdir(full):
                continue
            if not _may_descend(os.path.realpath(full)):
                continue
            _tidy_folder(full)
        if not _may_delete(os.path.realpath(folder)):
            return
        try:
            entries = os.listdir(folder)
        except OSError:
            return
        leftovers = []
        for entry in entries:
            full = os.path.join(folder, entry)
            if os.path.isdir(full):
                return  # a subfolder survived (or a dir symlink)
            if not _is_leftover_file(entry):
                return  # keeper file — folder stays exactly as is
            leftovers.append(entry)
        rel = os.path.relpath(folder, target_real)
        try:
            for entry in leftovers:
                os.remove(os.path.join(folder, entry))
            os.rmdir(folder)
        except OSError as exc:
            flog.log_warn(None, "browse", f"Tidy skipped {rel}: {exc}")
            return
        removed.append(rel)
        real_leftovers = sorted(e for e in leftovers
                                if e not in TIDY_JUNK_NAMES)
        detail = f" (leftovers: {', '.join(real_leftovers)})" \
            if real_leftovers else ""
        flog.log_info(None, "browse",
                      f"Tidy removed empty folder: {rel}{detail}")

    try:
        names = sorted(os.listdir(target))
    except OSError:
        return removed
    for name in names:
        if name.startswith("."):
            continue
        full = os.path.join(target, name)
        if os.path.islink(full) or not os.path.isdir(full):
            continue
        if not _may_descend(os.path.realpath(full)):
            continue
        _tidy_folder(full)
    return removed


@app.route("/api/browse")
def browse():
    if setup_status()["setup_required"]:
        return jsonify({"ok": False, "setup_required": True,
                        "error": "Finish first-run setup first — pick an "
                                 "inbox and an output folder in the setup wizard."}), 400
    rel = request.args.get("path", "")
    if not rel.strip():
        target = os.path.realpath(SETTINGS["inbox_dir"])
    else:
        target = _resolve_source_path(rel)
    if target is None or not os.path.isdir(target):
        flog.log_warn(None, "browse", f"Browse rejected/invalid path: rel={rel!r}")
        return jsonify({"ok": False,
                        "error": f"Folder not found: {rel} — pick a folder "
                                 f"under the media root."}), 404
    root = mounted_root()
    parent = os.path.dirname(target.rstrip("/")) or "/"
    if root and not _is_inside(root, parent):
        parent = root
    # Refresh tidy-up (tidy=1, only from the Browse Refresh button):
    # remove folders whose book is gone (empty or leftover-only,
    # recursively) first, so the listing below already reflects
    # the tidied state. Plain navigation (no tidy param) never
    # deletes anything.
    removed = _tidy_empty_folders(target) \
        if request.args.get("tidy", "") == "1" else []
    entries = []
    direct_audio = 0
    for name in sorted(os.listdir(target)):
        full = os.path.join(target, name)
        if os.path.isdir(full):
            audio = other = 0
            for _r, _d, fs in os.walk(full):
                for f in fs:
                    if os.path.splitext(f)[1].lower() in AUDIO_EXTS:
                        audio += 1
                    elif f not in TIDY_JUNK_NAMES:
                        other += 1
            entries.append({"name": name, "type": "folder", "path": full,
                            "rel": full, "audio_files": audio,
                            "other_files": other})
        elif os.path.splitext(name)[1].lower() in AUDIO_EXTS:
            direct_audio += 1
            entries.append({"name": name, "type": "file", "path": full,
                            "rel": full, "size": os.path.getsize(full)})
    # Loose single files first, folders after: single files are
    # the quick wins to process first, and hunting for them
    # interleaved alphabetically among the folders is friction. A stable partition: alphabetical order within each
    # group is exactly as before, so a folders-only or files-only
    # listing is unchanged. "Queue all" follows list order, so it
    # queues the single files first too.
    entries = ([e for e in entries if e["type"] == "file"]
               + [e for e in entries if e["type"] == "folder"])
    return jsonify({"ok": True, "path": target, "inbox": SETTINGS["inbox_dir"],
                    "root": root or "/", "parent": parent,
                    "audio_files": direct_audio, "entries": entries,
                    "tidy": {"removed": removed, "count": len(removed)}})


# ---------------------------------------------------------------------------
# API — jobs (routing: 1 file -> auto-queue, >1 -> review, 0 -> error)
# ---------------------------------------------------------------------------

@app.route("/api/jobs", methods=["GET", "POST"])
def jobs_api():
    if request.method == "GET":
        jobs = [_with_live_position(j) for j in list_jobs()]
        return jsonify({"ok": True, "jobs": [
            {k: v for k, v in j.items() if k != "log"} for j in jobs]})
    if setup_status()["setup_required"]:
        return jsonify({"ok": False, "setup_required": True,
                        "error": "Finish first-run setup first — pick an "
                                 "inbox and an output folder in the setup wizard."}), 400
    data = request.get_json(force=True) or {}
    # A lone file picked on its own: straight to the queue.
    if data.get("file"):
        rel = (data.get("file") or "").strip()
        path = _resolve_source_path(rel)
        if path is None or not os.path.isfile(path):
            return jsonify({"ok": False, "error": f"File not found: {rel}"}), 404
        dup = _active_job_for_file(path)
        if dup is not None:
            return jsonify({"ok": False, "error": _duplicate_message(dup),
                            "duplicate_job_id": dup["id"]}), 400
        job, route = _create_single_file_job(path)
        if route == "review":
            flog.log_info(job["id"], "queue",
                          f"Single file needs review first: "
                          f"{os.path.basename(path)} — "
                          + "; ".join(job.get("validation_issues") or []),
                          filename=os.path.basename(path), outcome="warning")
            return jsonify({"ok": True, "job": _with_live_position(job),
                            "route": "review"})
        job = _enqueue_job(job)
        if route == "direct":
            flog.log_info(job["id"], "queue",
                          f"Single .m4b queued for as-is placement: "
                          f"{os.path.basename(path)}",
                          filename=os.path.basename(path), outcome="success")
            return jsonify({"ok": True, "job": _with_live_position(job),
                            "route": "direct"})
        flog.log_info(job["id"], "queue",
                      f"Single file auto-queued: {os.path.basename(path)} "
                      f"(1 file — no sorting needed).",
                      filename=os.path.basename(path), outcome="success")
        return jsonify({"ok": True, "job": _with_live_position(job),
                        "route": "auto_queue"})
    rel = (data.get("folder") or "").strip()
    folder = _resolve_source_path(rel)
    if folder is None or not os.path.isdir(folder):
        return jsonify({"ok": False, "error": f"Folder not found: {rel}"}), 404
    dup = _active_job_for_folder(folder)
    if dup is not None:
        return jsonify({"ok": False, "error": _duplicate_message(dup),
                        "duplicate_job_id": dup["id"]}), 400
    try:
        job, route = _create_job_record(folder)
    except ValueError as exc:
        # Empty folder: clear error, NO empty job is created.
        flog.log_warn(None, "scan", str(exc), outcome="FAIL")
        return jsonify({"ok": False, "error": str(exc)}), 400
    if route in ("auto_queue", "direct"):
        job = _enqueue_job(job)
        if route == "direct":
            flog.log_info(job["id"], "queue",
                          f"Folder holds one complete .m4b — queued for "
                          f"as-is placement: {folder}",
                          outcome="success")
        else:
            flog.log_info(job["id"], "queue",
                          f"Folder auto-queued: {folder} "
                          f"(exactly 1 audio file — no sorting needed).",
                          outcome="success")
        return jsonify({"ok": True, "job": _with_live_position(job),
                        "route": route})
    return jsonify({"ok": True, "job": _with_live_position(job),
                    "route": "review"})


@app.route("/api/jobs/<job_id>")
def job_api(job_id):
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    return jsonify({"ok": True, "job": _with_live_position(job)})


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
def job_delete(job_id):
    ok, msg = _remove_job(job_id)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/jobs/<job_id>/metadata", methods=["POST"])
def job_metadata(job_id):
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    data = request.get_json(force=True) or {}
    asin = meta_mod.extract_asin(data.get("asin") or "") or (data.get("asin") or "").strip()
    title = (data.get("title") or "").strip()
    author = (data.get("author") or "").strip()
    api_url = SETTINGS["audnexus_url"]
    flog.log_info(job_id, "metadata",
                  f"Metadata lookup requested: asin={asin or '(none)'} "
                  f"title={title or '(none)'} author={author or '(none)'} "
                  f"api={api_url}")
    # The metadata functions log the exact request (URL, params,
    # headers) and any error body into this job's log, right
    # before the "lookup failed" line below.
    meta_log = lambda level, msg: flog.log_event(  # noqa: E731
        job_id, "metadata", level, msg)
    try:
        if asin:
            result = meta_mod.fetch_by_asin(asin, api_url, meta_log)
        elif title:
            # Interactive Look up only: title search, then an
            # Audible ID embedded in the title/source filenames,
            # then Apple Books — each only on a positive audnexus
            # no-match. Batch scans call search_best directly and
            # never reach this chain.
            duration = 0.0
            asin_texts = []
            for file_info in job.get("files") or []:
                try:
                    duration += float(file_info.get("duration") or 0)
                except (TypeError, ValueError):
                    pass
                asin_texts.append(file_info.get("name") or
                                  os.path.basename(
                                      file_info.get("path") or ""))
            result = meta_mod.search_with_apple_fallback(
                title, author, duration, api_url, meta_log,
                asin_texts=asin_texts)
        else:
            raise ValueError("Give an ASIN or a title to look up — nothing supplied.")
        source = result.get("source") or "audnexus"
        # Exactly one author survives a lookup (Plex groups a
        # multi-author string as its own author): the returned
        # author matching the author already on the job/field,
        # extras discarded; no existing author keeps the first
        # returned. Manual field edits stay authoritative — this
        # only shapes what the search itself fills in.
        returned_authors = meta_mod.record_author_names(result)
        if returned_authors:
            existing_author = author or \
                (job.get("metadata") or {}).get("author") or ""
            kept_author = meta_mod.choose_single_author(
                existing_author, returned_authors)
            result["author"] = kept_author
            result["authors"] = kept_author
            result["author_list"] = [kept_author]
        # The user asked for this record and sees it in the
        # fields: it is the accepted lookup from here on, and the
        # build-time stage must not second-guess it.
        result["lookup_status"] = "accepted"
        flog.log_info(job_id, "metadata",
                      f"{source} lookup OK: '{result.get('title')}' by "
                      f"{result.get('author')} (ASIN {result.get('asin')}, "
                      f"series: {result.get('series')} {result.get('series_position')}, "
                      f"year {result.get('year')})",
                      outcome="success",
                      extra={"asin": result.get("asin"), "api_url": api_url,
                             "source": source})
        if source == "apple-books":
            # Apple fills what it knows; blanks (chapters, and
            # narrator/runtime/series when not explicit) must not
            # erase values already on the job.
            merged = dict(job.get("metadata", {}))
            merged.update({key: value for key, value in result.items()
                           if value not in ("", [], None)})
            job["metadata"] = merged
            result = merged
        else:
            job["metadata"] = {**job.get("metadata", {}), **result}
        job["metadata_source"] = source
        save_job(job)
        return jsonify({"ok": True, "metadata": result, "job": job})
    except Exception as exc:  # noqa: BLE001 — exact failure must reach the UI
        reason = (f"Metadata lookup failed (asin={asin or 'none'}, "
                  f"title={title or 'none'}, api={api_url}): {exc}")
        flog.log_error(job_id, "metadata", reason, outcome="FAIL")
        # Lookup failure never blocks the job: manual fields stay usable.
        job["metadata_error"] = reason
        save_job(job)
        return jsonify({"ok": False, "error": reason,
                        "fallback": "manual — edit the fields below and build anyway."}), 502


@app.route("/api/jobs/<job_id>/fields", methods=["POST"])
def job_fields(job_id):
    """Edit a queued / in-review job's metadata or file order
    before it starts building. (The queue row's Edit button.)"""
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") not in ("created", "queued"):
        return jsonify({"ok": False,
                        "error": f"Job is {job.get('status')} — it can no "
                                 f"longer be edited."}), 409
    data = request.get_json(force=True) or {}
    if isinstance(data.get("metadata"), dict):
        job["metadata"] = {**job.get("metadata", {}), **data["metadata"]}
        # Hand-edited fields are authoritative: the build-time
        # lookup stage skips manual jobs entirely.
        job["metadata"]["lookup_status"] = "manual"
        job["metadata_source"] = "manual"
    if isinstance(data.get("files"), list) and data["files"]:
        job["files"] = data["files"]
    save_job(job)
    flog.log_info(job_id, "queue",
                  "Job details edited before building "
                  f"(title='{job.get('metadata', {}).get('title')}', "
                  f"{len(job.get('files') or [])} file(s)).",
                  outcome="success")
    return jsonify({"ok": True, "job": _with_live_position(job)})


@app.route("/api/jobs/<job_id>/resort", methods=["POST"])
def job_resort(job_id):
    """Re-run auto-sort on a job's files, discarding any manual
    reordering done since the job was created — the fix for an
    order scrambled by scrolling (or by hand). Only before the
    build starts; a building / finished job's order is final.
    Chapter titles edited so far survive: auto_sort keeps every
    field it does not set itself."""
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") not in ("created", "queued"):
        return jsonify({"ok": False,
                        "error": f"Job is {job.get('status')} — its order "
                                 f"can no longer be re-sorted."}), 409
    files = job.get("files") or []
    if not files:
        return jsonify({"ok": False, "error": "Job has no files to sort."}), 400
    result = auto_sort(files)
    job["files"] = result["ordered"]
    job["warnings"] = result["warnings"]
    job["sort_summary"] = result["summary"]
    save_job(job)
    flog.log_info(job_id, "sort",
                  f"Order re-sorted by auto-sort: {len(result['ordered'])} "
                  f"file(s), {result['summary']['high']} high confidence — "
                  f"manual reordering discarded.",
                  outcome="success")
    return jsonify({"ok": True, "job": _with_live_position(job)})


@app.route("/api/jobs/<job_id>/rename-chapters", methods=["POST"])
def job_rename_chapters(job_id):
    """Bulk-rename every file's chapter title — the title Plex
    shows for that file's chapter in the finished .m4b.

    Two-step, by design: with ``apply`` false (or absent) it only
    returns the planned titles so the UI can show the full list
    for the user to verify the files are in the right order first.
    With ``apply`` true it writes the titles and saves the job.
    ``mode`` is "numbered" (Chapter 01, Chapter 02, ...) or
    "metadata" (real book-chapter titles from the audnexus chapter
    list, mapped by time — see chapters.py). An optional ``files``
    list in the body is the base order, so the preview matches
    what is on screen even if the order was changed there and not
    yet saved; otherwise the job's saved files are used. Only
    before the build starts."""
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") not in ("created", "queued"):
        return jsonify({"ok": False,
                        "error": f"Job is {job.get('status')} — its chapter "
                                 f"titles can no longer be renamed."}), 409
    data = request.get_json(force=True) or {}
    mode = (data.get("mode") or "numbered").strip()
    if mode not in ("numbered", "metadata"):
        return jsonify({"ok": False,
                        "error": f"Unknown rename mode '{mode}'."}), 400
    files = data.get("files")
    if not (isinstance(files, list) and files):
        files = job.get("files") or []
    if not files:
        return jsonify({"ok": False, "error": "Job has no files to rename."}), 400
    chapters = (job.get("metadata") or {}).get("chapters") or []
    try:
        planned, warnings = chapters_mod.plan_rename(files, chapters, mode)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    if not data.get("apply"):
        return jsonify({"ok": True, "mode": mode, "preview": planned,
                        "warnings": warnings})
    for f, p in zip(files, planned):
        f["chapter_title"] = p["new"]
    job["files"] = files
    save_job(job)
    flog.log_info(job_id, "rename",
                  f"Chapter titles renamed ({mode}): {len(planned)} file(s) — "
                  f"first '{planned[0]['new']}', last "
                  f"'{planned[-1]['new']}'.",
                  outcome="success")
    return jsonify({"ok": True, "mode": mode, "applied": len(planned),
                    "warnings": warnings,
                    "job": _with_live_position(job)})


@app.route("/api/jobs/<job_id>/confirm", methods=["POST"])
def job_confirm(job_id):
    """Confirm the reviewed order/metadata: the job joins the build
    queue (it does NOT start immediately — one build at a time)."""
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") in ("queued", "building"):
        return jsonify({"ok": False, "error": "Job is already queued/building."}), 409
    if job.get("status") == "done":
        return jsonify({"ok": False, "error": "Job is already done."}), 409
    if job.get("status") == "cancelled":
        return jsonify({"ok": False, "error": "Job was cancelled — start it again from Browse."}), 409
    data = request.get_json(force=True) or {}
    ordered = data.get("files") or job.get("files") or []
    metadata = data.get("metadata") or job.get("metadata") or {}
    if not ordered:
        return jsonify({"ok": False, "error": "No files in the confirmed order."}), 400
    if not (metadata.get("title") or "").strip():
        return jsonify({"ok": False, "error": "A book title is required before building."}), 400
    # The confirmed order is the truth from here on.
    job["files"] = ordered
    job["metadata"] = metadata
    job["needs_review"] = False
    job["error"] = ""
    job["cancel_requested"] = False
    save_job(job)
    flog.log_info(job_id, "build",
                  f"Order confirmed by user: {len(ordered)} file(s), "
                  f"title='{metadata.get('title')}' author='{metadata.get('author')}' "
                  f"— joining the build queue.",
                  outcome="success")
    job = _enqueue_job(job)
    return jsonify({"ok": True, "job": _with_live_position(job)})


# ---------------------------------------------------------------------------
# API — the queue itself
# ---------------------------------------------------------------------------

@app.route("/api/queue")
def queue_api():
    _ensure_runner()
    active = _queue_order()
    queue = []
    for i, job in enumerate(active):
        job = dict(job)
        job["queue_position"] = i + 1
        queue.append(job)
    review = [j for j in list_jobs() if j.get("status") == "created"]
    review.sort(key=lambda j: j.get("created", ""))
    return jsonify({"ok": True, "queue": queue, "needs_review": review,
                    "server_status": _server_status_snapshot(),
                    "counts": {"queued": sum(1 for j in queue if j["status"] == "queued"),
                               "building": sum(1 for j in queue if j["status"] == "building"),
                               "needs_review": len(review)}})


@app.route("/api/queue", methods=["POST"])
def queue_bulk_api():
    """Queue lots of items at once: one queue entry per book/folder.
    Single-file items auto-queue; multi-file items are created in
    review state (they still need their order checked) and join the
    build queue once confirmed. Empty folders are reported, not queued.
    So are folders already queued, building, or waiting for review —
    reported as duplicates, never queued twice."""
    if setup_status()["setup_required"]:
        return jsonify({"ok": False, "setup_required": True,
                        "error": "Finish first-run setup first."}), 400
    data = request.get_json(force=True) or {}
    items = data.get("items")
    if items is None:
        items = ([{"folder": data["folder"]}] if data.get("folder")
                 else ([{"file": data["file"]}] if data.get("file") else []))
    if not isinstance(items, list) or not items:
        return jsonify({"ok": False, "error": "Nothing to queue — pick at least one folder or file."}), 400
    results = []
    queued_n = 0
    review_n = 0
    for item in items:
        if not isinstance(item, dict):
            results.append({"item": item, "route": "error",
                            "error": "Bad queue item (expected {folder} or {file})."})
            continue
        if item.get("file"):
            rel = str(item["file"]).strip()
            path = _resolve_source_path(rel)
            if path is None or not os.path.isfile(path):
                results.append({"item": rel, "route": "error",
                                "error": f"File not found: {rel}"})
                continue
            dup = _active_job_for_file(path)
            if dup is not None:
                results.append({"item": rel, "route": "duplicate",
                                "error": _duplicate_message(dup),
                                "job_id": dup["id"]})
                continue
            job, route = _create_single_file_job(path)
            if route == "review":
                review_n += 1
                results.append({"item": rel, "route": "review",
                                "job_id": job["id"],
                                "title": (job.get("metadata") or {}).get("title"),
                                "note": "Needs review first — "
                                        + "; ".join(job.get("validation_issues") or [])})
                continue
            job = _enqueue_job(job)
            queued_n += 1
            if route == "direct":
                results.append({"item": rel, "route": "direct",
                                "job_id": job["id"],
                                "title": (job.get("metadata") or {}).get("title"),
                                "note": "Already a complete .m4b — will be placed in Plex as-is."})
            else:
                results.append({"item": rel, "route": "auto_queue", "job_id": job["id"],
                                "title": (job.get("metadata") or {}).get("title")})
            continue
        rel = str(item.get("folder") or "").strip()
        folder = _resolve_source_path(rel)
        if folder is None or not os.path.isdir(folder):
            results.append({"item": rel, "route": "error",
                            "error": f"Folder not found: {rel}"})
            continue
        dup = _active_job_for_folder(folder)
        if dup is not None:
            results.append({"item": rel, "route": "duplicate",
                            "error": _duplicate_message(dup),
                            "job_id": dup["id"]})
            continue
        try:
            job, route = _create_job_record(folder)
        except ValueError as exc:
            results.append({"item": rel, "route": "empty", "error": str(exc)})
            flog.log_warn(None, "queue",
                          f"Bulk queue skipped empty folder {rel}: {exc}",
                          outcome="warning")
            continue
        if route in ("auto_queue", "direct"):
            job = _enqueue_job(job)
            queued_n += 1
            results.append({"item": rel, "route": route, "job_id": job["id"],
                            "title": (job.get("metadata") or {}).get("title"),
                            "note": ("Already a complete .m4b — will be placed "
                                     "in Plex as-is.") if route == "direct" else ""})
        else:
            review_n += 1
            results.append({"item": rel, "route": "review", "job_id": job["id"],
                            "title": (job.get("metadata") or {}).get("title"),
                            "note": ("Needs review first — "
                                     + "; ".join(job.get("validation_issues") or []))
                                    if job.get("validation_issues") else
                                    "Needs order review — open it from the queue to check, then confirm."})
    flog.log_info(None, "queue",
                  f"Bulk queue: {len(items)} item(s) picked — {queued_n} auto-queued, "
                  f"{review_n} need order review, "
                  f"{len(results) - queued_n - review_n} skipped/failed.",
                  outcome="success")
    return jsonify({"ok": True, "results": results,
                    "queued": queued_n, "needs_review": review_n})


@app.route("/api/queue/<job_id>/cancel", methods=["POST"])
def queue_cancel_api(job_id):
    ok, msg = _cancel_job(job_id)
    job = load_job(job_id)
    return jsonify({"ok": ok, "message": msg,
                    "job": _with_live_position(job) if job else None}), \
        (200 if ok else 400)


@app.route("/api/queue/<job_id>", methods=["DELETE"])
def queue_delete(job_id):
    ok, msg = _remove_job(job_id)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/queue/clear", methods=["POST"])
def queue_clear_api():
    """Bulk clear: which=finished (done+failed+cancelled), done, failed,
    or cancelled. Only job records are removed — never source files,
    never finished Plex output."""
    data = request.get_json(force=True) or {}
    which = (data.get("which") or "finished").strip().lower()
    wanted = {"done", "failed", "cancelled"} if which == "finished" \
        else {which}
    if not wanted <= {"done", "failed", "cancelled"}:
        return jsonify({"ok": False,
                        "error": f"Unknown clear target: {which} "
                                 f"(use finished, done, failed, or cancelled)."}), 400
    removed = 0
    for job in list(list_jobs()):
        if job.get("status") in wanted:
            ok, _msg = _remove_job(job["id"])
            if ok:
                removed += 1
    flog.log_info(None, "queue",
                  f"Cleared {removed} {which} job(s) from the queue. "
                  f"Source files and Plex output were NOT touched.",
                  outcome="success")
    return jsonify({"ok": True, "removed": removed, "which": which})


# ---------------------------------------------------------------------------
# API — cleanup (safe-to-delete processed originals)
# ---------------------------------------------------------------------------

def _kept_path() -> str:
    return os.path.join(DATA_DIR, "cleanup-kept.json")


def _load_kept() -> set[str]:
    try:
        with open(_kept_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return {str(p) for p in data} if isinstance(data, list) else set()
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return set()


def _save_kept(kept: set[str]) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_kept_path(), "w", encoding="utf-8") as fh:
        json.dump(sorted(kept), fh, indent=2)


def _cleanup_scan(show_kept: bool = False) -> dict:
    """Run the matcher and split out kept items (kept items never
    re-appear on the safe list unless show_kept is on)."""
    scan = cleanup_mod.scan_cleanup(_processed_dir(),
                                    SETTINGS.get("output_dir", ""),
                                    list_jobs())
    kept = _load_kept()
    kept_items = [i for i in scan["safe"] if i["processed_path"] in kept]
    scan["safe"] = [i for i in scan["safe"] if i["processed_path"] not in kept]
    scan["total_reclaimable_bytes"] = sum(
        i.get("processed_size", 0) for i in scan["safe"])
    scan["total_reclaimable_count"] = len(scan["safe"])
    scan["kept"] = kept_items if show_kept else []
    scan["kept_count"] = len(kept_items)
    scan["processed_dir"] = _processed_dir()
    return scan


@app.route("/api/cleanup")
def cleanup_api():
    if setup_status()["setup_required"]:
        return jsonify({"ok": False, "setup_required": True,
                        "error": "Finish first-run setup first."}), 400
    show_kept = request.args.get("show_kept") in ("1", "true", "yes")
    scan = _cleanup_scan(show_kept=show_kept)
    return jsonify({"ok": True, **scan})


@app.route("/api/cleanup/keep", methods=["POST"])
def cleanup_keep_api():
    """Take one safe item OFF the delete list (Keep) — or put it
    back (Un-keep). Kept items stay in Processed and are excluded
    from this and later cleanup runs until un-kept."""
    data = request.get_json(force=True) or {}
    path = (data.get("processed_path") or "").strip()
    if not path:
        return jsonify({"ok": False, "error": "No processed path given."}), 400
    kept = _load_kept()
    if data.get("keep", True):
        kept.add(path)
        action = "kept (removed from the delete list)"
    else:
        kept.discard(path)
        action = "un-kept (back on the delete list if still safe)"
    _save_kept(kept)
    flog.log_info(None, "cleanup", f"Processed item {action}: {path}",
                  outcome="success")
    return jsonify({"ok": True, "kept_count": len(kept)})


@app.route("/api/cleanup/delete", methods=["POST"])
def cleanup_delete_api():
    """Delete the listed safe items — but ONLY after re-verifying
    each one against a fresh scan (the list on the phone may be
    stale). Stops at the first failure and reports it, leaving the
    rest untouched. Only paths inside Processed are ever deleted."""
    data = request.get_json(force=True) or {}
    paths = data.get("processed_paths") or []
    if not isinstance(paths, list) or not paths:
        return jsonify({"ok": False,
                        "error": "Nothing to delete — the safe list is empty."}), 400
    processed_dir = _processed_dir()
    scan = _cleanup_scan(show_kept=False)
    safe_by_path = {i["processed_path"]: i for i in scan["safe"]}
    # Re-verify every requested path against the fresh safe list,
    # in the order given; stop at the first problem.
    to_delete = []
    for path in paths:
        if path not in safe_by_path:
            flog.log_error(None, "cleanup",
                           f"Delete refused: {path} is not on the current "
                           f"safe list (re-check it first) — stopping, "
                           f"nothing deleted for this or later items.",
                           outcome="FAIL")
            return jsonify({"ok": False,
                            "error": f"Delete refused: {path} is not on the "
                                     f"current safe list. Re-check the list "
                                     f"and try again — nothing was deleted.",
                            "failed": {"path": path,
                                       "reason": "Not on the current safe list."},
                            "deleted": [], "freed_bytes": 0}), 400
        to_delete.append(safe_by_path[path])
    result = cleanup_mod.delete_processed_items(processed_dir, to_delete)
    for item in result["deleted"]:
        flog.log_info(None, "cleanup",
                      f"Deleted processed originals: {item['path']} "
                      f"({item['size'] / 1e6:.1f} MB freed) — "
                      f"'{item.get('title', '')}' by {item.get('author', '')}. "
                      f"Completed .m4b in the output tree was NOT touched.",
                      outcome="success")
    if result["failed"] is not None:
        flog.log_error(None, "cleanup",
                       f"Cleanup stopped: {result['failed']['reason']} "
                       f"({len(result['deleted'])} item(s) were already deleted).",
                       outcome="FAIL")
        return jsonify({"ok": False, "error": result["failed"]["reason"],
                        "failed": result["failed"],
                        "deleted": result["deleted"],
                        "freed_bytes": result["freed_bytes"]}), 500
    flog.log_info(None, "cleanup",
                  f"Cleanup deleted {len(result['deleted'])} item(s), "
                  f"freed {result['freed_bytes'] / 1e6:.1f} MB.",
                  outcome="success")
    return jsonify({"ok": True, "deleted": result["deleted"],
                    "freed_bytes": result["freed_bytes"],
                    "failed": None})


# ---------------------------------------------------------------------------
# API — health review (quarantined files awaiting a human decision)
# ---------------------------------------------------------------------------

def _review_jobs() -> list[dict]:
    held = [j for j in list_jobs()
            if j.get("status") == "needs_health_review"]
    held.sort(key=lambda j: j.get("held_at") or j.get("created", ""))
    return held


@app.route("/api/review")
def review_api():
    """Held items: finished files the health check would not let
    into Plex, with their verdict + diagnoses attached."""
    jobs = []
    for job in _review_jobs():
        report = health_mod.load_health_report(JOBS_DIR, job["id"])
        jobs.append({**job, "health_report": report})
    return jsonify({"ok": True, "review": jobs,
                    "count": len(jobs),
                    "review_dir": _review_dir()})


# API — temp folder check (stuck staging files)
# ---------------------------------------------------------------------------
# The temp folder holds staging files while a build runs; a failed
# build, a cancelled job, or a crashed move can leave a finished
# .m4b sitting there instead of in Plex — and nothing watched for
# it (Magic Tree House sat in temp unnoticed since 2026-12-02).
# This check lists those strays so they can be placed or deleted.
# It is a stuck-project viewer, not a chore list: per-job cover
# temps left by finished projects (or by jobs whose records are
# gone) are swept automatically, because the cover has already
# been embedded/copied where it belongs — for a held book that is
# the Review copy Approve reads, never this temp original.

TEMP_STAGING_SUFFIXES = ("-output.m4b", "-place.m4b")
TEMP_COVER_SUFFIX = "-cover.jpg"
# Cover temps are disposable once the runner has exited. Held
# books belong here too, even though needs_health_review is an
# active status for folder ownership: Approve uses the Review
# copy of the cover, not temp/<jobid>-cover.jpg.
TEMP_COVER_SWEEP_STATUSES = {
    "done", "failed", "cancelled", "rejected", "needs_health_review",
}
# The only states in which a cover temp may still be needed by a
# runner that has not finished: waiting for order review
# ("created"), queued, or building. Any other unrecognized status
# is not provably dead, so it is listed for a manual decision
# rather than swept.
TEMP_COVER_KEEP_STATUSES = {"created", "queued", "building"}


def _fmt_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _temp_dir() -> str:
    return (SETTINGS.get("temp_dir") or "").strip()


def _sweep_dead_cover_temp(path: str, job_id: str, temp_dir: str,
                           owner_status: str | None) -> bool:
    """Delete one provably-dead ``temp/<jobid>-cover.jpg``.

    Exact-path discipline, mirroring
    ``_remove_downloaded_cover_temp``: only the named job's cover
    directly inside the temp folder can go. Returns True when the
    file is gone afterwards. A failure is logged and returns
    False so the caller leaves the file listed; this helper never
    raises into the temp-check endpoint."""
    expected = os.path.join(temp_dir, f"{job_id}{TEMP_COVER_SUFFIX}")
    if os.path.normpath(path) != os.path.normpath(expected):
        return False
    log_job_id = job_id if owner_status is not None else None
    try:
        os.remove(path)
    except FileNotFoundError:
        return True
    except OSError as exc:
        flog.log_warn(log_job_id, "temp-check",
                      f"Could not auto-clean leftover cover temp "
                      f"{path}: {exc}")
        return False
    owner = (f"job {job_id} is {owner_status}"
             if owner_status is not None else "no job record")
    flog.log_info(log_job_id, "temp-check",
                  f"Auto-cleaned leftover cover temp: {path} ({owner}).",
                  outcome="success")
    return True


def _temp_check() -> dict:
    """Stuck audiobooks + unswept clutter currently in temp.

    Stuck = a finished .m4b staging file whose job is not active
    (failed, cancelled, done, or no job record at all). Files from
    active jobs are never listed; stuck books stay manual
    Place/Delete decisions and are never swept.

    Per-job cover temps are swept automatically when their job is
    finished (done / failed / cancelled / rejected / held for
    health review) or its record is gone. Covers belonging to a
    created / queued / building job are kept and listed without a
    Delete action, as are covers whose deletion failed or whose
    job status is unrecognized. The shared build intermediates
    (ffmetadata.txt, concat.txt, output.m4b,
    rewrite-ffmetadata.txt) are overwritten by every build under
    fixed names, so they can never accumulate and are never
    listed. Unrecognized temp files are never swept or listed.
    """
    temp_dir = _temp_dir()
    stuck, leftovers = [], []
    cleaned_leftovers = 0
    if not temp_dir or not os.path.isdir(temp_dir):
        return {"temp_dir": temp_dir, "stuck": stuck,
                "leftovers": leftovers,
                "cleaned_leftovers": cleaned_leftovers}
    jobs = {j.get("id"): j for j in list_jobs()}
    now = time.time()
    try:
        names = sorted(os.listdir(temp_dir))
    except OSError as exc:
        flog.log_warn(None, "temp-check",
                      f"Could not list temp folder {temp_dir}: {exc}")
        return {"temp_dir": temp_dir, "stuck": stuck,
                "leftovers": leftovers,
                "cleaned_leftovers": cleaned_leftovers}
    for name in names:
        path = os.path.join(temp_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            mtime = os.path.getmtime(path)
            size = os.path.getsize(path)
        except OSError:
            mtime, size = now, 0
        age_sec = now - mtime
        job_id = None
        for suffix in TEMP_STAGING_SUFFIXES:
            if name.endswith(suffix):
                job_id = name[: -len(suffix)]
                break
        if job_id is not None:
            job = jobs.get(job_id)
            if job is not None and job.get("status") in ACTIVE_JOB_STATUSES:
                continue
            dest = (job or {}).get("output_path") or ""
            stuck.append({
                "filename": name, "size": size,
                "age_sec": age_sec, "age": _fmt_age(age_sec),
                "job_id": job_id,
                "job_title": ((job or {}).get("metadata") or {}).get("title")
                            or (job or {}).get("folder") or "",
                "job_status": (job or {}).get("status") or "unknown",
                "can_place": bool(job) and bool(dest),
                "destination": dest,
            })
            continue
        # Leftover clutter is per-job covers only. The shared
        # intermediates (ffmetadata.txt, concat.txt, output.m4b,
        # rewrite-ffmetadata.txt) are regenerating build inputs,
        # overwritten by every build under fixed names — they can
        # never accumulate, and listing them after every build was
        # pure noise. Anything else unrecognized is left entirely
        # alone: not swept, not listed.
        if not name.endswith(TEMP_COVER_SUFFIX):
            continue
        cover_job_id = name[: -len(TEMP_COVER_SUFFIX)]
        if not cover_job_id:
            continue
        owner = jobs.get(cover_job_id)
        owner_status = owner.get("status") if owner is not None else None
        if owner is None or owner_status in TEMP_COVER_SWEEP_STATUSES:
            if _sweep_dead_cover_temp(path, cover_job_id, temp_dir,
                                      owner_status):
                cleaned_leftovers += 1
                continue
            # Deletion failed (already logged): fall through and
            # list it so the manual Delete button remains.
        leftovers.append({
            "filename": name, "size": size,
            "age_sec": age_sec, "age": _fmt_age(age_sec),
            "job_id": cover_job_id,
            "job_status": owner_status or "unknown",
            # An active job may still need its cover; everything
            # else listed here (failed sweep, unrecognized status)
            # keeps the manual Delete decision.
            "can_delete": owner_status not in TEMP_COVER_KEEP_STATUSES,
        })
    stuck.sort(key=lambda item: item["age_sec"], reverse=True)
    leftovers.sort(key=lambda item: item["age_sec"], reverse=True)
    return {"temp_dir": temp_dir, "stuck": stuck,
            "leftovers": leftovers,
            "cleaned_leftovers": cleaned_leftovers}


@app.route("/api/temp-check")
def temp_check_api():
    """Stuck audiobooks in temp; dead cover leftovers auto-swept."""
    return jsonify({"ok": True, **_temp_check()})


def _resolve_temp_file(filename):
    """(path, error_response): a posted temp filename resolved to a
    path inside the temp folder, or a short refusal when the name
    is bad or the file is not there."""
    temp_dir = _temp_dir()
    if not filename or filename != os.path.basename(filename):
        return None, (jsonify({"ok": False, "error": "Bad filename."}), 400)
    path = os.path.join(temp_dir, filename)
    if not _is_inside(temp_dir, path) or not os.path.isfile(path):
        return None, (jsonify({"ok": False,
                               "error": "File not in temp folder."}), 404)
    return path, None


@app.route("/api/temp-check/place", methods=["POST"])
def temp_check_place_api():
    """Place a stuck staging file into its job's Plex destination
    (cross-device-safe move). Refuses when the destination already
    exists rather than overwriting it. The job is marked done —
    the book is in Plex now — but the originals are left where
    they are; Cleanup handles those."""
    data = request.get_json(force=True, silent=True) or {}
    filename = (data.get("filename") or "").strip()
    path, err = _resolve_temp_file(filename)
    if err is not None:
        return err
    check = _temp_check()
    item = next((s for s in check["stuck"] if s["filename"] == filename),
                None)
    if item is None:
        return jsonify({"ok": False,
                        "error": "File is not stuck — its job is "
                                 "still active."}), 409
    if not item["can_place"]:
        return jsonify({"ok": False,
                        "error": "No job or destination — cannot "
                                 "place."}), 409
    dest = item["destination"]
    if not _is_inside(SETTINGS.get("output_dir", ""), dest):
        return jsonify({"ok": False,
                        "error": "Refusing to place outside the "
                                 "Plex folder."}), 400
    if os.path.exists(dest):
        return jsonify({"ok": False,
                        "error": f"Already in Plex: {dest}"}), 409
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        build_mod.move_file(path, dest)
    except OSError as exc:
        flog.log_error(item["job_id"], "temp-check",
                       f"Place FAILED moving {path} to {dest}: {exc}",
                       outcome="FAIL")
        return jsonify({"ok": False,
                        "error": f"Could not move the file into "
                                 f"Plex: {exc}"}), 500
    job = load_job(item["job_id"])
    if job is not None:
        job["status"] = "done"
        job["stage"] = "done"
        job["progress_pct"] = 100
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        job["placed_from_temp"] = True
        save_job(job)
    flog.log_info(item["job_id"], "temp-check",
                  f"PLACED stuck temp file in Plex: {path} -> {dest}",
                  outcome="success")
    return jsonify({"ok": True, "destination": dest})


@app.route("/api/temp-check/delete", methods=["POST"])
def temp_check_delete_api():
    """Delete a stuck file or unswept leftover from the temp
    folder (confirmed in the UI first). The job record is left
    alone — only the stray file goes. A dead cover temp is swept
    by the check itself, so deleting one is already done; an
    active job's cover is refused."""
    data = request.get_json(force=True, silent=True) or {}
    filename = (data.get("filename") or "").strip()
    path, err = _resolve_temp_file(filename)
    if err is not None:
        return err
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    check = _temp_check()
    leftover = next((s for s in check["leftovers"]
                     if s["filename"] == filename), None)
    if leftover is not None and not leftover.get("can_delete", True):
        return jsonify({"ok": False,
                        "error": "File is in use — its job is "
                                 "still active."}), 409
    known = any(s["filename"] == filename for s in check["stuck"]) or \
        leftover is not None
    if not known:
        # The check sweeps dead cover temps itself: if this one
        # vanished during the check, the delete is already done.
        if filename.endswith(TEMP_COVER_SUFFIX) and \
                not os.path.exists(path):
            return jsonify({"ok": True, "size": size,
                            "auto_cleaned": True})
        return jsonify({"ok": False,
                        "error": "File is not listed — its job is "
                                 "still active."}), 409
    try:
        os.remove(path)
    except OSError as exc:
        return jsonify({"ok": False,
                        "error": f"Could not delete the file: {exc}"}), 500
    job_id = None
    for suffix in TEMP_STAGING_SUFFIXES:
        if filename.endswith(suffix):
            job_id = filename[: -len(suffix)]
            break
    flog.log_info(job_id, "temp-check",
                  f"DELETED stuck temp file: {path} "
                  f"({size / 1e6:.1f} MB freed).", outcome="success")
    return jsonify({"ok": True, "size": size})


def _batch_log(stage, level, msg, **kw):
    """build.py's log(stage, level, msg) shape -> the app log."""
    if level == "ERROR":
        flog.log_error(None, "batch-update", msg, **kw)
    elif level == "WARN":
        flog.log_warn(None, "batch-update", msg, **kw)
    else:
        flog.log_info(None, "batch-update", msg, **kw)


def _batch_lookup(title: str, author: str, duration: float):
    """Audnexus edition lookup for the batch scan. Best-effort:
    any failure returns None and the scan moves on without it —
    a lookup must never block a scan, and the 25% runtime guard
    in pick_best_edition keeps a wrong edition out."""
    try:
        return meta_mod.search_best(
            title, author, duration, file_count=1,
            api_url=SETTINGS.get("audnexus_url") or meta_mod.DEFAULT_API_URL)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Batch-update scan state — the scan runs in a background thread and its
# state (status, progress, full results) is persisted in ./data, so a
# page refresh restores the button state, the progress and the results
# instead of losing them. Disk is the source of truth: GET loads the
# file every time, so even a server restart restores the last scan.
# _batch_scan_active is process-local — it is True only while a scan
# thread is alive here, so a state left "running" with the flag False
# means the server restarted mid-scan and is reported failed, never
# left spinning forever. The flag also guards the double-scan: a
# second POST while one runs returns the running status and starts
# nothing new.
# ---------------------------------------------------------------------------

_BATCH_SCAN_PROGRESS_SAVE_INTERVAL = 1.0  # seconds; tests may set to 0
_batch_scan_lock = threading.Lock()
_batch_scan_active = False
_batch_scan_thread: threading.Thread | None = None
_batch_scan_progress_saved_at = 0.0


def _batch_scan_path() -> str:
    return os.path.join(DATA_DIR, "batch_scan.json")


def _batch_scan_default_state() -> dict:
    return {
        "status": "idle", "stage": None,
        "started_at": None, "finished_at": None,
        "progress_scanned": 0, "progress_total": None,
        "progress_applied": 0, "progress_problems": 0,
        "progress_already_fine": 0,
        "progress_fix_total": 0, "progress_fix_remaining": 0,
        "output_dir": "", "plex_configured": False,
        "scanned": 0, "already_fine": 0,
        "applied": [], "problems": [], "summary": None,
        "author_splits": [],
        "author_split_note": "", "series_list": [], "error": None,
    }


def _load_batch_scan_state() -> dict:
    """The persisted scan state; missing or corrupt file -> idle."""
    try:
        with open(_batch_scan_path(), encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict) or "status" not in state:
            return _batch_scan_default_state()
        merged = _batch_scan_default_state()
        merged.update(state)
        return merged
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return _batch_scan_default_state()


def _save_batch_scan_state(state: dict) -> None:
    """Atomic persist (temp file + rename) so a concurrent status
    read never sees a torn file. The rename goes through
    build.move_file — the codebase rule is no raw os.replace in
    app.py, and temp and target sit in the same directory, so it
    is the plain atomic rename."""
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = _batch_scan_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    build_mod.move_file(tmp, _batch_scan_path())


def _get_batch_scan_state() -> dict:
    """The current/last scan state; a state left "running" with no
    scan thread alive in this process means the server restarted
    mid-scan — report it failed rather than spinning forever. A
    finished state saved before the summary existed gets one
    derived from its persisted lists, so the tab restores the
    same summary after a refresh."""
    with _batch_scan_lock:
        state = _load_batch_scan_state()
        if state.get("status") == "running" and not _batch_scan_active:
            state.update({
                "status": "failed", "stage": None,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "error": "Scan interrupted — it did not finish.",
            })
            _save_batch_scan_state(state)
        elif state.get("status") == "done" and not state.get("summary"):
            state["summary"] = batch_mod.summarize_results(
                state.get("applied") or [], state.get("problems") or [],
                state.get("already_fine") or 0,
                scanned=state.get("scanned") or 0)
            _save_batch_scan_state(state)
        # Live folder counts, served only: the multi-file reason
        # is a scan-time snapshot, so recount each actionable
        # problem's folder now — the card shows how many .m4b
        # files share it today, not on scan day. The persisted
        # record is never rewritten here; this mutates the copy
        # loaded from disk, and nothing below saves it back.
        batch_mod.refresh_problem_folder_counts(state.get("problems"))
        # Same served-only treatment for failed problems saved
        # before the plain unreadable wording: a raw probe dump
        # saved as the reason is split into the plain reason +
        # technical detail, so those cards read plainly without
        # waiting for a re-scan.
        for problem in state.get("problems") or []:
            batch_mod.split_legacy_unreadable_reason(problem)
        return state


def _batch_scan_apply_resolutions(state, rows_to_remove,
                                  applied_entries) -> None:
    """Drop resolved rows from a loaded scan state's problems and
    (for approvals) append the applied entries, bumping the
    persisted summary's fixed counts. Caller holds
    _batch_scan_lock and saves the state afterwards. Applied
    entries are deduped by final path — re-approving a row that
    is already fixed (see already_applied_kinds) reports success
    but must not credit Fixed twice. The summary's
    needs_approval total is the scan-time anchor ("15 of 39")
    and is never rewritten; already_fine is untouched too."""
    paths = {r.get("path") for r in (rows_to_remove or [])
             if isinstance(r, dict) and r.get("path")}
    if paths:
        state["problems"] = [
            p for p in (state.get("problems") or [])
            if (p.get("path") or "") not in paths]
    if applied_entries:
        seen = {e.get("path") for e in (state.get("applied") or [])
                if isinstance(e, dict) and e.get("path")}
        fresh = []
        for entry in applied_entries:
            entry_path = (entry.get("path")
                          if isinstance(entry, dict) else "")
            if entry_path and entry_path in seen:
                continue
            fresh.append(entry)
        state.setdefault("applied", []).extend(fresh)
        summary = state.get("summary")
        if isinstance(summary, dict):
            fixed = summary.get("fixed")
            if isinstance(fixed, dict):
                fixed["total"] = len(state["applied"])
                for entry in fresh:
                    for kind in entry.get("applied") or []:
                        if kind in fixed:
                            fixed[kind] += 1


def _batch_scan_resolve(rows_to_remove, applied_entries) -> None:
    """Persist an approve/skip resolution: drop the resolved rows
    from the persisted problems and (for approvals) append the
    applied entries, bumping the persisted summary's fixed
    counts. Without this, approving or skipping only changed
    the page's in-memory list — the next tab open reloaded the
    saved state and every resolved card came back. Only a
    finished ("done") state is touched; anything else (no scan,
    running, failed) is left alone. The summary's
    needs_approval total is the scan-time anchor ("15 of 39")
    and is never rewritten — the frontend's needs line reads
    the live remaining from the problems list. already_fine is
    untouched too."""
    paths = {r.get("path") for r in (rows_to_remove or [])
             if isinstance(r, dict) and r.get("path")}
    if not paths and not applied_entries:
        return
    with _batch_scan_lock:
        state = _load_batch_scan_state()
        if state.get("status") != "done":
            return
        _batch_scan_apply_resolutions(state, rows_to_remove,
                                      applied_entries)
        _save_batch_scan_state(state)


def _batch_scan_migrate_once() -> None:
    """One-time reconciliation for scan states saved before
    approve/skip resolutions were persisted: a card the user
    already approved in-session (file moved + retagged, card
    still saved) would come back once and then fail Approve
    ("File is gone.") — reconcile it on the first status read
    instead. Acquires _batch_scan_lock itself; it is only called
    from the status route, before _get_batch_scan_state(), which
    takes the lock separately — never call it while the lock is
    already held. The marker is set even when nothing was
    resolved, so it never re-runs; a fresh scan sets the marker
    at completion (its problems are current by definition)."""
    with _batch_scan_lock:
        state = _load_batch_scan_state()
        if state.get("status") != "done":
            return
        if state.get("resolutions_persisted"):
            return
        output_dir = (SETTINGS.get("output_dir") or "").strip()
        resolved_rows, resolved_entries = [], []
        if output_dir and os.path.isdir(output_dir):
            for problem in state.get("problems") or []:
                if not isinstance(problem, dict):
                    continue
                kinds = batch_mod.already_applied_kinds(problem,
                                                        output_dir)
                if kinds is None:
                    continue
                final = (problem.get("destination")
                         or problem.get("path") or "")
                resolved_rows.append(problem)
                resolved_entries.append({**problem, "applied": kinds,
                                         "path": final})
        # Inline here rather than calling _batch_scan_resolve:
        # this function already holds the lock and that helper
        # takes it itself (plain Lock — nesting would deadlock).
        _batch_scan_apply_resolutions(state, resolved_rows,
                                      resolved_entries)
        state["resolutions_persisted"] = True
        _save_batch_scan_state(state)


def _batch_scan_save_progress(scanned=None, total=None, stage=None,
                              applied=None, problems=None,
                              already_fine=None, fix_total=None,
                              fix_remaining=None) -> None:
    """Persist scan progress and live fix counts, throttled to ~1
    write/sec so a big library does not rewrite the state file
    per book (a stage change always writes through). A poller
    just sees a slightly older count between writes — never a
    wrong one. Only the fields given are updated; the rest keep
    their last saved values."""
    global _batch_scan_progress_saved_at
    now = time.monotonic()
    with _batch_scan_lock:
        state = _load_batch_scan_state()
        if state.get("status") != "running":
            return
        stage_changed = stage is not None and state.get("stage") != stage
        if (not stage_changed
                and now - _batch_scan_progress_saved_at
                < _BATCH_SCAN_PROGRESS_SAVE_INTERVAL):
            return
        if scanned is not None:
            state["progress_scanned"] = scanned
        if total is not None:
            state["progress_total"] = total
        if stage is not None:
            state["stage"] = stage
        if applied is not None:
            state["progress_applied"] = applied
        if problems is not None:
            state["progress_problems"] = problems
        if already_fine is not None:
            state["progress_already_fine"] = already_fine
        if fix_total is not None:
            state["progress_fix_total"] = fix_total
        if fix_remaining is not None:
            state["progress_fix_remaining"] = fix_remaining
        _save_batch_scan_state(state)
        _batch_scan_progress_saved_at = now


def _batch_scan_progress(scanned: int, total: int, stage: str) -> None:
    """progress_fn for the scan: scanned/total/stage."""
    _batch_scan_save_progress(scanned=scanned, total=total, stage=stage)


def _batch_scan_counts(applied: int, problems: int,
                       already_fine: int, fix_total=None,
                       fix_remaining=None) -> None:
    """counts_fn for the scan: live fixed / needs-approval /
    already-fine counts, plus the fix countdown (total fixable
    files, and how many are still left to fix), under the same
    ~1/sec throttle as progress — the detail lists still wait
    for the end, but the summary counts climb while the scan
    runs and the remaining count ticks down to 0."""
    _batch_scan_save_progress(applied=applied, problems=problems,
                              already_fine=already_fine,
                              fix_total=fix_total,
                              fix_remaining=fix_remaining)


def _run_batch_scan(output_dir: str, temp_dir: str,
                    categories: list[str]) -> None:
    """The scan itself, off the request thread. Always ends by
    clearing the running flag — a crash mid-scan must not wedge
    the double-scan guard. The Logs "Scan: …" summary line is
    written here, exactly as the synchronous endpoint wrote it."""
    global _batch_scan_active
    try:
        result = batch_mod.run_scan(
            output_dir, temp_dir, lookup_fn=_batch_lookup,
            log=_batch_log, categories=categories,
            progress_fn=_batch_scan_progress,
            counts_fn=_batch_scan_counts,
            processed_dir=_processed_dir())
        plex_configured = bool((SETTINGS.get("plex_url") or "").strip()
                               and (SETTINGS.get("plex_token") or "")
                               .strip())
        with _batch_scan_lock:
            state = _load_batch_scan_state()
            summary = result.get("summary") or \
                batch_mod.summarize_results(
                    result["applied"], result["problems"],
                    result["already_fine"],
                    scanned=result["scanned"])
            state.update({
                "status": "done", "stage": None,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "progress_scanned": result["scanned"],
                "progress_total": result["scanned"],
                "progress_applied": len(result["applied"]),
                "progress_problems": len(result["problems"]),
                "progress_already_fine": result["already_fine"],
                "progress_fix_total": result["fix_total"],
                "progress_fix_remaining": 0,
                "plex_configured": plex_configured,
                "scanned": result["scanned"],
                "already_fine": result["already_fine"],
                "applied": result["applied"],
                "problems": result["problems"],
                "summary": summary,
                "author_splits": result["author_splits"],
                "author_split_note": result["author_split_note"],
                "series_list": result["series_list"],
                "resolutions_persisted": True,
                "error": None,
            })
            _save_batch_scan_state(state)
        flog.log_info(None, "batch-update",
                      f"Scan: {result['scanned']} book(s), "
                      f"{len(result['applied'])} fixed, "
                      f"{result['already_fine']} already fine, "
                      f"{len(result['problems'])} problem(s).",
                      outcome="success")
    except Exception as exc:
        with _batch_scan_lock:
            state = _load_batch_scan_state()
            state.update({
                "status": "failed", "stage": None,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "error": str(exc),
            })
            _save_batch_scan_state(state)
        flog.log_error(None, "batch-update", f"Scan failed: {exc}")
    finally:
        with _batch_scan_lock:
            _batch_scan_active = False


@app.route("/api/batch-update/scan", methods=["POST"])
def batch_update_scan_api():
    """One-button scan: starts the scan in a background thread and
    returns immediately with status running — the page polls
    /api/batch-update/status for progress and results, so a
    refresh mid-scan loses nothing. If a scan is already running,
    a second POST does NOT start another: it returns the running
    status instead. Small fixes apply themselves (title prefix,
    folder corrections, author canonicalisation, Genre
    categories); problems never apply themselves. The scan body
    may carry "categories" (string or list) — when absent, the
    saved Settings categories are used. Results (applied,
    problems, author splits, per-series list) are persisted in
    ./data, so the tab restores them on open."""
    global _batch_scan_active, _batch_scan_thread
    output_dir = (SETTINGS.get("output_dir") or "").strip()
    if not output_dir or not os.path.isdir(output_dir):
        return jsonify({"ok": False, "error": "Plex folder not set."}), 400
    data = request.get_json(force=True, silent=True) or {}
    if "categories" in data:
        categories = batch_mod.parse_categories(data.get("categories"))
    else:
        categories = batch_mod.parse_categories(
            SETTINGS.get("categories") or "")
    plex_configured = bool((SETTINGS.get("plex_url") or "").strip()
                           and (SETTINGS.get("plex_token") or "").strip())
    temp_dir = _temp_dir()
    with _batch_scan_lock:
        state = _load_batch_scan_state()
        if _batch_scan_active and state.get("status") == "running":
            return jsonify({"ok": True, "already_running": True, **state})
        # Flag True but state not running: the previous scan just
        # finished and its thread has not cleared the flag yet —
        # proceed; the new scan takes over the flag.
        _batch_scan_active = True
        state = _batch_scan_default_state()
        state.update({
            "status": "running", "stage": "scanning",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "output_dir": output_dir,
            "plex_configured": plex_configured,
        })
        _save_batch_scan_state(state)
        _batch_scan_thread = threading.Thread(
            target=_run_batch_scan,
            args=(output_dir, temp_dir, categories), daemon=True)
        _batch_scan_thread.start()
        return jsonify({"ok": True, "already_running": False, **state})


@app.route("/api/batch-update/status")
def batch_update_status_api():
    """The current/last batch scan state (status, progress, full
    results) — what the tab polls while a scan runs and loads on
    open so a refresh restores everything. The one-time
    migration runs first: a state saved before resolutions were
    persisted may still list cards the user already approved."""
    _batch_scan_migrate_once()
    return jsonify({"ok": True, **_get_batch_scan_state()})


@app.route("/api/batch-update/collections", methods=["POST"])
def batch_update_collections_api():
    """Build Plex collections for the series the scan found —
    user-initiated (the "Build collections in Plex" button),
    never automatic during the scan. One collection per series
    in the audiobook section only. The body carries the scan's
    "series_list"; Cadence resolves the books to Plex albums
    itself. Live verification against the real Plex is not
    possible from this VM (the 401 hop) — the request shapes
    are verified against a mock Plex in tests, and a run on the
    home server is the final proof."""
    plex_url = (SETTINGS.get("plex_url") or "").strip()
    plex_token = (SETTINGS.get("plex_token") or "").strip()
    if not plex_url or not plex_token:
        return jsonify({"ok": False,
                        "error": "Plex not configured — set the "
                                 "Plex URL and token in Settings."}), 400
    output_dir = (SETTINGS.get("output_dir") or "").strip()
    if not output_dir or not os.path.isdir(output_dir):
        return jsonify({"ok": False, "error": "Plex folder not set."}), 400
    data = request.get_json(force=True, silent=True) or {}
    result = plex_coll.build_collections(
        plex_url, plex_token, output_dir,
        data.get("series_list") or [], log=_batch_log)
    if not result.get("ok"):
        flog.log_error(None, "batch-update",
                       f"Build collections failed: "
                       f"{result.get('error')}")
        return jsonify({"ok": False,
                        "error": result.get("error")
                        or "Plex collections failed."}), 400
    flog.log_info(None, "batch-update",
                  f"Build collections: "
                  f"{len(result['results'])} series, section "
                  f"{result['section']['title']!r}.",
                  outcome="success")
    return jsonify({"ok": True, **result})


@app.route("/api/batch-update/approve", methods=["POST"])
def batch_update_approve_api():
    """Apply flagged problems the user approved, one row at a time.
    Each row is re-validated at apply time (file still exists,
    still in the Plex folder, current title/folder still match
    the scan) — a row that changed since the scan is skipped,
    never forced. Approval is what authorises an overwrite of an
    existing destination file; nothing else sets that flag. A row
    whose fix is already in place at its destination (approved
    in-session before resolutions were persisted) reports
    success instead of failing "File is gone." — the card is
    resolved and Fixed is credited, not re-tapped."""
    data = request.get_json(force=True, silent=True) or {}
    rows = data.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return jsonify({"ok": False, "error": "No rows selected."}), 400
    output_dir = (SETTINGS.get("output_dir") or "").strip()
    if not output_dir or not os.path.isdir(output_dir):
        return jsonify({"ok": False, "error": "Plex folder not set."}), 400
    temp_dir = _temp_dir()
    applied, skipped = [], []
    resolved_rows, resolved_entries = [], []
    for row in rows:
        if not isinstance(row, dict):
            skipped.append({"path": "", "reason": "Bad row."})
            continue
        result = batch_mod.apply_row(row, output_dir, temp_dir,
                                     log=_batch_log,
                                     allow_overwrite=True,
                                     processed_dir=_processed_dir())
        if result.get("ok"):
            applied.append(result)
            resolved_rows.append(row)
            resolved_entries.append({
                **row,
                "applied": result.get("applied") or [],
                "path": result.get("destination")
                        or row.get("path") or "",
            })
        else:
            kinds = batch_mod.already_applied_kinds(row, output_dir)
            if kinds is not None:
                final = row.get("destination") or row.get("path") or ""
                applied.append({"path": row.get("path") or "",
                                "ok": True, "applied": kinds,
                                "destination": final})
                resolved_rows.append(row)
                resolved_entries.append({**row, "applied": kinds,
                                         "path": final})
            else:
                skipped.append({
                    "path": result.get("path") or row.get("path") or "",
                    "reason": result.get("reason") or "Skipped."})
    if resolved_rows:
        # Persist the resolution: the approved rows leave the
        # saved problems and join the saved applied list, so the
        # cards do not come back on the next tab open. Rows that
        # were skipped ("Changed since scan.") are NOT resolved —
        # they still need approval.
        _batch_scan_resolve(resolved_rows, resolved_entries)
    flog.log_info(None, "batch-update",
                  f"Approve: {len(applied)} applied, "
                  f"{len(skipped)} skipped.",
                  outcome="success" if applied else "FAIL")
    return jsonify({"ok": True, "applied": applied, "skipped": skipped})


@app.route("/api/batch-update/skip", methods=["POST"])
def batch_update_skip_api():
    """Persist a skip: drop the given rows from the saved
    problems so the cards do not come back on the next tab
    open. Skipping touches nothing on disk and adds nothing to
    the fixed list — it only records that the user said no to
    these rows."""
    data = request.get_json(force=True, silent=True) or {}
    rows = [r for r in (data.get("rows") or [])
            if isinstance(r, dict)]
    if not rows:
        return jsonify({"ok": False, "error": "No rows selected."}), 400
    _batch_scan_resolve(rows, [])
    return jsonify({"ok": True, "skipped": len(rows)})


@app.route("/api/review/<job_id>/audio")
def review_audio_api(job_id):
    """Stream a held book's audio so the reviewer can hear its
    beginning and end before approving or rejecting it. Only for a
    job held for health review; the file must sit inside the Review
    folder. Range requests work (conditional=True) so a phone
    browser can seek and read the duration."""
    safe_id = "".join(c for c in job_id if c.isalnum() or c in "-_")
    job = load_job(safe_id) if safe_id else None
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") != "needs_health_review":
        return jsonify({"ok": False,
                        "error": f"Job is {job.get('status')} — only a held "
                                 f"job has audio to listen to."}), 404
    review_path = job.get("review_path") or ""
    if not review_path or not _is_inside(_review_dir(), review_path):
        return jsonify({"ok": False,
                        "error": "Refusing: held file is not inside the "
                                 "Review folder."}), 403
    if not os.path.isfile(review_path):
        return jsonify({"ok": False,
                        "error": f"Held file is gone: {review_path}. "
                                 f"Re-process the book from its original source folder."}), 404
    return send_file(review_path, mimetype="audio/mp4", conditional=True)


SOURCE_AUDIO_MIMETYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".m4b": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
}


@app.route("/api/review/<job_id>/source-audio/<int:index>")
def review_source_audio_api(job_id, index):
    """Stream one recorded source file for a held job.

    The reviewer can compare the held output with the original
    audio. Only the job's recorded ``files`` list can be addressed,
    by index; no caller-supplied path is accepted. The resolved
    file must remain under the mounted media root when one is
    configured (the normal Docker deployment). Range requests work
    so a phone browser can seek to the end.
    """
    safe_id = "".join(c for c in job_id if c.isalnum() or c in "-_")
    job = load_job(safe_id) if safe_id else None
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") != "needs_health_review":
        return jsonify({"ok": False,
                        "error": f"Job is {job.get('status')} — only a held "
                                 f"job has audio to listen to."}), 404
    files = job.get("files") or []
    if not isinstance(files, list) or index < 0 or index >= len(files):
        return jsonify({"ok": False,
                        "error": "Source file not found for this job."}), 404
    entry = files[index]
    source_path = entry.get("path") if isinstance(entry, dict) else ""
    if not source_path or not isinstance(source_path, str):
        return jsonify({"ok": False,
                        "error": "Source file not found for this job."}), 404
    root = mounted_root()
    if root and not _is_inside(root, source_path):
        return jsonify({"ok": False,
                        "error": "Refusing: source file is outside the "
                                 "mounted media folder."}), 403
    ext = os.path.splitext(source_path)[1].lower()
    mimetype = SOURCE_AUDIO_MIMETYPES.get(ext)
    if mimetype is None:
        return jsonify({"ok": False,
                        "error": "Refusing: recorded source is not an "
                                 "audio file."}), 403
    if not os.path.isfile(source_path):
        return jsonify({"ok": False,
                        "error": "Source file is gone."}), 404
    return send_file(source_path, mimetype=mimetype, conditional=True)


@app.route("/api/jobs/<job_id>/health")
def job_health_api(job_id):
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    report = health_mod.load_health_report(JOBS_DIR, job_id)
    if report is None and job.get("health"):
        report = {"verdict": job["health"].get("verdict"),
                  "diagnoses": job["health"].get("diagnoses", []),
                  "limited": job["health"].get("limited", False),
                  "chapters": [], "checks": []}
    if report is None:
        return jsonify({"ok": False,
                        "error": "No health report for this job yet — "
                                 "it has not finished building."}), 404
    return jsonify({"ok": True, "job_id": job_id, "job": job,
                    "health": report})


@app.route("/api/jobs/<job_id>/health/rerun", methods=["POST"])
def job_health_rerun_api(job_id):
    """Re-run the health check on the held file (cheap: it probes
    the Review file and re-compares against the recorded inputs
    and metadata). It updates the report but never auto-places —
    the file still waits for a human approve or reject."""
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") != "needs_health_review":
        return jsonify({"ok": False,
                        "error": f"Job is {job.get('status')} — only a held "
                                 f"job can have its health check re-run."}), 409
    review_path = job.get("review_path") or ""
    if not review_path or not os.path.isfile(review_path):
        return jsonify({"ok": False,
                        "error": f"Held file is gone: {review_path or '(no path recorded)'}. "
                                 f"Re-process the book from its original source folder."}), 404
    report = health_mod.run_health_check(
        review_path, job.get("files") or [], job.get("metadata") or {})
    health_mod.save_health_report(JOBS_DIR, job_id, report)
    job["health"] = {
        "verdict": report["verdict"], "limited": report["limited"],
        "expected_total": report["expected_total"],
        "actual_total": report["actual_total"],
        "missing": report["missing"],
        "diagnoses": report["diagnoses"]}
    save_job(job)
    flog.log_info(job_id, "health",
                  f"Health check re-run on the held file: "
                  f"{report['verdict'].upper()} — expected "
                  f"{report['expected_total']}, got "
                  f"{report['actual_total']}. "
                  + "; ".join(report["diagnoses"]),
                  outcome="success" if report["verdict"] in ("pass", "limited")
                  else "warning")
    return jsonify({"ok": True, "job": job, "health": report})


@app.route("/api/jobs/<job_id>/approve", methods=["POST"])
def job_approve_api(job_id):
    """Approve / "Looks OK, place it": move the held .m4b from
    Review to its correct Plex location (plus cover.jpg), mark the
    job Done, and record WHICH warning was overridden — the
    approval is on the record, not silent. Success path (2): the
    .m4b is in Plex now, so ONLY at this point do the originals
    move to Processed (same move as a passing build). If a move
    fails midway the job is still Done — with a warning naming the
    unmoved files — never Failed, since Plex already has the book."""
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") != "needs_health_review":
        return jsonify({"ok": False,
                        "error": f"Job is {job.get('status')} — only a held "
                                 f"job can be approved."}), 409
    review_path = job.get("review_path") or ""
    dest = job.get("output_path") or ""
    if not review_path or not os.path.isfile(review_path):
        return jsonify({"ok": False,
                        "error": f"Held file is gone: {review_path or '(no path recorded)'}. "
                                 f"Re-process the book from its original source folder."}), 404
    if not dest or not _is_inside(SETTINGS.get("output_dir", ""), dest):
        return jsonify({"ok": False,
                        "error": f"Refusing to place the file outside the "
                                 f"Plex output folder: {dest or '(no destination recorded)'}"}), 400
    if not _is_inside(_review_dir(), review_path):
        return jsonify({"ok": False,
                        "error": f"Refusing: held file is not inside the "
                                 f"Review folder: {review_path}"}), 400
    data = request.get_json(force=True, silent=True) or {}
    note = (data.get("note") or "").strip()
    report = health_mod.load_health_report(JOBS_DIR, job_id) or {}
    overridden = report.get("diagnoses") or (job.get("health") or {}).get("diagnoses") or []
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest):
            flog.log_warn(job_id, "health",
                          f"Approve overwrote an existing file in Plex: {dest}",
                          outcome="warning")
        build_mod.move_file(review_path, dest)
    except OSError as exc:
        flog.log_error(job_id, "health",
                       f"Approve FAILED moving {review_path} to {dest}: {exc}",
                       outcome="FAIL")
        return jsonify({"ok": False,
                        "error": f"Could not move the file into Plex: {exc}"}), 500
    review_cover = job.get("review_cover_path") or ""
    if review_cover and os.path.isfile(review_cover):
        try:
            shutil.copyfile(review_cover, plex_output.cover_path_for(dest))
        except OSError as exc:
            flog.log_warn(job_id, "health",
                          f"Approved, but cover.jpg could not be copied: {exc}",
                          outcome="warning")
        try:
            os.remove(review_cover)
        except OSError:
            pass
    job["status"] = "done"
    job["stage"] = "done"
    job["progress_pct"] = 100
    job["finished_at"] = datetime.now(timezone.utc).isoformat()
    job["approved_override"] = {
        "at": job["finished_at"],
        "verdict_overridden": report.get("verdict"),
        "diagnoses_overridden": overridden,
        "note": note,
    }
    job["review_path"] = ""
    # Success path (2): the held file is in Plex now — ONLY now do
    # the originals move to Processed. Until this moment they stayed
    # in the original source folder while the file sat in Review.
    _approve_log = lambda stage, level, msg, **kw: flog.log_event(
        job_id, stage, level, msg, **kw)
    move_warning, _moved, _failed = _move_originals_to_processed(
        job_id, job.get("files") or [], job.get("metadata") or {},
        job.get("folder", ""), _approve_log)
    job["originals_warning"] = move_warning or ""
    job["warning"] = move_warning or ""
    save_job(job)
    if move_warning:
        flog.log_warn(job_id, "health",
                      f"Job DONE with a warning: {move_warning}",
                      outcome="warning")
    flog.log_info(job_id, "health",
                  f"APPROVED by user despite health verdict "
                  f"{report.get('verdict', '?').upper()}: {review_path} -> "
                  f"{dest}. Overrode: {'; '.join(overridden) or '(no flags)'}"
                  + (f" Note: {note}" if note else ""),
                  outcome="success")
    return jsonify({"ok": True, "job": job})


@app.route("/api/jobs/<job_id>/reject", methods=["POST"])
def job_reject_api(job_id):
    """Reject: delete the held temp .m4b (confirmed in the UI
    first). The originals REMAIN in their original source location
    — nothing ever moved to Processed for a held book — so the book
    can be re-processed from the source folder. The job becomes
    Rejected — never Done, never silently gone."""
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    if job.get("status") != "needs_health_review":
        return jsonify({"ok": False,
                        "error": f"Job is {job.get('status')} — only a held "
                                 f"job can be rejected."}), 409
    review_path = job.get("review_path") or ""
    if not review_path or not _is_inside(_review_dir(), review_path):
        return jsonify({"ok": False,
                        "error": f"Refusing: held file is not inside the "
                                 f"Review folder: {review_path or '(no path recorded)'}"}), 400
    size = os.path.getsize(review_path) if os.path.isfile(review_path) else 0
    try:
        if os.path.isfile(review_path):
            os.remove(review_path)
    except OSError as exc:
        flog.log_error(job_id, "health",
                       f"Reject FAILED deleting {review_path}: {exc}",
                       outcome="FAIL")
        return jsonify({"ok": False,
                        "error": f"Could not delete the held file: {exc}"}), 500
    review_cover = job.get("review_cover_path") or ""
    if review_cover and os.path.isfile(review_cover):
        try:
            os.remove(review_cover)
        except OSError:
            pass
    # Remove the now-empty Review subfolders for this book.
    parent = os.path.dirname(review_path)
    for _ in range(3):
        try:
            if parent and os.path.isdir(parent) and not os.listdir(parent):
                os.rmdir(parent)
                parent = os.path.dirname(parent)
            else:
                break
        except OSError:
            break
    job["status"] = "rejected"
    job["stage"] = "rejected"
    job["progress_pct"] = 100
    job["finished_at"] = datetime.now(timezone.utc).isoformat()
    job["rejected_size"] = size
    job["review_path"] = ""
    save_job(job)
    flog.log_info(job_id, "health",
                  f"REJECTED by user: held file deleted: {review_path} "
                  f"({size / 1e6:.1f} MB freed). Originals remain in "
                  f"their original source location for a re-process.",
                  outcome="success")
    return jsonify({"ok": True, "job": job})


# ---------------------------------------------------------------------------
# Move timing — the rule (non-negotiable): NOTHING moves until
# a book has successfully processed and its finished .m4b is in
# Plex. A failed build, a cancelled job, a health-held file in
# Review, or a rejected file must leave the source files exactly
# where they were, in the original source location. Only the two
# success paths move originals to Processed: (1) health pass ->
# Plex -> move originals; (2) health hold -> Review -> approve ->
# Plex -> move originals as part of that same approve step.
# ---------------------------------------------------------------------------

def _move_originals_to_processed(job_id: str, files: list[dict],
                                 meta: dict, folder: str,
                                 log_fn) -> tuple[str | None, list[str], list[str]]:
    """Move source files to Processed/<Author>/<Book>/ — ONLY to be
    called after the finished .m4b is successfully in Plex.

    Moves files one by one, logging each, and never deletes a source
    file before its move is confirmed (shutil.move only removes the
    source once the copy is complete). If a move fails midway it
    does NOT raise: it logs the exact file, keeps going with the
    rest, and returns a warning — the Plex file is already placed,
    so the job is Done-with-warning, never Failed. The already-moved
    files are recorded on the file records (processed_path); the
    unmoved ones keep their original path and are named in the
    warning, so nothing is ever lost track of.

    Returns (warning_or_None, moved_names, failed_names). With
    keep_originals='keep' nothing moves and the warning is None.
    """
    behaviour = SETTINGS.get("keep_originals", "processed")
    if behaviour == "move_done":
        behaviour = "processed"
    if behaviour != "processed":
        for f in files:
            f["outcome"] = "original kept in place"
            log_fn("plex-output", "INFO",
                   f"Original kept in place: {f['path']}",
                   filename=f["name"], outcome="success")
        return None, [], []
    processed_base = _processed_dir()
    if not processed_base:
        warning = ("Processed folder is not configured — originals were "
                   "left in the source folder: "
                   f"{folder or '(unknown source folder)'}.")
        log_fn("plex-output", "WARN", warning, outcome="warning")
        return warning, [], [f.get("name", "?") for f in files]
    author = plex_output.sanitise(
        meta.get("author") or meta.get("authors") or "Unknown Author")
    book = plex_output.sanitise(
        meta.get("title") or
        os.path.basename((folder or "").rstrip("/")) or "Unknown Book")
    dest_dir = os.path.join(processed_base, author, book)
    moved: list[str] = []
    failed: list[str] = []
    for f in files:
        src = f.get("path") or ""
        if not src or not os.path.isfile(src):
            failed.append(f.get("name") or src or "?")
            f["outcome"] = (f"original NOT moved — source file missing: {src}")
            log_fn("plex-output", "ERROR",
                   f"Could not move original {f.get('name')}: source file "
                   f"missing: {src or '(no path recorded)'}",
                   filename=f.get("name"), outcome="FAIL")
            continue
        try:
            os.makedirs(dest_dir, exist_ok=True)
            dest_path = os.path.join(dest_dir, f["name"])
            if os.path.exists(dest_path):
                # Same filename already processed (e.g. a re-run):
                # keep both, don't overwrite.
                stem, ext = os.path.splitext(f["name"])
                n = 2
                while os.path.exists(
                        os.path.join(dest_dir, f"{stem} ({n}){ext}")):
                    n += 1
                dest_path = os.path.join(dest_dir, f"{stem} ({n}){ext}")
            shutil.move(src, dest_path)
            f["outcome"] = "original moved to Processed"
            f["processed_path"] = dest_path
            moved.append(f.get("name") or dest_path)
            log_fn("plex-output", "INFO",
                   f"Original moved to Processed: {src} -> {dest_path}",
                   filename=f.get("name"), outcome="success")
        except OSError as exc:
            failed.append(f.get("name") or src)
            f["outcome"] = f"original NOT moved — {exc}"
            log_fn("plex-output", "ERROR",
                   f"Could not move original {f.get('name')} to Processed: {exc}",
                   filename=f.get("name"), outcome="FAIL")
    if not failed:
        return None, moved, []
    warning = (
        f"Some originals could not be moved to Processed: "
        f"{', '.join(failed)}. The finished file IS in Plex. "
        f"Unmoved originals are still in the source folder: "
        f"{folder or '(unknown source folder)'}.")
    log_fn("plex-output", "WARN", warning, outcome="warning")
    return warning, moved, failed


# Build runner (called by the queue runner, one job at a time)
# ---------------------------------------------------------------------------

def _place_direct(job_id: str):
    """Place a validated single .m4b in Plex as-is — no ffmpeg
    encode. The file was already proven complete at intake (its own
    title + author + cover); here it is copied to a staging file,
    its chapters are checked and updated, it is probed and
    health-checked, and only then placed. A failing health check
    holds it in Review exactly like a failed build, and the
    original only moves to Processed once the placed file is
    verified in Plex.
    """
    job = load_job(job_id)
    if job is None:
        return
    s = SETTINGS
    meta = job.get("metadata") or {}
    files = job.get("files") or []

    def _log(stage, level, msg, **kw):
        return flog.log_event(job_id, stage, level, msg, **kw)

    def _cancelled() -> bool:
        return _is_cancel_requested(job_id)

    downloaded_cover_path = None
    try:
        if _cancelled():
            _mark_cancelled(job_id, "Cancel requested before placing started.")
            return
        if len(files) != 1:
            # Not the single file this path is for — build instead.
            _log("build", "WARN",
                 "Direct-place job has no single file — falling back "
                 "to a normal build.",
                 outcome="warning")
            _run_build(job_id)
            return
        src = files[0].get("path") or ""
        if not os.path.isfile(src):
            raise build_mod.BuildError(
                f"Source file missing at place time: {src}")
        duration = float(files[0].get("duration") or 0)
        if duration <= 0:
            duration = build_mod.probe(src)["duration"]
        dest = plex_output.plex_output_path(s["output_dir"], meta)
        job = _update_job(job_id, output_path=dest)
        _log("plex-output", "INFO", f"Destination (Plex structure): {dest}")

        # Chapters first: the file's own embedded chapters are
        # never replaced — the book's list is only used when the
        # file has none (see single_file.chapter_update).
        _set_progress(job_id, 90, "health")
        embedded = files[0].get("embedded_chapters")
        if embedded is None:
            embedded = build_mod.probe_chapters(src)
        update = single_mod.chapter_update(
            meta.get("chapters") or [], embedded, duration)
        stage_path = os.path.join(s["temp_dir"], f"{job_id}-place.m4b")
        os.makedirs(s["temp_dir"], exist_ok=True)
        if update:
            _log("build", "INFO",
                 f"Chapters need updating ({len(update)} chapter(s) from "
                 f"the book's chapter list) — rewriting them, audio untouched.",
                 outcome="success")
            result = build_mod.rewrite_chapters(
                src, update, stage_path, s["temp_dir"],
                log=lambda stage, level, msg, **kw: _log(stage, level, msg, **kw),
                # The rewrite already touches the tags, so a known
                # series position rides along as "[N] Title" and a
                # known series name + position rides along as
                # ALBUMSORT + companions. A file that needs no
                # rewrite is never opened just for the tags.
                series_position=meta.get("series_position"),
                series_name=meta.get("series"))
            placed_duration = result["duration"]
            placed_size = result["size"]
        else:
            _log("build", "INFO",
                 "Chapters already match the book's list — placing "
                 "the file untouched.",
                 outcome="success")
            shutil.copyfile(src, stage_path)
            info = build_mod.probe(stage_path)
            placed_duration = info["duration"]
            placed_size = info["size"]
        if _cancelled():
            try:
                os.remove(stage_path)
            except OSError:
                pass
            _mark_cancelled(job_id, "Cancelled during placing.")
            return

        # Cover: a sibling cover travels with the file; a lookup
        # cover is downloaded; an embedded cover stays in the file.
        cover_path = None
        sibling = single_mod.find_sibling_cover(src)
        if sibling:
            cover_path = sibling
        elif meta.get("cover_url"):
            try:
                resp = requests.get(meta["cover_url"], timeout=30)
                resp.raise_for_status()
                cover_path = os.path.join(s["temp_dir"], f"{job_id}-cover.jpg")
                downloaded_cover_path = cover_path
                with open(cover_path, "wb") as fh:
                    fh.write(resp.content)
                _log("build", "INFO",
                     f"Cover art downloaded ({len(resp.content)} bytes) from {meta['cover_url']}",
                     outcome="success")
            except Exception as exc:  # noqa: BLE001
                _log("build", "WARN",
                     f"Cover download failed ({meta['cover_url']}): {exc} — "
                     f"placing without a separate cover.jpg.",
                     outcome="warning")
                cover_path = None

        # HEALTH CHECK on the staged file — the same bar as a build.
        probed = [{**files[0], "duration": placed_duration}]
        report = health_mod.run_health_check(stage_path, probed, meta)
        report_path = health_mod.save_health_report(JOBS_DIR, job_id, report)
        _log("health",
             "INFO" if report["verdict"] in ("pass", "limited") else "WARN",
             f"Health check: {report['verdict'].upper()} — expected "
             f"{report['expected_total']}, got {report['actual_total']} "
             f"({len(report['chapters'])} chapter(s)). "
             + "; ".join(report["diagnoses"]),
             outcome="success" if report["verdict"] in ("pass", "limited")
             else "warning",
             extra={"verdict": report["verdict"], "report": report_path})
        job = _update_job(job_id, health={
            "verdict": report["verdict"], "limited": report["limited"],
            "expected_total": report["expected_total"],
            "actual_total": report["actual_total"],
            "missing": report["missing"],
            "diagnoses": report["diagnoses"]})
        if job is None:
            return

        held = report["verdict"] in ("warn", "fail")
        review_path = None
        review_cover = None
        if held:
            review_base = _review_dir()
            rel = os.path.relpath(dest, s["output_dir"])
            review_path = os.path.join(review_base, rel)
            os.makedirs(os.path.dirname(review_path), exist_ok=True)
            build_mod.move_file(stage_path, review_path)
            if cover_path and os.path.exists(cover_path):
                review_cover = os.path.join(
                    os.path.dirname(review_path), "cover.jpg")
                try:
                    shutil.copyfile(cover_path, review_cover)
                except OSError as exc:
                    _log("health", "WARN",
                         f"Could not copy cover art to the Review folder: {exc}",
                         outcome="warning")
                    review_cover = None
            _log("health", "WARN",
                 f"Health check {report['verdict'].upper()} — file HELD "
                 f"in Review, NOT placed in Plex: {review_path}. Open "
                 f"the Health check tab to approve it or reject it.",
                 outcome="warning")
        else:
            _set_progress(job_id, 95, "placing")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            build_mod.move_file(stage_path, dest)
            if cover_path and os.path.exists(cover_path):
                try:
                    shutil.copyfile(cover_path, plex_output.cover_path_for(dest))
                    _log("plex-output", "INFO",
                         f"Cover written to {plex_output.cover_path_for(dest)}",
                         outcome="success")
                except OSError as exc:
                    _log("plex-output", "WARN",
                         f"Could not write cover.jpg alongside output: {exc}",
                         outcome="warning")

        if held:
            for f in probed:
                f["outcome"] = "original kept in source — held in Review"
            _log("health", "INFO",
                 "Originals stay in the source folder while the file is "
                 f"held in Review: {job.get('folder', '')} — nothing "
                 f"moved to Processed.",
                 outcome="success")
            job = _update_job(job_id, files=probed,
                              status="needs_health_review",
                              stage="needs_health_review",
                              progress_pct=100,
                              review_path=review_path,
                              review_cover_path=review_cover,
                              held_at=datetime.now(timezone.utc).isoformat())
            _progress_cache.pop(job_id, None)
            _refresh_queue_positions()
            return
        move_warning, _moved, _failed = _move_originals_to_processed(
            job_id, probed, meta, job.get("folder", ""), _log)
        job = _update_job(job_id, files=probed, status="done", stage="done",
                          progress_pct=100,
                          output_duration=placed_duration,
                          output_size=placed_size,
                          originals_warning=move_warning or "",
                          warning=move_warning or "",
                          finished_at=datetime.now(timezone.utc).isoformat())
        _progress_cache.pop(job_id, None)
        if move_warning:
            _log("plex-output", "WARN",
                 f"Job DONE with a warning: {move_warning}",
                 outcome="warning")
        _log("plex-output", "INFO",
             f"Job DONE (placed as-is): {dest} ({placed_size / 1e6:.1f} MB, "
             f"{placed_duration:.1f}s). Health check "
             f"{report['verdict'].upper()}. Rescan the Plex audiobook "
             f"library to see it.",
             outcome="success")
        _refresh_queue_positions()
    except build_mod.CancelledBuild as exc:
        _mark_cancelled(job_id, str(exc) or "Cancelled by user.")
    except Exception as exc:  # noqa: BLE001 — every failure lands in the log + UI
        if _cancelled():
            stage_path = locals().get("stage_path")
            if stage_path:
                try:
                    if os.path.exists(stage_path):
                        os.remove(stage_path)
                except OSError:
                    pass
            _mark_cancelled(job_id, "Cancelled by user.")
            return
        reason = str(exc) or repr(exc)
        job = load_job(job_id) or job
        job["status"] = "failed"
        job["stage"] = "failed"
        job["error"] = reason
        job["failed_at"] = datetime.now(timezone.utc).isoformat()
        if "files" in locals():
            job["files"] = probed if "probed" in locals() else files
        save_job(job)
        _progress_cache.pop(job_id, None)
        _log("build", "ERROR", f"Job FAILED: {reason}", outcome="FAIL")
        _refresh_queue_positions()
    finally:
        _remove_downloaded_cover_temp(
            downloaded_cover_path, job_id, s["temp_dir"])


def _merge_build_time_lookup(meta: dict, result: dict) -> dict:
    """Merge a build-time ASIN record into job metadata safely.

    Invariant: an unchecked lookup record never overwrites the
    book's identity. Title, author, and series are never taken
    from it at build time — by then the fields are either the
    file's own tags, a confidence-checked lookup, or the user's
    manual edits, and all three outrank a fresh fetch. The
    record may only fill blanks among the remaining fields
    (narrator, cover, chapters, genre, year, description).
    """
    merged = dict(meta)
    # Author is identity, with one shaping rule: exactly one
    # name survives (Plex groups a multi-author string as its
    # own author). A blank author fills with the first returned;
    # a multi-author value collapses to the returned author that
    # matches it. A single existing author is never replaced,
    # and a non-matching record changes nothing.
    returned_authors = meta_mod.record_author_names(result or {})
    existing_author = (merged.get("author") or "").strip()
    if returned_authors and not existing_author:
        kept_author = meta_mod.choose_single_author(
            "", returned_authors)
        merged["author"] = kept_author
        merged["authors"] = kept_author
        merged["author_list"] = [kept_author]
    elif existing_author:
        matched = meta_mod.matching_author(existing_author,
                                           returned_authors)
        if matched:
            merged["author"] = matched
            merged["authors"] = matched
            merged["author_list"] = [matched]
        elif len(meta_mod.split_author_names(existing_author)) == 1:
            merged["authors"] = existing_author
            merged["author_list"] = [existing_author]
    identity = {"title", "author", "authors", "author_list",
                "series", "series_position", "asin", "source",
                "source_label", "lookup_status"}
    for key, value in (result or {}).items():
        if key in identity:
            continue
        if value not in ("", [], None) and not merged.get(key):
            merged[key] = value
    return merged


def _build_time_lookup_allowed(job: dict, meta: dict) -> bool:
    """May the build stage fetch the ASIN record to fill blanks?

    No when a lookup was already accepted (audnexus/Apple — the
    record is on the job), when validation rejected the record
    for disagreeing with the file, or when the user edited the
    fields by hand. Those states are authoritative; a fresh
    fetch must not clobber or resurrect anything.
    """
    return bool(meta.get("asin")) and \
        job.get("metadata_source") not in (
            "audnexus", "apple-books", "manual") and \
        meta.get("lookup_status") != "rejected"


def _run_build(job_id: str):
    job = load_job(job_id)
    if job is None:
        return
    s = SETTINGS
    meta = job.get("metadata") or {}
    files = job.get("files") or []

    def _log(stage, level, msg, **kw):
        return flog.log_event(job_id, stage, level, msg, **kw)

    def _cancelled() -> bool:
        return _is_cancel_requested(job_id)

    downloaded_cover_path = None
    try:
        if _cancelled():
            _mark_cancelled(job_id, "Cancel requested before the build started.")
            return
        # Scanning: re-probe every file right before building. A
        # corrupt/empty file found here fails the job with its exact
        # error — it is never silently dropped from the merge.
        _set_progress(job_id, 0, "scanning")
        probed = []
        for i, f in enumerate(files):
            if _cancelled():
                _mark_cancelled(job_id, "Cancelled during scanning.")
                return
            try:
                info = build_mod.probe(f["path"])
                probed.append({**f, "duration": info["duration"],
                               "codec": info["codec"],
                               "sample_rate": info["sample_rate"],
                               "chapter_title": f.get("chapter_title") or
                               os.path.splitext(f["name"])[0],
                               "outcome": "probed OK"})
                _log("build", "INFO",
                     f"Pre-build probe OK: {f['name']} ({info['duration']:.1f}s)",
                     filename=f["name"], outcome="success")
            except build_mod.BuildError as exc:
                _log("build", "ERROR",
                     f"Pre-build probe FAILED for {f['name']}: {exc}",
                     filename=f["name"], outcome="FAIL")
                raise
            _set_progress(job_id,
                          queue_mod.progress_for_stage("scanning", (i + 1) / max(1, len(files))),
                          "scanning")
        job = _update_job(job_id, files=probed)
        if job is None:
            return
        if _cancelled():
            _mark_cancelled(job_id, "Cancelled during scanning.")
            return

        # Metadata stage (10-20%): if an ASIN is known but no
        # checked lookup record is on the job, fetch it now to
        # fill blank fields. The invariant (see
        # _merge_build_time_lookup): this unchecked record never
        # overwrites title/author/series. It is skipped entirely
        # when a lookup was already accepted (audnexus/Apple —
        # the record is already on the job), when validation
        # rejected the record for disagreeing with the file, and
        # when the user edited the fields by hand — none of those
        # may be clobbered or resurrected at build time. A failed
        # lookup is a warning, never a blocker.
        _set_progress(job_id, 10, "metadata")
        meta = job.get("metadata") or {}
        if _build_time_lookup_allowed(job, meta):
            try:
                result = meta_mod.fetch_by_asin(
                    meta["asin"], s["audnexus_url"],
                    lambda level, msg: _log("metadata", level, msg))
                job = _update_job(
                    job_id,
                    metadata=_merge_build_time_lookup(meta, result))
                meta = job["metadata"] if job else meta
                _log("metadata", "INFO",
                     f"Metadata lookup OK: '{result.get('title')}' by "
                     f"{result.get('author')} (ASIN {result.get('asin')})"
                     f" — blank fields filled, title/author/series "
                     f"kept as they were.",
                     outcome="success")
            except Exception as exc:  # noqa: BLE001
                _log("metadata", "WARN",
                     f"Metadata lookup failed for ASIN {meta.get('asin')}: {exc} — "
                     f"continuing with the fields on the job; edit them "
                     f"from the queue row if the title is wrong.",
                     outcome="warning")
        _set_progress(job_id, 20, "sorting")
        _log("sorting", "INFO",
             f"Sorting: {len(probed)} file(s) in confirmed order "
             f"({'single file — nothing to sort' if len(probed) == 1 else 'order confirmed by user/auto-sort'}).",
             outcome="success")

        # Cover art (downloaded, logged; failure is a warning, not fatal).
        cover_path = None
        cover_url = meta.get("cover_url")
        if cover_url:
            try:
                resp = requests.get(cover_url, timeout=30)
                resp.raise_for_status()
                cover_path = os.path.join(s["temp_dir"], f"{job_id}-cover.jpg")
                downloaded_cover_path = cover_path
                os.makedirs(s["temp_dir"], exist_ok=True)
                with open(cover_path, "wb") as fh:
                    fh.write(resp.content)
                _log("build", "INFO",
                     f"Cover art downloaded ({len(resp.content)} bytes) from {cover_url}",
                     outcome="success")
            except Exception as exc:  # noqa: BLE001
                _log("build", "WARN",
                     f"Cover download failed ({cover_url}): {exc} — "
                     f"continuing without embedded cover.",
                     outcome="warning")
        _set_progress(job_id, 25, "metadata")

        dest = plex_output.plex_output_path(s["output_dir"], meta)
        job = _update_job(job_id, output_path=dest)
        _log("plex-output", "INFO", f"Destination (Plex structure): {dest}")
        meta_for_build = dict(meta, cover_path=cover_path)
        # Converting (30-90%): REAL ffmpeg progress — out_time_ms
        # vs total duration, parsed from the encode itself.
        _set_progress(job_id, 30, "converting")
        # The merge lands in a STAGING file first, NOT straight into
        # Plex: the health check runs on it, and only a passing file
        # is placed. A held file goes to Review instead.
        stage_path = os.path.join(s["temp_dir"], f"{job_id}-output.m4b")
        # Single file: the finished .m4b keeps the file's own
        # embedded chapters whenever it has any; only a file with
        # none gets the book's chapter list from metadata — not one
        # "Chapter 1" for the whole book.
        build_chapters = None
        if len(probed) == 1:
            embedded = probed[0].get("embedded_chapters")
            if embedded is None:
                embedded = build_mod.probe_chapters(probed[0]["path"])
            build_chapters = single_mod.choose_build_chapters(
                meta.get("chapters") or [], embedded,
                float(probed[0]["duration"]))
            if build_chapters:
                _log("build", "INFO",
                     f"Using {len(build_chapters)} real chapter(s) for the "
                     f"single-file build instead of one per file.",
                     outcome="success")
        result = build_mod.build_m4b(
            probed, meta_for_build, stage_path, s["temp_dir"],
            bitrate=s.get("bitrate", "96k"),
            log=lambda stage, level, msg, **kw: _log(stage, level, msg, **kw),
            progress_callback=lambda frac: _set_progress(
                job_id,
                queue_mod.progress_for_stage("converting", frac),
                "converting"),
            cancel_check=_cancelled,
            register_proc=lambda proc: _register_proc(job_id, proc),
            chapters=build_chapters)
        if _cancelled():
            # Cancel landed after the encode finished: the file is
            # complete, but the user said no — delete it, no output.
            try:
                if os.path.exists(stage_path):
                    os.remove(stage_path)
            except OSError:
                pass
            _mark_cancelled(job_id, "Cancelled after the encode finished — output deleted.")
            return
        job = _update_job(job_id, output_duration=result["duration"],
                          output_size=result["size"])

        # HEALTH CHECK (90-95%): finished file vs the metadata
        # runtime and chapter list. A warn/fail verdict NEVER goes
        # to Plex — it is quarantined in Review for a human.
        _set_progress(job_id, 90, "health")
        report = health_mod.run_health_check(stage_path, probed, meta)
        report_path = health_mod.save_health_report(JOBS_DIR, job_id, report)
        _log("health",
             "INFO" if report["verdict"] in ("pass", "limited") else "WARN",
             f"Health check: {report['verdict'].upper()} — expected "
             f"{report['expected_total']}, got {report['actual_total']} "
             f"({len(report['chapters'])} chapter(s)). "
             + "; ".join(report["diagnoses"]),
             outcome="success" if report["verdict"] in ("pass", "limited")
             else "warning",
             extra={"verdict": report["verdict"], "report": report_path})
        job = _update_job(job_id, health={
            "verdict": report["verdict"], "limited": report["limited"],
            "expected_total": report["expected_total"],
            "actual_total": report["actual_total"],
            "missing": report["missing"],
            "diagnoses": report["diagnoses"]})
        if job is None:
            return

        held = report["verdict"] in ("warn", "fail")
        review_path = None
        review_cover = None
        if held:
            # Quarantine: the finished file moves to the Review
            # folder, under the same relative path it would have
            # had in Plex — so Approve knows exactly where it goes.
            # Cover art travels with it.
            review_base = _review_dir()
            rel = os.path.relpath(dest, s["output_dir"])
            review_path = os.path.join(review_base, rel)
            os.makedirs(os.path.dirname(review_path), exist_ok=True)
            build_mod.move_file(stage_path, review_path)
            if cover_path and os.path.exists(cover_path):
                review_cover = os.path.join(
                    os.path.dirname(review_path), "cover.jpg")
                try:
                    shutil.copyfile(cover_path, review_cover)
                except OSError as exc:
                    _log("health", "WARN",
                         f"Could not copy cover art to the Review folder: {exc}",
                         outcome="warning")
                    review_cover = None
            _log("health", "WARN",
                 f"Health check {report['verdict'].upper()} — file HELD "
                 f"in Review, NOT placed in Plex: {review_path}. Open "
                 f"the Review tab to approve it or reject it.",
                 outcome="warning")
        else:
            # Passing (or limited — no metadata to compare against):
            # place in Plex (95-100%).
            _set_progress(job_id, 95, "placing")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            build_mod.move_file(stage_path, dest)
            if cover_path and os.path.exists(cover_path):
                try:
                    shutil.copyfile(cover_path, plex_output.cover_path_for(dest))
                    _log("plex-output", "INFO",
                         f"Cover written to {plex_output.cover_path_for(dest)}",
                         outcome="success")
                except OSError as exc:
                    _log("plex-output", "WARN",
                         f"Could not write cover.jpg alongside output: {exc}",
                         outcome="warning")

        if held:
            # Held for review: originals STAY in their original source
            # location — nothing moves to Processed until (and unless)
            # the held file is approved into Plex. A rejected book is
            # re-processed from the source folder, not from Processed.
            for f in probed:
                f["outcome"] = "original kept in source — held in Review"
            _log("health", "INFO",
                 "Originals stay in the source folder while the file is "
                 f"held in Review: {job.get('folder', '')} — nothing "
                 f"moved to Processed.",
                 outcome="success")
            job = _update_job(job_id, files=probed,
                              status="needs_health_review",
                              stage="needs_health_review",
                              progress_pct=100,
                              review_path=review_path,
                              review_cover_path=review_cover,
                              held_at=datetime.now(timezone.utc).isoformat())
            _progress_cache.pop(job_id, None)
            _refresh_queue_positions()
            return
        # Success path (1): health passed, file is in Plex — ONLY now
        # do the originals move to Processed.
        move_warning, _moved, _failed = _move_originals_to_processed(
            job_id, probed, meta, job.get("folder", ""), _log)
        job = _update_job(job_id, files=probed, status="done", stage="done",
                          progress_pct=100,
                          originals_warning=move_warning or "",
                          warning=move_warning or "",
                          finished_at=datetime.now(timezone.utc).isoformat())
        _progress_cache.pop(job_id, None)
        if move_warning:
            _log("plex-output", "WARN",
                 f"Job DONE with a warning: {move_warning}",
                 outcome="warning")
        _log("plex-output", "INFO",
             f"Job DONE: {dest} ({result['size'] / 1e6:.1f} MB, "
             f"{result['duration']:.1f}s). Health check "
             f"{report['verdict'].upper()}. Rescan the Plex audiobook "
             f"library to see it.",
             outcome="success")
        _refresh_queue_positions()
    except build_mod.CancelledBuild as exc:
        _mark_cancelled(job_id, str(exc) or "Cancelled by user.")
    except Exception as exc:  # noqa: BLE001 — every failure lands in the log + UI
        if _cancelled():
            # Cancel landed while ffmpeg was being stopped from
            # outside (e.g. a paused encode): no partial staging
            # file may be left behind for Plex to pick up.
            stage_path = locals().get("stage_path")
            if stage_path:
                try:
                    if os.path.exists(stage_path):
                        os.remove(stage_path)
                except OSError:
                    pass
            _mark_cancelled(job_id, "Cancelled by user.")
            return
        reason = str(exc) or repr(exc)
        job = load_job(job_id) or job
        job["status"] = "failed"
        job["stage"] = "failed"
        job["error"] = reason
        job["failed_at"] = datetime.now(timezone.utc).isoformat()
        if "files" in locals():
            job["files"] = probed if "probed" in locals() else files
        save_job(job)
        _progress_cache.pop(job_id, None)
        _log("build", "ERROR", f"Job FAILED: {reason}", outcome="FAIL")
        _refresh_queue_positions()
    finally:
        _remove_downloaded_cover_temp(
            downloaded_cover_path, job_id, s["temp_dir"])


# ---------------------------------------------------------------------------
# API — logs (view / copy / download / plain text)
# ---------------------------------------------------------------------------

@app.route("/api/jobs/<job_id>/log")
def job_log_api(job_id):
    job = load_job(job_id)
    if job is None:
        return jsonify({"ok": False, "error": f"Job {job_id} not found"}), 404
    fmt = request.args.get("format", "json")
    if fmt == "pasteable":
        return Response(flog.build_pasteable_log(DATA_DIR, job_id, job),
                        mimetype="text/plain")
    if fmt == "last-error":
        full = flog.get_job_text(DATA_DIR, job_id)
        return Response(flog.last_error_block(full), mimetype="text/plain")
    if fmt == "text":
        return Response(flog.get_job_text(DATA_DIR, job_id), mimetype="text/plain")
    if request.args.get("download") == "1":
        path = flog.job_log_paths(DATA_DIR, job_id)["text"]
        if os.path.exists(path):
            return send_file(path, as_attachment=True,
                             download_name=f"cadence-{job_id}.log")
        return jsonify({"ok": False, "error": "No log file yet for this job"}), 404
    events = flog.read_job_log(DATA_DIR, job_id, max_lines=1000)
    level = request.args.get("level")
    stage = request.args.get("stage")
    q = (request.args.get("q") or "").lower()
    if level:
        events = [e for e in events if e.get("level") == level.upper()]
    if stage:
        events = [e for e in events if e.get("stage") == stage]
    if q:
        events = [e for e in events if q in json.dumps(e, default=str).lower()]
    return jsonify({"ok": True, "job_id": job_id, "job": job, "events": events})


@app.route("/api/logs/app")
def global_log_api():
    fmt = request.args.get("format", "json")
    if fmt == "pasteable":
        return Response(flog.build_global_pasteable_log(DATA_DIR), mimetype="text/plain")
    if fmt == "last-error":
        return Response(flog.last_error_block(flog.get_global_text(DATA_DIR)),
                        mimetype="text/plain")
    if fmt == "text":
        return Response(flog.get_global_text(DATA_DIR), mimetype="text/plain")
    if request.args.get("download") == "1":
        path = os.path.join(flog.log_dir(DATA_DIR), flog.GLOBAL_LOG)
        if os.path.exists(path):
            return send_file(path, as_attachment=True, download_name="cadence-app.log")
        return jsonify({"ok": False, "error": "Global log is empty"}), 404
    return jsonify({"ok": True, "text": flog.get_global_text(DATA_DIR)[-50000:],
                    "last_errors": flog.last_errors(DATA_DIR, limit=10)})


@app.route("/api/logs/last-errors")
def last_errors_api():
    return jsonify({"ok": True, "errors": flog.last_errors(DATA_DIR, limit=10)})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8285"))
    _ensure_backoff()
    flog.log_info(None, "startup", f"Cadence starting on 0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port)
