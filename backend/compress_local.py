import os
import re
import time
import socket
import random
import glob
import subprocess
import shutil
import json
import zipfile
import argparse
import sys
import cloudinary
import cloudinary.uploader
import cloudinary.api
from dotenv import load_dotenv

# ==========================================
# ENV / CONFIG
# ==========================================
def env_value(name: str, default: str = "") -> str:
    value = os.getenv(name, default)
    return value.strip() if isinstance(value, str) else default

script_dir = os.path.dirname(os.path.abspath(__file__))
env_path = os.path.join(script_dir, "dispatcher.env")
load_dotenv(env_path)

CLOUD_NAME = env_value("CLOUDINARY_CLOUD_NAME")
API_KEY = env_value("CLOUDINARY_API_KEY")
API_SECRET = env_value("CLOUDINARY_API_SECRET")

if not all([CLOUD_NAME, API_KEY, API_SECRET]) or API_KEY == "your_api_key":
    print(f"❌ CRITICAL ERROR: Cloudinary credentials missing or set to placeholder in {env_path}!")

cloudinary.config(
    cloud_name=CLOUD_NAME,
    api_key=API_KEY,
    api_secret=API_SECRET,
    secure=True
)

# Source directories
SOURCE_DIR = r"C:\Users\Jeremy\Desktop\Yt_Outputs"
STELLAR_VIEWS_DIR = r"C:\Users\Jeremy\Desktop\StellarViewsDaily"
QUOTE_DIR = r"C:\Users\Jeremy\Desktop\manim\Output\videos\spectacular_pro\1080p60"
NASA_APOD_PARENT_DIR = r"C:\Users\Jeremy\Desktop\PROJECTS\TUTOR_001\TUTORIALS_MOTIVATION\apod_media\archive"

DEST_DIR = os.path.join(script_dir, "raw_media_ready")
TRACKER_FILE = os.path.join(DEST_DIR, "upload_tracker.json")

# 18 hours threshold in seconds (18 * 60 * 60 = 64,800 seconds)
EXPIRATION_SECONDS = 18 * 3600

# ==========================================
# CANONICAL KEY NAMES
# ==========================================
CARD_KEY_EDUCATIONAL = "educational_motivation"
CARD_KEY_TIKTOK      = "tiktok_automation"
CARD_KEY_APOD        = "apod_feature"
CARD_KEY_CURATED     = "curated_pipeline"
CARD_KEY_YOUTUBE     = "youtube_pipeline_drop"   # tutorial pipeline — separate from hub cards

# Cloudinary subfolder that holds ONLY tutorial videos.
# Non-tutorial media (apod, educational, curated) stays at coding_for_freedom/<key>
# so the Daily Hub cards are unaffected.  The Live Class Stream fallback player
# fetches exclusively from this prefix — that's what prevents ambient media from
# appearing in the tutorial stream.
TUTORIALS_CLOUD_FOLDER = "tutorials"

CATEGORY_KEY_MAP = {
    "tiktok_ready_tutorial":   CARD_KEY_TIKTOK,
    "youtube_ready_tutorial":  CARD_KEY_YOUTUBE,
}
CATEGORIES = list(CATEGORY_KEY_MAP.keys())

# TUTORIAL_ASSET_KEYS is no longer used as an upload routing filter — routing
# is now handled explicitly inside process_pipeline_drops() by category.
# Kept here for documentation: only youtube_ready_tutorial files reach the
# tutorials/ folder; tiktok files go to root for the hub card only.
TUTORIAL_ASSET_KEYS = [
    CARD_KEY_YOUTUBE,   # youtube_tutorial_NNN keys inside tutorials/ folder
]

# Bump this to a new string any time the Cloudinary folder structure changes,
# to force clear_tutorial_cloudinary_assets() to run again on the next execution.
TUTORIAL_MIGRATION_FLAG = "_tutorial_path_v3"

STATIC_ASSETS = {
    "logo": "logo.jpg",
    "bg1": "bg1.png",
    "bg2": "bg2.png",
    "bg3": "bg3.png",
}

uploaded_media_urls = {}
# Keeps track of upload order and local paths for zip packaging
stream_playlist_registry = []

# ==========================================
# STATE / TRACKER MANAGEMENT
# ==========================================
def load_tracker() -> dict:
    """Loads processing history and metadata from disk."""
    if os.path.exists(TRACKER_FILE):
        try:
            with open(TRACKER_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"⚠️ Failed to read tracker file ({e}). Starting fresh.")
    return {}

def save_tracker(tracker: dict):
    """Saves updated processing history and metadata to disk."""
    try:
        with open(TRACKER_FILE, "w", encoding="utf-8") as f:
            json.dump(tracker, f, indent=4)
    except Exception as e:
        print(f"⚠️ Failed to save tracker file: {e}")

# 18-hour expiry for DAILY-rotating assets (APOD, educational quote, curated).
# These change every day so we want to re-upload the latest version each run.
EXPIRATION_SECONDS = 18 * 3600

