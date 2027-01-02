"""
daily_workflow.py
=================
Orchestrates the daily video-generation pipeline:

  1. Reads tutorial_prompts.json and picks the next unprocessed prompt
     in DESCENDING order (highest "order" first).  Beginner projects are
     stored as consecutive parts, so they run on consecutive days and each
     part builds on the previous one.
  2. Builds the YouTube metadata for that prompt (search-style title,
     description, tags, hashtags, playlist) and updates captions.json so
     my_inspector_2.py reads a real caption instead of the raw prompt.
  3. Runs lastly_tutor_advanced.py with the topic, hook, closing
     challenge and (for project parts) the exact project code.
  4. (After the inspector) copies the carousel PDF and its caption to Yt_Outputs.
     Cuts a Short teaser from the rendered video (make_short_teaser.py).
     A teaser failure is logged but never stops the pipeline.
  5. Runs my_inspector_2.py to post-process the rendered video.
  6. Records the completed prompt in workflow_progress.json so it is
     never picked again.
  7. Runs backend/compress_local.py to compress and upload the finished
     media to Cloudinary.  When a new cycle starts it also asks compress_local.py
     to clear the old tutorial stream on Cloudinary and build a fresh zip. An upload failure is logged and returns a
     non-zero exit code, but does NOT un-mark the prompt (compress_local.py
     skips already-uploaded files and retries missing ones on the next run).

  8. Poetry (independent of everything above): runs poetry_love.py once a day to make the next
     poem video for the VerseCanvas channel and writes it, with its upload sidecars, to Yt_Outputs.
     poetry_love.py decides by itself that a long-form poem (over 3 minutes) is made at least once
     a week and that every other day is a Short. A tutorial failure never skips the poem and a poem
     failure never affects the tutorial. The poem is skipped when one was already made today or
     when POETRY_MAX_BACKLOG poems are already waiting in Yt_Outputs (the uploader publishes one
     poem per day). Poetry problems exit with code 4.
     python daily_workflow.py                 -> tutorial, then poem (what Task Scheduler runs)
     python daily_workflow.py --only poetry   -> just the poem
     python daily_workflow.py --only tutorial -> just the tutorial
     python daily_workflow.py --force-poetry  -> make a poem even if one was made today / backlog is full

Cycles
------
When every prompt has been used the workflow starts over from day 1 (cycle 2, 3, ...)
instead of stopping.  The new cycle's first run clears the Cloudinary tutorial stream
and the old playlist zip, so each cycle gets a fresh one.

Variety across cycles
---------------------
From cycle 2 each prompt gets a fresh title, hook and challenge (refresh_copy.py) and the
tutor script is told which example scenarios were used before (example_history.json), so a
repeated lesson looks and sounds different.  Project parts keep their fixed code and title.

Scheduled via Windows Task Scheduler to execute at midnight every day.
See setup_task.bat / remove_task.bat for installation instructions.

Progress-file migration
-----------------------
The prompt list was re-ordered and projects were inserted, so the old
"order" numbers no longer match.  Every entry keeps its old number in
"legacy_order".  The first run after switching to the new
tutorial_prompts.json converts workflow_progress.json automatically
(the old file is saved as workflow_progress.v1.backup.json).
"""

import argparse
import json
import logging
import shutil
import subprocess
import sys
import os
import time
from datetime import datetime, timezone
from pathlib import Path

# ── paths ──────────────────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent

# Source files (keep all scripts in the same folder)
PROMPTS_JSON    = SCRIPT_DIR / "tutorial_prompts.json"
CAPTIONS_JSON   = SCRIPT_DIR / "captions.json"         # consumed by my_inspector_2.py
TRACKING_FILE   = SCRIPT_DIR / "workflow_progress.json"
TRACKING_BACKUP = SCRIPT_DIR / "workflow_progress.v1.backup.json"
TUTOR_SCRIPT    = SCRIPT_DIR / "lastly_tutor_advanced.py"
INSPECTOR_SCRIPT= SCRIPT_DIR / "my_inspector_2.py"
TEASER_SCRIPT   = SCRIPT_DIR / "make_short_teaser.py"
REFRESH_SCRIPT  = SCRIPT_DIR / "refresh_copy.py"
COPY_REQUEST    = SCRIPT_DIR / "copy_request_current.json"
COPY_RESPONSE   = SCRIPT_DIR / "copy_response_current.json"
EXAMPLE_HISTORY = SCRIPT_DIR / "example_history.json"      # scenarios used per lesson and cycle
LOG_FILE        = SCRIPT_DIR / "workflow.log"
PDFS_DIR        = SCRIPT_DIR / "PDFS"                      # carousel PDFs written by tutorial_pdf.py
WEBSITE_URL     = "https://jeremy-dhy98.github.io/"