def is_asset_fresh(key: str, source_path: str, tracker: dict,
                   permanent: bool = False) -> tuple[bool, str]:
    """
    Checks if an asset has already been successfully uploaded and the source
    file on disk has not changed (compared by mtime and size).

    permanent=True  — used for tutorials and static assets.
                      Once uploaded, these never need re-uploading unless the
                      SOURCE FILE itself changes on disk (new render, new edit).
                      The 18-hour clock is ignored entirely so runs that happen
                      hours or days later still skip already-uploaded files.

    permanent=False — used for daily-rotating media (APOD, educational quote,
                      curated pipeline).  These are refreshed every day so the
                      18-hour expiry forces a fresh upload each daily cycle even
                      when the source file has the same mtime as yesterday.
    """
    if key not in tracker:
        return False, None
    if not os.path.exists(source_path):
        return False, None

    record       = tracker[key]
    cached_url   = record.get("url")
    cached_mtime = record.get("mtime")
    cached_size  = record.get("size")
    cached_src   = record.get("source_path")

    if not cached_url:
        return False, None

    # If the source path changed (different file selected this run), re-upload.
    if cached_src and cached_src != source_path:
        return False, None

    # If the file on disk has been modified since last upload, re-upload.
    current_mtime = os.path.getmtime(source_path)
    current_size  = os.path.getsize(source_path)
    if cached_mtime != current_mtime or cached_size != current_size:
        return False, None

    # File is unchanged.  For permanent assets this is sufficient — skip.
    if permanent:
        return True, cached_url

    # For daily assets, also enforce the 18-hour freshness window.
    elapsed = time.time() - record.get("timestamp", 0)
    if elapsed < EXPIRATION_SECONDS:
        return True, cached_url

    return False, None

# ==========================================
# CLEANUP
# ==========================================
def clear_tutorial_cloudinary_assets(tracker: dict):
    """
    One-time migration (v3): clears ALL tutorial-related Cloudinary assets and
    tracker entries so the next run can re-upload everything into the correct
    paths under the new architecture:

      TikTok  → coding_for_freedom/tiktok_automation               (hub card, root)
      YouTube → coding_for_freedom/tutorials/youtube_tutorial_NNN  (stream)

    Retired paths cleaned up:
      coding_for_freedom/tiktok_automation       (re-uploaded to root by next run)
      coding_for_freedom/youtube_pipeline_drop   (fully retired — no longer used)
      coding_for_freedom/tutorials/*             (re-uploaded as youtube_tutorial_NNN)

    Non-tutorial media is never touched:
      coding_for_freedom/apod_feature
      coding_for_freedom/educational_motivation
      coding_for_freedom/curated_pipeline
      coding_for_freedom/static/

    TRACKER-LOSS SAFE
    ─────────────────
    The guard is verified directly against Cloudinary, not just from the local
    tracker flag.  If the tracker is deleted/lost and tutorials already exist in
    the correct naming convention (youtube_tutorial_NNN), the wipe is skipped and
    the tracker flag is silently restored.  This means losing the tracker never
    accidentally deletes correctly-placed Cloudinary assets.

    Only falls through to the destructive wipe when:
      • Cloudinary tutorials/ folder is empty, OR
      • Folder contains wrongly-named assets (old migration format), AND
      • tracker flag is also absent.
    """
    # ── Primary guard: verify directly on Cloudinary ─────────────────────────
    # This is tracker-loss safe — the local flag is only a fast-path cache.
    already_migrated = False
    try:
        result = cloudinary.api.resources(
            type="upload", resource_type="video",
            prefix="coding_for_freedom/tutorials/", max_results=10,
        )
        resources = result.get("resources", [])
        if resources:
            # If ANY asset in tutorials/ is already correctly named
            # (youtube_tutorial_NNN), migration has already run — skip the wipe.
            correctly_named = [
                r for r in resources
                if r["public_id"].split("/")[-1].startswith("youtube_tutorial_")
            ]
            if correctly_named:
                already_migrated = True
                print(f"ℹ️  Tutorial paths already at v3 "
                      f"({len(correctly_named)} youtube_tutorial_* asset(s) found on Cloudinary)"
                      f" — skipping cleanup.")
    except Exception as exc:
        print(f"  ⚠️  Could not verify Cloudinary state: {exc}. Falling back to tracker flag.")

    # ── Secondary guard: local tracker flag (fast path when Cloudinary is up) ─
    if not already_migrated and tracker.get(TUTORIAL_MIGRATION_FLAG):
        already_migrated = True
        print("ℹ️  Tutorial paths already at v3 (tracker flag) — skipping Cloudinary cleanup.")

    if already_migrated:
        # Silently restore the tracker flag in case it was lost, so subsequent
        # runs skip the Cloudinary API call entirely.
        tracker[TUTORIAL_MIGRATION_FLAG] = True
        return

    print("\n🧹 Migration v3: resetting tutorial Cloudinary assets...")

    stale_root_ids = [
        f"coding_for_freedom/{CARD_KEY_TIKTOK}",   # will be re-uploaded to root by next run
        f"coding_for_freedom/{CARD_KEY_YOUTUBE}",  # retired — youtube_pipeline_drop no longer used
    ]

    deleted, skipped, failed = [], [], []

    # ── 1. Delete everything in coding_for_freedom/tutorials/ ────────────────
    try:
        result = cloudinary.api.resources(
            type="upload", resource_type="video",
            prefix="coding_for_freedom/tutorials/", max_results=500,
        )
        for r in result.get("resources", []):
            pid = r["public_id"]
            try:
                cloudinary.uploader.destroy(pid, resource_type="video", invalidate=True)
                print(f"  ✅ Deleted tutorials/ : {pid}")
                deleted.append(pid)
            except Exception as exc:
                print(f"  ⚠️  Could not delete {pid}: {exc}")
                failed.append(pid)
    except Exception as exc:
        print(f"  ⚠️  Failed to list tutorials/ folder: {exc}")

    # ── 2. Delete stale / retired root-level assets ───────────────────────────
    for pid in stale_root_ids:
        try:
            res = cloudinary.uploader.destroy(pid, resource_type="video", invalidate=True)
            if res.get("result") == "ok":
                print(f"  ✅ Deleted root asset  : {pid}")
                deleted.append(pid)
            else:
                skipped.append(pid)
        except Exception as exc:
            if "not found" not in str(exc).lower():
                print(f"  ⚠️  Could not delete {pid}: {exc}")
                failed.append(pid)
            else:
                skipped.append(pid)

    # ── 3. Clear all tutorial-related tracker entries ─────────────────────────
    cleared_keys = []
    stale_tracker_keys = [
        CARD_KEY_TIKTOK,    # re-uploaded fresh to root
        CARD_KEY_YOUTUBE,   # retired
        TUTORIAL_MIGRATION_FLAG.replace("_v3", "_v2"),  # clear old migration flag too
    ] + [k for k in list(tracker.keys()) if k.startswith("youtube_tutorial_")]

    for key in stale_tracker_keys:
        if key in tracker:
            del tracker[key]
            cleared_keys.append(key)

    # ── 4. Mark migration done ────────────────────────────────────────────────
    tracker[TUTORIAL_MIGRATION_FLAG] = True

    print(f"\n  Deleted        : {len(deleted)} Cloudinary asset(s)")
    print(f"  Already absent : {len(skipped)}")
    if cleared_keys:
        print(f"  Tracker cleared: {cleared_keys}")
    if failed:
        print(f"  ⚠️  Manual cleanup needed: {failed}")
        print("      → Delete via Cloudinary dashboard › Media Library")

def _stream_min_number(tracker: dict) -> int:
    """Lowest Yt_Outputs batch number that belongs to the current cycle (0 = no limit)."""
    try:
        return int((tracker.get("_stream_cycle") or {}).get("min_number", 0))
    except (TypeError, ValueError):
        return 0


def reset_tutorial_stream(tracker: dict, cycle: int, min_number: int) -> bool:
    """
    Start a fresh tutorial stream for a new prompt cycle (called when daily_workflow.py
    has used every prompt and starts over).

      1. Deletes every video under coding_for_freedom/tutorials/ on Cloudinary
         (the playlist the live stream plays).
      2. Forgets the youtube_tutorial_NNN entries in the tracker.
      3. Deletes the old live_stream_playlist_*.zip files; create_streaming_zip_package()
         then builds a fresh one from the new cycle's videos only.
      4. Remembers `min_number` so older, not-yet-posted videos still waiting in
         Yt_Outputs are not uploaded into the fresh stream.

    Idempotent: it runs once per cycle id, so a retry after a failure never deletes
    videos that were uploaded for the new cycle.  Returns True when the stream is clean.
    Non-tutorial media (apod, educational, curated, static) is never touched.
    """
    state = tracker.get("_stream_cycle") or {}
    if int(state.get("id", 0)) >= int(cycle):
        print(f"ℹ️  Stream already reset for cycle {cycle} — nothing to do.")
        return True

    print(f"\n🔄 New cycle {cycle}: clearing the old tutorial stream on Cloudinary...")
    prefix = f"coding_for_freedom/{TUTORIALS_CLOUD_FOLDER}/"
    deleted_total = 0
    try:
        for _ in range(50):                      # each call removes up to a few hundred assets
            res = cloudinary.api.delete_resources_by_prefix(prefix, resource_type="video", invalidate=True)
            deleted_total += len(res.get("deleted", {}) or {})
            if not res.get("partial"):
                break
        try:                                      # a zip/manifest stored as a raw asset, if any
            cloudinary.api.delete_resources_by_prefix(prefix, resource_type="raw", invalidate=True)
        except Exception:
            pass
        remaining = cloudinary.api.resources(
            type="upload", resource_type="video", prefix=prefix, max_results=1
        ).get("resources", [])
    except Exception as exc:
        print(f"❌ Could not clear the Cloudinary tutorial stream: {exc}")
        return False

    if remaining:
        print("❌ Tutorial assets still remain on Cloudinary — the reset will be retried on the next run.")
        return False

    for key in [k for k in list(tracker.keys()) if k.startswith("youtube_tutorial_")]:
        del tracker[key]
    tracker[TUTORIAL_MIGRATION_FLAG] = True

    removed_zips = 0
    for zip_path in glob.glob(os.path.join(DEST_DIR, "live_stream_playlist_*.zip")):
        try:
            os.remove(zip_path)
            removed_zips += 1
        except Exception as exc:
            print(f"⚠️ Could not delete old zip {zip_path}: {exc}")

    tracker["_stream_cycle"] = {
        "id": int(cycle),
        "min_number": int(min_number),
        "reset_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    print(f"  Deleted {deleted_total} Cloudinary tutorial video(s) and {removed_zips} old zip file(s).")
    print("  A fresh playlist zip will be built from the new cycle's videos.")
    return True


def cleanup_local_destination_folder(tracker: dict):
    """Removes stale files from DEST_DIR while preserving active assets and tracking manifests."""
    print("🧹 Checking DEST_DIR for stale local staging files...")
    if os.path.exists(DEST_DIR):
        active_keys = set(tracker.keys())
        for fpath in glob.glob(os.path.join(DEST_DIR, "*.*")):
            fname = os.path.basename(fpath)
            if fname in ["media_urls.json", "upload_tracker.json"] or fname.endswith(".zip"):
                continue
            
            base_key = os.path.splitext(fname)[0]
            if base_key not in active_keys and not any(base_key in k for k in active_keys):
                try:
                    os.remove(fpath)
                except Exception as e:
                    print(f"⚠️ Could not delete stale staging file {fpath}: {e}")

# ==========================================
# HELPERS
# ==========================================
def extract_number_and_category(filename):
    pattern = r"^(\d+)_(tiktok_ready_tutorial|youtube_ready_tutorial)\.(mp4|txt)$"
    match = re.match(pattern, filename, re.IGNORECASE)
    if match:
        return int(match.group(1)), match.group(2).lower()
    return None, None

# Cloudinary free plan hard limit: 100 MB per video upload.
# A small safety margin avoids borderline files that flip over the limit
# due to container overhead.
CLOUDINARY_MAX_BYTES = 100 * 1024 * 1024          # 100 MB (API enforcement)
CLOUDINARY_SAFE_BYTES = int(95 * 1024 * 1024)     # 95 MB target (5 MB safety margin)

# CRF schedule for adaptive compression.
# CRF 26 is the starting point (same as the original fixed value).
# Each retry step raises CRF by 4, progressively trading quality for size.
# CRF 42 is the ceiling — below this libx264 still produces watchable output.
# If the file is still too large at CRF 42, scale also drops to 720p.
CRF_SCHEDULE = [26, 30, 34, 38, 42]

def is_valid_video(path: str) -> bool:
    """
    Return True if ffprobe can read the file and report a duration.
    Catches missing files, zero-byte files, and truncated MP4s that are
    missing their moov atom (e.g. a render that was interrupted or is still
    being written).
    """
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return False
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0 and r.stdout.strip() not in ("", "N/A")
    except Exception:
        return False


def wait_until_stable(path: str, checks: int = 3, interval: float = 2.0) -> bool:
    """
    Return True once the file size stays unchanged for `checks` consecutive
    polls (so we don't grab a file that is still being written).
    Returns False if the file disappears.
    """
    try:
        last = os.path.getsize(path)
        stable = 0
        while stable < checks:
            time.sleep(interval)
            size = os.path.getsize(path)
            if size == last:
                stable += 1
            else:
                stable, last = 0, size
        return True
    except OSError:
        return False


def compress_video(input_path: str, output_path: str, crf: int = 26, scale: str = None) -> bool:
    """
    Compress a single video at a specific CRF value.
    scale — optional ffmpeg scale filter, e.g. "1280:720" to downscale.

    Returns True on success, False if ffmpeg failed (the caller decides what
    to do) so a single bad file never aborts the whole pipeline.
    """
    label = f"CRF={crf}" + (f" + scale={scale}" if scale else "")
    print(f"🎬 Compressing ({label}): "
          f"{os.path.basename(input_path)} -> {os.path.basename(output_path)}")

    vf_filters = []
    if scale:
        vf_filters.append(f"scale={scale}")

    cmd = [
        "ffmpeg", "-i", input_path,
        "-vcodec", "libx264", "-crf", str(crf),
        "-preset", "slow", "-pix_fmt", "yuv420p",
        "-acodec", "aac", "-b:a", "128k",
        "-movflags", "+faststart",   # put the moov index at the front
    ]
    if vf_filters:
        cmd += ["-vf", ",".join(vf_filters)]
    cmd += ["-y", output_path]

    try:
        subprocess.run(cmd, check=True)
        return True
    except subprocess.CalledProcessError as e:
        print(f"  ❌ ffmpeg failed on {os.path.basename(input_path)} (exit {e.returncode}).")
        # Remove any partial output so it can't be mistaken for a good file.
        try:
            if os.path.exists(output_path):
                os.remove(output_path)
        except OSError:
            pass
        return False


def compress_and_upload(
    input_path: str,
    output_path: str,
    public_id_name: str,
    resource_type: str = "video",
) -> str | None:
    """
    Adaptive compress-then-upload pipeline.

    Algorithm:
      1. Compress at CRF_SCHEDULE[0] (CRF 26 — same quality as before).
      2. Check output file size.
         • If ≤ CLOUDINARY_SAFE_BYTES (95 MB) → upload immediately.
         • If > limit → re-compress at the next CRF in the schedule (lower
           quality, smaller file) and repeat.
      3. After exhausting CRF_SCHEDULE without fitting, try one final pass
         at the ceiling CRF + downscale to 720p (for portrait: 720:1280).
      4. If still too large, abort and print a clear error with the final size.

    This guarantees that Cloudinary's 100 MB hard limit is never hit,
    eliminating the "File size too large" upload errors entirely.

    Returns the Cloudinary secure_url on success, None on failure.
    """
    # ── Pre-flight: make sure the source is complete and readable ────────────
    if resource_type == "video":
        if not os.path.isfile(input_path):
            print(f"  ❌ Skipping {os.path.basename(input_path)}: file not found.")
            return None
        if not wait_until_stable(input_path):
            print(f"  ❌ Skipping {os.path.basename(input_path)}: file disappeared while checking.")
            return None
        if not is_valid_video(input_path):
            print(
                f"  ❌ Skipping {os.path.basename(input_path)}: unreadable or incomplete "
                f"(missing moov atom?). Re-render it and run again."
            )
            return None

    last_size = None

    for attempt, crf in enumerate(CRF_SCHEDULE):
        # Detect portrait video from the input filename or dimensions.
        # We infer orientation from the previously-compressed file when available,
        # otherwise we fall back to assuming landscape for the initial attempt.
        scale = None
        if not compress_video(input_path, output_path, crf=crf, scale=scale):
            return None

        file_size = os.path.getsize(output_path)
        last_size  = file_size
        size_mb    = file_size / (1024 * 1024)

        if file_size <= CLOUDINARY_SAFE_BYTES:
            print(f"  ✅ Size OK at CRF {crf}: {size_mb:.1f} MB — uploading…")
            return upload_to_cloudinary(output_path, public_id_name, resource_type)

        print(
            f"  ⚠️  CRF {crf} → {size_mb:.1f} MB > "
            f"{CLOUDINARY_SAFE_BYTES // (1024*1024)} MB limit "
            f"— trying higher CRF…"
        )

    # ── Final fallback: ceiling CRF + 720p downscale ─────────────────────────
    # Detect portrait (taller than wide) by probing the output from the last
    # CRF pass — avoids re-probing the source.
    ceiling_crf = CRF_SCHEDULE[-1]
    try:
        probe_cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=p=0",
            output_path,
        ]
        dims = subprocess.check_output(probe_cmd, stderr=subprocess.DEVNULL).decode().strip()
        w, h = (int(x) for x in dims.split(","))
        # Portrait if taller than wide → scale width to 720, preserve ratio
        scale_filter = "720:-2" if w < h else "-2:720"
    except Exception:
        scale_filter = "-2:720"   # safe landscape default

    print(
        f"  ⚠️  All CRF passes exceeded limit. "
        f"Final attempt: CRF {ceiling_crf} + 720p downscale…"
    )
    if not compress_video(input_path, output_path, crf=ceiling_crf, scale=scale_filter):
        return None

    file_size = os.path.getsize(output_path)
    size_mb   = file_size / (1024 * 1024)

    if file_size <= CLOUDINARY_SAFE_BYTES:
        print(f"  ✅ 720p fallback fits: {size_mb:.1f} MB — uploading…")
        return upload_to_cloudinary(output_path, public_id_name, resource_type)

    print(
        f"  ❌ Cannot compress {os.path.basename(input_path)} below "
        f"{CLOUDINARY_SAFE_BYTES // (1024*1024)} MB. "
        f"Final size: {size_mb:.1f} MB. "
        f"The source video may be too long or too high-bitrate. "
        f"Split it into shorter segments and re-run."
    )
    return None