# Per-run files handed to the tutor script
CAPTION_FILE    = SCRIPT_DIR / "caption_current.txt"
META_FILE       = SCRIPT_DIR / "youtube_meta_current.json"

# Compress + Cloudinary upload step (runs after post-processing)
BACKEND_DIR     = SCRIPT_DIR / "backend"
COMPRESS_SCRIPT = BACKEND_DIR / "compress_local.py"

# Folder the uploader (verse_canvas_updated.py) watches.  Teasers are dropped here.
YT_OUTPUTS_DIR  = Path(os.environ.get("YT_OUTPUTS_DIR", r"C:\Users\Jeremy\Desktop\Yt_Outputs"))

# Output video name expected by my_inspector_2.py (must match vid_path in inspector)
OUTPUT_VIDEO    = "tiktok_tutorial.mp4"
TEMP_DIR        = "assets"

YT_COUNTER_FILE = YT_OUTPUTS_DIR / "yt_output_counter.txt"   # written by my_inspector_2.py

CHANNEL_NAME    = "CODINGFORFREEDOM"
SCHEMA_VERSION  = 3

# ── poetry run ──────────────────────────────────────────────────────────────
POETRY_SCRIPT       = SCRIPT_DIR / "poetry_love.py"
POETRY_MAX_BACKLOG  = int(os.environ.get("POETRY_MAX_BACKLOG", "4"))     # poems waiting in Yt_Outputs before we pause
POETRY_ATTEMPTS     = int(os.environ.get("POETRY_ATTEMPTS", "2"))        # one retry: Pixabay / Gemini / edge-tts can hiccup
POETRY_TIMEOUT      = int(os.environ.get("POETRY_TIMEOUT", "7200"))      # seconds per attempt (a long-form render is slow)
POETRY_RETRY_WAIT   = 60
POETRY_FAILED_EXIT  = 4