def wait_for_cloudinary(max_wait: int = 300) -> bool:
    """
    Blocks until api.cloudinary.com resolves (DNS) and accepts a TCP connection,
    or max_wait seconds pass.  A 'getaddrinfo failed' error means the PC itself
    has no working DNS/internet at that moment, so hammering the upload call
    is pointless -- we poll cheaply until the network is back.
    """
    deadline = time.time() + max_wait
    delay = 3
    while True:
        try:
            socket.getaddrinfo("api.cloudinary.com", 443)
            with socket.create_connection(("api.cloudinary.com", 443), timeout=8):
                return True
        except OSError:
            if time.time() >= deadline:
                return False
            print(f"  \U0001F4F6 Network/DNS down -- rechecking in {delay}s...")
            time.sleep(delay)
            delay = min(delay * 2, 30)


def upload_to_cloudinary(file_path, public_id_name, resource_type="video", max_retries=6):
    print(f"☁️ Uploading {os.path.basename(file_path)} to Cloudinary as '{public_id_name}' ({resource_type})...")
    target_public_id = f"coding_for_freedom/{public_id_name}"

    for attempt in range(1, max_retries + 1):
        # Don't even start an upload until DNS + TCP to Cloudinary work.
        if not wait_for_cloudinary():
            print(f"⚠️ Attempt {attempt}/{max_retries}: Cloudinary unreachable after waiting 5 min.")
            if attempt == max_retries:
                print(f"❌ Giving up on {file_path}.")
                return None
            continue

        try:
            if resource_type == "video":
                response = cloudinary.uploader.upload_large(
                    file_path,
                    resource_type=resource_type,
                    public_id=target_public_id,
                    overwrite=True,
                    invalidate=True,
                    chunk_size=6 * 1024 * 1024,   # must be > 5 MiB (Cloudinary minimum for non-final chunks)
                    timeout=300
                )
            else:
                response = cloudinary.uploader.upload(
                    file_path,
                    resource_type=resource_type,
                    public_id=target_public_id,
                    overwrite=True,
                    invalidate=True,
                    timeout=120
                )

            secure_url = response.get("secure_url")
            print(f"✅ Successfully uploaded: {secure_url}")
            return secure_url

        except Exception as file_error:
            # Exponential backoff with jitter: ~5s, 10s, 20s, 40s, 80s (capped at 120s)
            wait_time = min(5 * 2 ** (attempt - 1), 120) + random.uniform(0, 3)
            print(f"⚠️ Attempt {attempt}/{max_retries} failed for {os.path.basename(file_path)}: {file_error}")
            if attempt < max_retries:
                print(f"  ⏳ Retrying in {wait_time:.0f}s...")
                time.sleep(wait_time)
            else:
                print(f"❌ All {max_retries} upload attempts failed for {file_path}.")
                return None

def get_latest_dated_subfolder(parent_dir):
    if not os.path.exists(parent_dir):
        return None
    subfolders = [os.path.join(parent_dir, d) for d in os.listdir(parent_dir) if os.path.isdir(os.path.join(parent_dir, d))]
    if not subfolders:
        return None
    return max(subfolders, key=lambda x: (os.path.basename(x), os.path.getmtime(x)))

def register_video_for_playlist(key: str, file_path: str, url: str):
    """Registers successfully processed videos for sequential loop packaging."""
    file_mtime = os.path.getmtime(file_path) if os.path.exists(file_path) else time.time()
    stream_playlist_registry.append({
        "key": key,
        "local_path": file_path,
        "url": url,
        "mtime": file_mtime
    })

def create_streaming_zip_package():
    """
    Creates a zip folder containing compressed videos and an ordered playlist JSON.

    Sorting strategy:
      1. Tutorial videos (keys in TUTORIAL_ASSET_KEYS) appear first, in the canonical
         order defined by that list — this matches the sequence the Live Class Stream
         fallback player on the website expects.
      2. Any remaining registered assets follow, sorted by mtime ascending.

    The embedded playlist_sequence.json also carries an ``is_tutorial`` flag so the
    frontend can distinguish tutorial content from incidental media.
    """
    if not stream_playlist_registry:
        print("ℹ️ No video assets available to package into zip.")
        return

    # Separate tutorial assets (honour canonical order) from the rest (sort by mtime)
    tutorial_order = {key: idx for idx, key in enumerate(TUTORIAL_ASSET_KEYS)}
    tutorial_items = sorted(
        [item for item in stream_playlist_registry if item["key"] in tutorial_order],
        key=lambda x: tutorial_order[x["key"]]
    )
    other_items = sorted(
        [item for item in stream_playlist_registry if item["key"] not in tutorial_order],
        key=lambda x: x["mtime"]
    )
    sorted_playlist = tutorial_items + other_items

    zip_filename = f"live_stream_playlist_{int(time.time())}.zip"
    zip_path = os.path.join(DEST_DIR, zip_filename)

    print(f"\n📦 Packaging {len(sorted_playlist)} videos into tutorial-ordered streaming archive: {zip_filename}")

    playlist_metadata = []

    try:
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for index, item in enumerate(sorted_playlist):
                l_path = item["local_path"]
                if os.path.exists(l_path):
                    arc_name = f"{index:02d}_{os.path.basename(l_path)}"
                    zipf.write(l_path, arcname=arc_name)
                    playlist_metadata.append({
                        "sequence_order": index + 1,
                        "key":            item["key"],
                        "filename":       arc_name,
                        "url":            item["url"],
                        "timestamp":      item["mtime"],
                        "is_tutorial":    item["key"] in tutorial_order,
                    })

            # Embed JSON manifest inside the zip file for web integration reference
            manifest_data = json.dumps(playlist_metadata, indent=4)
            zipf.writestr("playlist_sequence.json", manifest_data)

        print(f"✅ Successfully created streaming archive at: {zip_path}")
    except Exception as zip_error:
        print(f"❌ Failed to create streaming zip package: {zip_error}")