# ── logging ────────────────────────────────────────────────────────────────
def _setup_logging() -> logging.Logger:
    fmt = "%(asctime)s  [%(levelname)-8s]  %(message)s"
    handlers = [
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
    logging.basicConfig(level=logging.INFO, format=fmt, handlers=handlers)
    return logging.getLogger("daily_workflow")


# ── prompt management ───────────────────────────────────────────────────────
def load_prompts() -> list[dict]:
    """Return all prompts sorted highest-order first (day 1 -> last day)."""
    with PROMPTS_JSON.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError("tutorial_prompts.json must contain a JSON array.")
    return sorted(data, key=lambda x: int(x.get("order", 0)), reverse=True)


def load_tracking() -> dict:
    if TRACKING_FILE.exists():
        try:
            return json.loads(TRACKING_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"processed_uids": [], "runs": [], "schema_version": SCHEMA_VERSION}


def save_tracking(tracking: dict) -> None:
    tmp = TRACKING_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(tracking, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(TRACKING_FILE)


def migrate_tracking(log: logging.Logger, prompts: list[dict], tracking: dict) -> dict:
    """
    Progress is stored by each prompt's permanent "uid" (schema 3), so adding or reordering
    prompts can never change what counts as done.  Older progress files are converted once:
      schema 1  processed_orders hold the ORIGINAL numbers  -> matched through "legacy_order"
      schema 2  processed_orders hold the previous release  -> matched through "prev_order"
    The old file is saved as workflow_progress.v<old>.backup.json first.
    """
    if int(tracking.get("schema_version", 1)) >= SCHEMA_VERSION:
        tracking.setdefault("processed_uids", [])
        return tracking

    old_schema = int(tracking.get("schema_version", 1))
    key = "legacy_order" if old_schema < 2 else "prev_order"
    by_old = {int(p[key]): p["uid"] for p in prompts if p.get(key) is not None and p.get("uid")}
    if not by_old:
        return tracking                      # old-style prompt file still in use: leave progress untouched

    old_done = [int(o) for o in tracking.get("processed_orders", [])]
    backup = TRACKING_FILE.with_name(f"workflow_progress.v{old_schema}.backup.json")
    if not backup.exists():
        backup.write_text(json.dumps(tracking, indent=2, ensure_ascii=False), encoding="utf-8")

    done_uids = sorted({by_old[o] for o in old_done if o in by_old})
    lost = sorted(o for o in old_done if o not in by_old)

    tracking["processed_uids"] = done_uids
    tracking["previous_processed_orders"] = old_done
    tracking.pop("processed_orders", None)

    # copy_history was keyed by order number: re-key it by uid
    history = tracking.get("copy_history") or {}
    tracking["copy_history"] = {by_old[int(k)]: v for k, v in history.items() if str(k).isdigit() and int(k) in by_old}

    order_by_uid = {p["uid"]: int(p["order"]) for p in prompts}
    last = tracking.get("last_processed_order")
    if isinstance(last, int) and last in by_old:
        tracking["last_processed_order"] = order_by_uid[by_old[last]]
    tracking["schema_version"] = SCHEMA_VERSION
    save_tracking(tracking)

    log.info("Progress converted to permanent prompt IDs: %d finished prompt(s) carried over.", len(done_uids))
    if lost:
        log.info("Old numbers with no matching prompt (merged duplicates): %s", lost)
    return tracking


def next_prompt(prompts: list[dict], tracking: dict) -> dict | None:
    """Return the highest-order prompt whose uid has not been processed yet."""
    done = set(tracking.get("processed_uids", []))
    for entry in prompts:
        if entry.get("uid") not in done:
            return entry
    return None


# ── cycles ──────────────────────────────────────────────────────────────────
def read_output_counter() -> int:
    """Last batch number handed out by my_inspector_2.py (0 if none yet)."""
    try:
        return int(YT_COUNTER_FILE.read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def start_new_cycle(log: logging.Logger, tracking: dict, total: int) -> dict:
    """All prompts are done: archive the cycle and start again from day 1."""
    finished = int(tracking.get("cycle", 1))
    tracking.setdefault("cycle_history", []).append({
        "cycle": finished,
        "prompts": total,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    })
    new_cycle = finished + 1
    tracking["cycle"] = new_cycle
    tracking["processed_uids"] = []
    # Videos numbered above this belong to the new cycle; anything older still waiting
    # in Yt_Outputs is left out of the fresh Cloudinary stream.
    tracking["pending_stream_reset"] = {"cycle": new_cycle, "min_number": read_output_counter() + 1}
    save_tracking(tracking)
    log.info("=" * 60)
    log.info("All %d prompts are done - starting cycle %d from day 1.", total, new_cycle)
    log.info("The Cloudinary tutorial stream and the old zip will be cleared and rebuilt.")
    log.info("=" * 60)
    return tracking


def build_carousel_caption(entry: dict) -> str:
    """Caption to post together with the carousel PDF on LinkedIn / Instagram."""
    title = entry.get("title") or entry["prompt"]
    lines = [title, ""]
    hook = (entry.get("hook") or "").strip()
    if hook:
        lines += [hook, ""]
    series = entry.get("series")
    if series:
        lines += [f"{series['name']} - Part {series['part']} of {series['total']}. Swipe through every step and build it with me.", ""]
    else:
        lines += ["Swipe through the steps and try the code yourself.", ""]
    challenge = (entry.get("challenge") or "").strip()
    if challenge:
        lines += [f"{entry.get('ending_label') or 'Your turn'}: {challenge}", ""]
    tags = list(entry.get("hashtags") or ["#codingforfreedom", "#python"])
    for extra in ("#learntocode", "#programming"):
        if extra not in tags:
            tags.append(extra)
    lines += [f"More Python lessons and projects: {WEBSITE_URL}",
              f"Follow {CHANNEL_NAME} for a new Python lesson every day.", "", " ".join(tags)]
    return "\n".join(lines).strip() + "\n"


def export_carousel(log: logging.Logger, entry: dict, since_ts: float) -> None:
    """
    Copy today's carousel PDF into Yt_Outputs as <N>_pdf_ready_tutorial.pdf (same batch number as
    the day's videos) with <N>_pdf_ready_tutorial.txt holding the caption.  The uploader and
    compress_local.py only look at the tiktok/youtube mp4 names, so these two files stay put
    until you post them.
    """
    number = read_output_counter()
    if not number or not YT_OUTPUTS_DIR.exists():
        log.warning("Carousel export skipped: no batch number or no Yt_Outputs folder.")
        return
    fresh = [p for p in PDFS_DIR.glob("*.pdf") if p.stat().st_mtime >= since_ts - 5] if PDFS_DIR.exists() else []
    if not fresh:
        log.warning("Carousel export skipped: no new PDF was written in %s during this run.", PDFS_DIR)
        return
    pdf = max(fresh, key=lambda p: p.stat().st_mtime)
    dest = YT_OUTPUTS_DIR / f"{number}_pdf_ready_tutorial.pdf"
    shutil.copy2(pdf, dest)
    dest.with_suffix(".txt").write_text(build_carousel_caption(entry), encoding="utf-8")
    log.info("Carousel exported: %s (+ caption .txt)", dest.name)


def place_meta_sidecar(log: logging.Logger, meta: dict) -> None:
    """
    my_inspector_2.py exports only the .mp4 and .txt.  Put the YouTube metadata JSON
    next to the new youtube_ready video so the uploader gets the playlist, thumbnail text
    and challenge too.
    """
    number = read_output_counter()
    if not number or not YT_OUTPUTS_DIR.exists():
        return
    matches = sorted(YT_OUTPUTS_DIR.glob(f"{number}_youtube_ready_tutorial*.mp4"))
    if not matches:
        log.warning("Could not find the exported youtube_ready video #%d - metadata sidecar not written.", number)
        return
    sidecar = matches[0].with_suffix(".json")
    sidecar.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("Wrote YouTube metadata sidecar: %s", sidecar.name)


# ── fresh wording for repeat cycles ─────────────────────────────────────────
# The lesson's closing task rotates with the lesson number. Project parts keep their own wording.
ENDINGS = [("challenge", "Challenge"), ("guess", "Guess the output"),
           ("bug", "Spot the bug"), ("project", "Your project")]


def refresh_copy_for_cycle(log: logging.Logger, entry: dict, tracking: dict) -> dict:
    """
    From cycle 2 on, ask Gemini for a new title, hook and challenge (same lesson, different
    wording).  Project parts keep their title.  Any problem falls back to the original wording.
    """
    cycle = int(tracking.get("cycle", 1))
    style, label = ENDINGS[0]
    if not entry.get("series"):
        style, label = ENDINGS[int(entry.get("order", 0)) % len(ENDINGS)]
    if (cycle <= 1 and style == "challenge") or not REFRESH_SCRIPT.exists():
        return entry
    previous = (tracking.get("copy_history") or {}).get(entry["uid"], [])
    request = {
        "prompt": entry["prompt"],
        "title": entry.get("title"),
        "hook": entry.get("hook"),
        "challenge": entry.get("challenge"),
        "previous": previous,
        "keep_title": bool(entry.get("series")),
        "ending_style": style,
        "series": entry.get("series"),
    }
    try:
        COPY_REQUEST.write_text(json.dumps(request, indent=2, ensure_ascii=False), encoding="utf-8")
        COPY_RESPONSE.unlink(missing_ok=True)
        rc = run_script(log, REFRESH_SCRIPT, str(COPY_REQUEST), str(COPY_RESPONSE), timeout=300)
        if rc != 0 or not COPY_RESPONSE.exists():
            log.warning("Copy refresh failed (exit %s) - using the original wording.", rc)
            return entry
        result = json.loads(COPY_RESPONSE.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("Copy refresh failed: %s - using the original wording.", exc)
        return entry

    if not result.get("ok"):
        log.warning("Copy refresh skipped: %s", result.get("reason", "unknown reason"))
        return entry
    updated = dict(entry)
    changed = []
    # first time round only the ending changes; the title and hook stay as written
    for field in (("challenge",) if cycle <= 1 else ("title", "hook", "challenge")):
        if result.get(field):
            updated[field] = result[field]
            changed.append(field)
    if "challenge" in changed:
        updated["ending_label"] = label
    log.info("Cycle %d: refreshed %s.", cycle, ", ".join(changed) or "nothing (kept the original wording)")
    return updated


# ── YouTube metadata + caption ──────────────────────────────────────────────
def build_caption(entry: dict) -> str:
    """
    First line = YouTube title (verse_canvas_updated.py uses it when no title
    sidecar exists).  The rest is the description; hashtags go last so YouTube
    shows the first three above the title.
    """
    title = entry.get("title") or entry["prompt"]
    lines = [title, ""]

    hook = (entry.get("hook") or "").strip()
    if hook:
        lines += [hook, ""]

    series = entry.get("series")
    if series:
        line = f"Project series: {series['name']} - Part {series['part']} of {series['total']}."
        if series.get("next_title"):
            line += f" Next part: {series['next_title']}."
        else:
            line += " This is the final part - the project is complete!"
        lines += [line, "Watch the parts in order from the project playlist.", ""]

    challenge = (entry.get("challenge") or "").strip()
    if challenge:
        lines += [f"{entry.get('ending_label') or 'Challenge'}: {challenge}", ""]

    lines += [
        f"A new Python lesson every day on {CHANNEL_NAME}. Subscribe so you never miss the next one.",
        "",
        " ".join(entry.get("hashtags") or ["#codingforfreedom", "#python"]),
    ]
    return "\n".join(lines).strip() + "\n"


def thumbnail_text(entry: dict) -> str:
    """Short punchy text for the thumbnail: the part of the title before ':' (max 5 words)."""
    title = entry.get("title") or entry["prompt"]
    if entry.get("series"):
        s = entry["series"]
        return f"{s['name']} PART {s['part']}"
    head = title.split(":")[0].split(" - ")[0].strip()
    words = head.split()
    return " ".join(words[:5])


def build_meta(entry: dict, caption: str) -> dict:
    return {
        "channel": "python",
        "title": (entry.get("title") or entry["prompt"])[:100],
        "description": caption,
        "tags": entry.get("tags") or [],
        "playlist": entry.get("playlist"),
        "hook": entry.get("hook"),
        "challenge": entry.get("challenge"),
        "thumbnail_text": thumbnail_text(entry),
        "kind": "long",
        "series": entry.get("series"),
    }


def pdf_cover_fields(entry: dict) -> dict:
    """Text for the carousel PDF: kicker pill, big cover title, subtitle and the 'next' box."""
    series = entry.get("series")
    title = entry.get("title") or entry["prompt"]
    if series:
        part_title = title.split(" - ", 1)[1] if " - " in title else ""
        nxt = (f"NEXT: Part {series['part'] + 1} - {series['next_title']}" if series.get("next_title")
               else "PROJECT COMPLETE - a new lesson starts tomorrow")
        return {"kicker": f"Python project - Part {series['part']} of {series['total']}",
                "title": series["name"], "subtitle": part_title, "next": nxt}
    head = title.split(":", 1)[0].strip()
    return {"kicker": entry.get("playlist") or "Python tutorial",
            "title": head if len(head) >= 12 else title,
            "subtitle": entry.get("hook") or "", "next": ""}


def display_title_for(entry: dict) -> str | None:
    """On-video title override for project parts (lessons keep the Gemini-made title)."""
    s = entry.get("series")
    if not s:
        return None
    return f"{s['name']} PART {s['part']}".upper()


# ── captions.json update ────────────────────────────────────────────────────
def write_caption_entry(prompt_entry: dict, caption: str) -> None:
    """
    Append an entry to captions.json that my_inspector_2.py will consume.

    Expected schema (from my_inspector_2.py -> _load_latest_caption):
      [{ "topic": ..., "pdf_name": ..., "created_time": ...,
         "caption": ..., "model": ... }, ...]
    The last element is what the inspector reads.
    """
    if CAPTIONS_JSON.exists():
        try:
            existing = json.loads(CAPTIONS_JSON.read_text(encoding="utf-8"))
            if not isinstance(existing, list):
                existing = []
        except Exception:
            existing = []
    else:
        existing = []

    entry = {
        "topic":        prompt_entry["prompt"],
        "pdf_name":     prompt_entry.get("filename", ""),
        "created_time": datetime.now(timezone.utc).isoformat(),
        "caption":      caption,                  # title line + description + hashtags
        "model":        "automated",
        "order":        prompt_entry.get("order"),
    }
    existing.append(entry)

    tmp = CAPTIONS_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CAPTIONS_JSON)


# ── script runner ───────────────────────────────────────────────────────────
def run_script(log: logging.Logger, script: Path, *args: str,
               cwd: Path = SCRIPT_DIR, extra_env: dict | None = None,
               timeout: int | None = None) -> int:
    """Run a Python script in a subprocess and stream output live."""
    cmd = [sys.executable, str(script), *args]
    log.info("Running: %s", " ".join(f'"{a}"' if " " in a else a for a in cmd))

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"                 # titles / captions may contain non-cp1252 characters
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update({k: v for k, v in extra_env.items() if v is not None})

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),          # defaults to the project folder
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        log.warning("%s timed out after %s seconds.", script.name, timeout)
        return 124
    return proc.returncode


# ── main ────────────────────────────────────────────────────────────────────
def run_tutorial_pipeline() -> None:
    log = logging.getLogger("daily_workflow")      # logging is set up once in main()
    log.info("=" * 60)
    log.info("Daily workflow started  (%s)", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    log.info("=" * 60)

    # ── 1. Load prompts ──────────────────────────────────────────────────────
    try:
        prompts = load_prompts()
        log.info("Loaded %d prompts from %s", len(prompts), PROMPTS_JSON.name)
    except FileNotFoundError:
        log.error("tutorial_prompts.json not found at: %s", PROMPTS_JSON)
        sys.exit(1)
    except Exception as exc:
        log.error("Failed to load prompts: %s", exc)
        sys.exit(1)

    # ── 2. Find next unprocessed prompt ─────────────────────────────────────
    tracking = migrate_tracking(log, prompts, load_tracking())
    prompt_entry = next_prompt(prompts, tracking)

    if prompt_entry is None:
        tracking = start_new_cycle(log, tracking, len(prompts))
        prompt_entry = next_prompt(prompts, tracking)
        if prompt_entry is None:                       # empty prompt file
            log.error("No prompts available to start a new cycle.")
            sys.exit(1)

    prompt_entry = refresh_copy_for_cycle(log, prompt_entry, tracking)
    order   = prompt_entry["order"]
    topic   = prompt_entry["prompt"]
    series  = prompt_entry.get("series")
    log.info("Cycle %d", int(tracking.get("cycle", 1)))
    log.info("Picked prompt  order=%d  uid=%s  |  %.90s%s",
             order, prompt_entry["uid"], topic, "..." if len(topic) > 90 else "")
    log.info("YouTube title: %s", prompt_entry.get("title", "(none - using prompt)"))
    if series:
        log.info("Project: %s  part %d of %d", series["name"], series["part"], series["total"])

    # ── 3. Build caption / metadata and update captions.json ────────────────
    code_file = None
    if prompt_entry.get("code_file"):
        code_file = SCRIPT_DIR / prompt_entry["code_file"]
        if not code_file.exists():
            log.error("Project code file missing: %s", code_file)
            sys.exit(1)

    try:
        caption = build_caption(prompt_entry)
        meta = build_meta(prompt_entry, caption)
        CAPTION_FILE.write_text(caption, encoding="utf-8")
        META_FILE.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        write_caption_entry(prompt_entry, caption)
        log.info("Updated %s with caption for order %d", CAPTIONS_JSON.name, order)
    except Exception as exc:
        log.error("Failed to prepare caption/metadata: %s", exc)
        sys.exit(1)

    run_started_ts = time.time()
    run_record = {
        "order":      order,
        "uid":        prompt_entry["uid"],
        "title":      prompt_entry.get("title"),
        "topic":      topic,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "tutor_exit": None,
        "teaser_exit": None,
        "inspector_exit": None,
        "compress_exit": None,
        "status": "running",
    }

    # Settings the tutor script reads (hook, closing challenge, project code, ...)
    tutor_env = {
        "TUTORIAL_HOOK":          prompt_entry.get("hook") or "",
        "TUTORIAL_CHALLENGE":     prompt_entry.get("challenge") or "",
        "TUTORIAL_SERIES":        (f"{series['name']}|{series['part']}|{series['total']}" if series else ""),
        "TUTORIAL_FIXED_CODE_FILE": str(code_file) if code_file else "",
        "TUTORIAL_DISPLAY_TITLE": display_title_for(prompt_entry) or "",
        "TUTORIAL_PDF_TITLE":     pdf_cover_fields(prompt_entry)["title"],
        "TUTORIAL_PDF_KICKER":    pdf_cover_fields(prompt_entry)["kicker"],
        "TUTORIAL_PDF_SUBTITLE":  pdf_cover_fields(prompt_entry)["subtitle"],
        "TUTORIAL_NEXT":          pdf_cover_fields(prompt_entry)["next"],
        "TUTORIAL_PREPARED_CAPTION": "1",       # the PDF step must not write its own Gemini caption
        "TUTORIAL_ORDER":         prompt_entry["uid"],      # permanent id: key for example_history.json
        "TUTORIAL_CYCLE":         str(int(tracking.get("cycle", 1))),
        "TUTORIAL_EXAMPLE_HISTORY_FILE": str(EXAMPLE_HISTORY),
    }

    # ── 4. Run lastly_tutor_advanced.py ─────────────────────────────────────
    log.info("─" * 50)
    log.info("Step 1/4 → lastly_tutor_advanced.py")
    tutor_rc = run_script(
        log,
        TUTOR_SCRIPT,
        topic,                   # positional: tutorial topic
        "--output", OUTPUT_VIDEO,
        "--temp-dir", TEMP_DIR,
        "--caption-file", str(CAPTION_FILE),
        "--meta-file", str(META_FILE),
        extra_env=tutor_env,
    )
    run_record["tutor_exit"] = tutor_rc

    if tutor_rc != 0:
        log.error("lastly_tutor_advanced.py exited with code %d — aborting.", tutor_rc)
        run_record["status"] = "tutor_failed"
        tracking.setdefault("runs", []).append(run_record)
        save_tracking(tracking)
        sys.exit(tutor_rc)

    log.info("lastly_tutor_advanced.py finished  (exit 0)")

    # ── 4b. Short teaser (optional - never blocks the pipeline) ─────────────
    log.info("─" * 50)
    log.info("Step 2/4 → make_short_teaser.py (optional)")
    teaser_rc = None
    if not TEASER_SCRIPT.exists():
        log.warning("make_short_teaser.py not found - skipping the teaser.")
    elif not YT_OUTPUTS_DIR.exists():
        log.warning("Yt_Outputs folder not found (%s) - skipping the teaser. "
                    "Set YT_OUTPUTS_DIR to change it.", YT_OUTPUTS_DIR)
    else:
        number = int(tracking.get("next_teaser_number", 1))
        try:
            teaser_rc = run_script(
                log, TEASER_SCRIPT,
                str(SCRIPT_DIR / OUTPUT_VIDEO),
                "--out-dir", str(YT_OUTPUTS_DIR),
                "--number", str(number),
                "--meta-file", str(META_FILE),
            )
        except Exception as exc:                     # a teaser problem must never stop the day's video
            log.warning("Teaser step crashed: %s", exc)
            teaser_rc = 99
        if teaser_rc == 0:
            tracking["next_teaser_number"] = number + 1
            log.info("Teaser #%d created.", number)
        elif teaser_rc == 3:
            log.info("Video is too short for a teaser - skipped.")
        else:
            log.warning("Teaser step exited with code %s - continuing without it.", teaser_rc)
    run_record["teaser_exit"] = teaser_rc

    # ── 5. Run my_inspector_2.py ─────────────────────────────────────────────
    log.info("─" * 50)
    log.info("Step 3/4 → my_inspector_2.py")
    inspector_rc = run_script(log, INSPECTOR_SCRIPT)
    run_record["inspector_exit"] = inspector_rc

    if inspector_rc != 0:
        log.error("my_inspector_2.py exited with code %d.", inspector_rc)
        run_record["status"] = "inspector_failed"
        tracking.setdefault("runs", []).append(run_record)
        save_tracking(tracking)
        sys.exit(inspector_rc)

    log.info("my_inspector_2.py finished  (exit 0)")
    try:
        place_meta_sidecar(log, meta)
    except Exception as exc:
        log.warning("Could not write the metadata sidecar: %s", exc)
    try:
        export_carousel(log, prompt_entry, run_started_ts)
    except Exception as exc:
        log.warning("Could not export the carousel PDF: %s", exc)

    # ── 6. Mark prompt as done ───────────────────────────────────────────────
    # Generation and post-processing succeeded, so the prompt counts as done now.
    # An upload failure must not cause tomorrow's run to regenerate the same
    # tutorial; compress_local.py retries any missing upload on its next run.
    tracking.setdefault("processed_uids", []).append(prompt_entry["uid"])
    tracking["last_processed_order"] = order
    history = tracking.setdefault("copy_history", {}).setdefault(prompt_entry["uid"], [])
    history.append({"cycle": int(tracking.get("cycle", 1)), "title": prompt_entry.get("title"),
                    "hook": prompt_entry.get("hook"), "challenge": prompt_entry.get("challenge")})
    del history[:-6]                                   # remember the last 6 cycles
    tracking["schema_version"] = SCHEMA_VERSION
    save_tracking(tracking)

    # ── 7. Run backend/compress_local.py (compress + Cloudinary upload) ──────
    log.info("─" * 50)
    log.info("Step 4/4 → backend/compress_local.py")
    if not COMPRESS_SCRIPT.exists():
        log.error("compress_local.py not found at: %s", COMPRESS_SCRIPT)
        compress_rc = 1
    else:
        compress_args = []
        reset = tracking.get("pending_stream_reset")
        if reset:
            compress_args = ["--reset-stream", "--cycle", str(reset["cycle"]),
                             "--min-number", str(reset["min_number"])]
            log.info("New cycle: compress_local.py will clear the old Cloudinary stream first.")
        compress_rc = run_script(log, COMPRESS_SCRIPT, *compress_args, cwd=BACKEND_DIR)
    run_record["compress_exit"] = compress_rc
    run_record["finished_at"] = datetime.now(timezone.utc).isoformat()
    run_record["status"] = "success" if compress_rc == 0 else "upload_failed"
    tracking.setdefault("runs", []).append(run_record)
    if compress_rc == 0:
        tracking["last_successful_run"] = run_record["finished_at"]
        tracking.pop("pending_stream_reset", None)     # reset done (compress_local.py also guards against repeats)
    save_tracking(tracking)

    remaining = len(prompts) - len(tracking["processed_uids"])
    log.info("=" * 60)
    if compress_rc != 0:
        log.error("compress_local.py exited with code %d. The video was generated "
                  "but not uploaded; the next run will retry the upload.", compress_rc)
        log.info("Processed order %d.  %d prompt(s) remaining.", order, remaining)
        log.info("=" * 60)
        sys.exit(compress_rc)

    log.info("Workflow completed successfully.")
    log.info("Processed order %d.  %d prompt(s) remaining.", order, remaining)
    log.info("=" * 60)


# ── poetry ──────────────────────────────────────────────────────────────────
def pending_poems() -> int:
    """Poems generated but not yet picked up by the YouTube uploader."""
    if not YT_OUTPUTS_DIR.exists():
        return 0
    return sum(1 for _ in YT_OUTPUTS_DIR.glob("poem_tiktok_vertical_*.mp4"))


def run_poetry_step(log: logging.Logger, force: bool = False) -> int:
    """Make today's poem video (poetry_love.py). Returns 0 when done or deliberately skipped."""
    log.info("=" * 60)
    log.info("Poetry run")
    log.info("=" * 60)

    if not POETRY_SCRIPT.exists():
        log.error("poetry_love.py not found at: %s", POETRY_SCRIPT)
        return POETRY_FAILED_EXIT

    today = datetime.now().strftime("%Y-%m-%d")
    tracking = load_tracking()
    if not force and tracking.get("last_poetry_success_date") == today:
        log.info("A poem was already made today - skipping (use --force-poetry to make another).")
        return 0
    waiting = pending_poems()
    if not force and waiting >= POETRY_MAX_BACKLOG:
        log.info("%d poem(s) are already waiting in Yt_Outputs (limit %d) - skipping today; "
                 "the uploader publishes one per day.", waiting, POETRY_MAX_BACKLOG)
        return 0

    started = datetime.now(timezone.utc).isoformat()
    rc = 1
    attempts_used = 0
    for attempt in range(1, POETRY_ATTEMPTS + 1):
        attempts_used = attempt
        log.info("Poetry attempt %d/%d -> poetry_love.py", attempt, POETRY_ATTEMPTS)
        try:
            rc = run_script(log, POETRY_SCRIPT,
                            extra_env={"POEM_OUTPUT_DIR": str(YT_OUTPUTS_DIR)},   # same folder the uploader watches
                            timeout=POETRY_TIMEOUT)
        except Exception as exc:                       # never let a poem problem escape
            log.error("Poetry step crashed: %s", exc)
            rc = 99
        if rc == 0:
            break
        log.warning("poetry_love.py exited with code %s.", rc)
        if attempt < POETRY_ATTEMPTS:
            log.info("Retrying in %d seconds with a fresh poem...", POETRY_RETRY_WAIT)
            time.sleep(POETRY_RETRY_WAIT)

    tracking = load_tracking()                         # reload: the tutorial pipeline may have saved meanwhile
    runs = tracking.setdefault("poetry_runs", [])
    runs.append({"date": today, "started_at": started, "finished_at": datetime.now(timezone.utc).isoformat(),
                 "exit": rc, "attempts": attempts_used, "waiting_before": waiting})
    del runs[:-30]
    if rc == 0:
        tracking["last_poetry_success_date"] = today
    save_tracking(tracking)

    if rc == 0:
        log.info("Poem ready in %s (%d now waiting).", YT_OUTPUTS_DIR, pending_poems())
        return 0
    log.error("No poem was made today (exit %s after %d attempt(s)). See the poetry_love.py output above.",
              rc, attempts_used)
    return POETRY_FAILED_EXIT


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily tutorial + poetry workflow.")
    parser.add_argument("--only", choices=["tutorial", "poetry"], help="run just one part")
    parser.add_argument("--force-poetry", action="store_true",
                        help="make a poem even if one was already made today or the backlog is full")
    args = parser.parse_args()

    log = _setup_logging()

    # Each part runs on its own: a tutorial failure (which calls sys.exit) must not skip the poem.
    tutorial_rc = 0
    if args.only != "poetry":
        try:
            run_tutorial_pipeline()
        except SystemExit as exc:
            code = exc.code
            tutorial_rc = code if isinstance(code, int) else (0 if code is None else 1)
        except Exception:
            log.exception("The tutorial pipeline crashed.")
            tutorial_rc = 1

    poetry_rc = 0
    if args.only != "tutorial":
        poetry_rc = run_poetry_step(log, force=args.force_poetry)

    if tutorial_rc or poetry_rc:
        log.error("Finished with problems: tutorial exit %s, poetry exit %s.", tutorial_rc, poetry_rc)
    sys.exit(tutorial_rc or poetry_rc)


if __name__ == "__main__":
    main()