# ==========================================
# PROCESS STATIC ASSETS
# ==========================================
def process_static_assets(tracker: dict):
    print(f"\n🖼️ Processing Static Assets (Logo & Backgrounds)...")
    for key, filename in STATIC_ASSETS.items():
        file_path = os.path.join(STELLAR_VIEWS_DIR, filename)
        if not os.path.exists(file_path):
            continue

        cloud_key = f"static/{key}"
        fresh, cached_url = is_asset_fresh(key, file_path, tracker, permanent=True)
        
        if fresh:
            print(f"  ⚡ {key} ({filename}) — unchanged, skipping upload.")
            uploaded_media_urls[key] = cached_url
            continue

        url = upload_to_cloudinary(file_path, cloud_key, resource_type="image")
        if url:
            uploaded_media_urls[key] = url
            tracker[key] = {
                "url": url,
                "timestamp": time.time(),
                "source_path": file_path,
                "mtime": os.path.getmtime(file_path),
                "size": os.path.getsize(file_path)
            }

# ==========================================
# PROCESS STELLAR VIEWS
# ==========================================
def process_stellar_views(tracker: dict):
    print(f"\n🌟 Processing Daily Engagement Media...")

    # --- NASA APOD Feature ---
    latest_nasa_folder = get_latest_dated_subfolder(NASA_APOD_PARENT_DIR)
    nasa_video_src = None
    if latest_nasa_folder:
        mp4_files = glob.glob(os.path.join(latest_nasa_folder, "*.mp4"))
        if mp4_files:
            nasa_video_src = mp4_files[0]

    if nasa_video_src and os.path.exists(nasa_video_src):
        dst_path = os.path.join(DEST_DIR, f"{CARD_KEY_APOD}.mp4")
        fresh, cached_url = is_asset_fresh(CARD_KEY_APOD, nasa_video_src, tracker, permanent=False)
        if fresh:
            print(f"  ⚡ {CARD_KEY_APOD} — uploaded within 18 h, skipping.")
            uploaded_media_urls[CARD_KEY_APOD] = cached_url
            register_video_for_playlist(CARD_KEY_APOD, dst_path, cached_url)
        else:
            try:
                url = compress_and_upload(nasa_video_src, dst_path, CARD_KEY_APOD, resource_type="video")
                if url:
                    uploaded_media_urls[CARD_KEY_APOD] = url
                    tracker[CARD_KEY_APOD] = {
                        "url": url, "timestamp": time.time(), "source_path": nasa_video_src,
                        "mtime": os.path.getmtime(nasa_video_src), "size": os.path.getsize(nasa_video_src)
                    }
                    register_video_for_playlist(CARD_KEY_APOD, dst_path, url)
            except Exception as e:
                print(f"❌ Failed to process NASA APOD video: {e}")

    # --- Educational Motivation ---
    quote_video_src = None
    if os.path.exists(QUOTE_DIR):
        mp4_files = glob.glob(os.path.join(QUOTE_DIR, "*.mp4"))
        if mp4_files:
            quote_video_src = max(mp4_files, key=os.path.getmtime)

    if quote_video_src and os.path.exists(quote_video_src):
        dst_path = os.path.join(DEST_DIR, f"{CARD_KEY_EDUCATIONAL}.mp4")
        fresh, cached_url = is_asset_fresh(CARD_KEY_EDUCATIONAL, quote_video_src, tracker, permanent=False)
        if fresh:
            print(f"  ⚡ {CARD_KEY_EDUCATIONAL} — uploaded within 18 h, skipping.")
            uploaded_media_urls[CARD_KEY_EDUCATIONAL] = cached_url
            register_video_for_playlist(CARD_KEY_EDUCATIONAL, dst_path, cached_url)
        else:
            try:
                url = compress_and_upload(quote_video_src, dst_path, CARD_KEY_EDUCATIONAL, resource_type="video")
                if url:
                    uploaded_media_urls[CARD_KEY_EDUCATIONAL] = url
                    tracker[CARD_KEY_EDUCATIONAL] = {
                        "url": url, "timestamp": time.time(), "source_path": quote_video_src,
                        "mtime": os.path.getmtime(quote_video_src), "size": os.path.getsize(quote_video_src)
                    }
                    register_video_for_playlist(CARD_KEY_EDUCATIONAL, dst_path, url)
            except Exception as e:
                print(f"❌ Failed to process Educational Quote video: {e}")

    # --- Curated Pipeline Stream ---
    bing_video_src = os.path.join(STELLAR_VIEWS_DIR, "bing_media.mp4")
    if os.path.exists(bing_video_src):
        dst_path = os.path.join(DEST_DIR, f"{CARD_KEY_CURATED}.mp4")
        fresh, cached_url = is_asset_fresh(CARD_KEY_CURATED, bing_video_src, tracker, permanent=False)
        if fresh:
            print(f"  ⚡ {CARD_KEY_CURATED} — uploaded within 18 h, skipping.")
            uploaded_media_urls[CARD_KEY_CURATED] = cached_url
            register_video_for_playlist(CARD_KEY_CURATED, dst_path, cached_url)
        else:
            try:
                url = compress_and_upload(bing_video_src, dst_path, CARD_KEY_CURATED, resource_type="video")
                if url:
                    uploaded_media_urls[CARD_KEY_CURATED] = url
                    tracker[CARD_KEY_CURATED] = {
                        "url": url, "timestamp": time.time(), "source_path": bing_video_src,
                        "mtime": os.path.getmtime(bing_video_src), "size": os.path.getsize(bing_video_src)
                    }
                    register_video_for_playlist(CARD_KEY_CURATED, dst_path, url)
            except Exception as e:
                print(f"❌ Failed to process Curated Pipeline video: {e}")

# ==========================================
# PROCESS PIPELINE DROPS
# ==========================================
def process_pipeline_drops(tracker: dict):
    """
    Handles two pipeline categories with completely separate upload strategies:

    TikTok (tiktok_ready_tutorial)
    ─────────────────────────────
    • Picks the highest-numbered file (newest tutorial) for the hub card slot.
    • is_asset_fresh() detects the new file automatically — no manual reset needed.
    • Uploads to: coding_for_freedom/tiktok_automation  (root level)
    • Tracker key: CARD_KEY_TIKTOK = "tiktok_automation"

    YouTube (youtube_ready_tutorial)
    ────────────────────────────────
    • Processes EVERY file found, sorted by source number (oldest first).
    • Each file uploads to: coding_for_freedom/tutorials/youtube_tutorial_NNN
    • Tracker key per file: "youtube_tutorial_001", "002", …
    • is_asset_fresh() skips files whose mtime/size hasn't changed, so only
      NEW tutorials are uploaded on each run — existing ones are left in place.
    • The stream playlist grows automatically: fetch_tutorial_playlist() in
      run_web.py scans the entire tutorials/ folder and sorts by Cloudinary
      created_at, so the oldest-to-newest sequence is preserved regardless
      of when each run happens.
    """
    if not os.path.exists(SOURCE_DIR):
        return

    all_files = os.listdir(SOURCE_DIR)

    # ── TikTok: single hub card (latest/highest-numbered file) ───────────────
    # Always picks the highest-numbered file so the hub card updates to the
    # newest tutorial each run.  is_asset_fresh() compares the selected file's
    # mtime/size against the tracker — when a new higher-numbered file exists,
    # the stored values won't match and the upload fires automatically.
    tiktok_candidates = []
    for fname in all_files:
        num, cat = extract_number_and_category(fname)
        if num is not None and cat == "tiktok_ready_tutorial" and fname.endswith(".mp4"):
            tiktok_candidates.append((num, fname))

    if tiktok_candidates:
        tiktok_candidates.sort(key=lambda x: x[0])
        latest_num, _ = tiktok_candidates[-1]          # highest number = newest tutorial
        base_name   = f"{latest_num}_tiktok_ready_tutorial"
        video_src   = os.path.join(SOURCE_DIR, f"{base_name}.mp4")
        caption_src = os.path.join(SOURCE_DIR, f"{base_name}.txt")
        video_dst   = os.path.join(DEST_DIR,   f"{base_name}.mp4")
        caption_dst = os.path.join(DEST_DIR,   f"{CARD_KEY_TIKTOK}.txt")

        if os.path.exists(caption_src):
            shutil.copy2(caption_src, caption_dst)

        fresh, cached_url = is_asset_fresh(CARD_KEY_TIKTOK, video_src, tracker, permanent=True)
        if fresh:
            print(f"  ⚡ {CARD_KEY_TIKTOK} — fresh, skipping upload.")
            uploaded_media_urls[CARD_KEY_TIKTOK] = cached_url
            register_video_for_playlist(CARD_KEY_TIKTOK, video_dst, cached_url)
        else:
            url = compress_and_upload(video_src, video_dst, CARD_KEY_TIKTOK, resource_type="video")
            if url:
                uploaded_media_urls[CARD_KEY_TIKTOK] = url
                tracker[CARD_KEY_TIKTOK] = {
                    "url":         url,
                    "timestamp":   time.time(),
                    "source_path": video_src,
                    "mtime":       os.path.getmtime(video_src),
                    "size":        os.path.getsize(video_src),
                }
                register_video_for_playlist(CARD_KEY_TIKTOK, video_dst, url)
                print(f"  ✅ {CARD_KEY_TIKTOK} → coding_for_freedom/{CARD_KEY_TIKTOK}")

    # ── YouTube: full series → tutorials/ folder (stream playlist) ───────────
    yt_candidates = []
    for fname in all_files:
        num, cat = extract_number_and_category(fname)
        if num is not None and cat == "youtube_ready_tutorial" and fname.endswith(".mp4"):
            yt_candidates.append((num, fname))

    if not yt_candidates:
        print("ℹ️  No youtube_ready_tutorial files found — stream upload skipped.")
        return

    # Sort ascending so lower-numbered (older) tutorials upload first,
    # preserving oldest-to-newest order in Cloudinary's created_at timestamps.
    cycle_min = _stream_min_number(tracker)
    if cycle_min:
        skipped_old = [c for c in yt_candidates if c[0] < cycle_min]
        yt_candidates = [c for c in yt_candidates if c[0] >= cycle_min]
        if skipped_old:
            print(f"ℹ️  Ignoring {len(skipped_old)} video(s) from the previous cycle still in Yt_Outputs.")
        if not yt_candidates:
            print("ℹ️  No youtube_ready_tutorial files for the current cycle yet.")
            return

    yt_candidates.sort(key=lambda x: x[0])
    print(f"\n📚 Processing {len(yt_candidates)} YouTube tutorial(s) for stream playlist...")

    for num, fname in yt_candidates:
        tracker_key = f"youtube_tutorial_{num:03d}"
        base_name   = f"{num}_youtube_ready_tutorial"
        video_src   = os.path.join(SOURCE_DIR, f"{base_name}.mp4")
        caption_src = os.path.join(SOURCE_DIR, f"{base_name}.txt")
        video_dst   = os.path.join(DEST_DIR,   f"{base_name}.mp4")
        caption_dst = os.path.join(DEST_DIR,   f"{tracker_key}.txt")
        cloud_key   = f"{TUTORIALS_CLOUD_FOLDER}/{tracker_key}"

        if os.path.exists(caption_src):
            shutil.copy2(caption_src, caption_dst)

        fresh, cached_url = is_asset_fresh(tracker_key, video_src, tracker, permanent=True)
        if fresh:
            print(f"  ⚡ {tracker_key} — already on Cloudinary, skipping.")
            uploaded_media_urls[tracker_key] = cached_url
            register_video_for_playlist(tracker_key, video_dst, cached_url)
            continue

        url = compress_and_upload(video_src, video_dst, cloud_key, resource_type="video")
        if url:
            uploaded_media_urls[tracker_key] = url
            tracker[tracker_key] = {
                "url":         url,
                "timestamp":   time.time(),
                "source_path": video_src,
                "mtime":       os.path.getmtime(video_src),
                "size":        os.path.getsize(video_src),
            }
            register_video_for_playlist(tracker_key, video_dst, url)
            print(f"  ✅ {tracker_key} → coding_for_freedom/{cloud_key}")

# ==========================================
# MAIN
# ==========================================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset-stream", action="store_true",
                        help="A new prompt cycle started: clear the Cloudinary tutorial stream and old zip first.")
    parser.add_argument("--cycle", type=int, default=0, help="Cycle number (used with --reset-stream).")
    parser.add_argument("--min-number", type=int, default=0,
                        help="First Yt_Outputs batch number of the new cycle (used with --reset-stream).")
    args, _unknown = parser.parse_known_args()

    os.makedirs(DEST_DIR, exist_ok=True)

    tracker = load_tracker()

    try:
        if args.reset_stream:
            if not reset_tutorial_stream(tracker, args.cycle, args.min_number):
                save_tracker(tracker)
                sys.exit(1)          # nothing is uploaded until the old stream is gone

        cleanup_local_destination_folder(tracker)
        clear_tutorial_cloudinary_assets(tracker)   # one-time migration; no-op after first run

        process_static_assets(tracker)
        process_pipeline_drops(tracker)
        process_stellar_views(tracker)

        # Package files into an ordered zip archive for chronological website playback
        create_streaming_zip_package()
    finally:
        # Always persist tracking state, even if a step above crashes, so
        # completed uploads are not repeated on the next run.
        save_tracker(tracker)

    # Write manifest for frontend/backend fallbacks
    json_path = os.path.join(DEST_DIR, "media_urls.json")
    with open(json_path, "w", encoding="utf-8") as json_file:
        json.dump(uploaded_media_urls, json_file, indent=4)
    print(f"\n💾 Saved active cloud media URLs to: {json_path}")

    print(f"\n✅ Processing cycle complete! Manifest placed in: {DEST_DIR}")

if __name__ == "__main__":
    main()