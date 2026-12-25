#!/usr/bin/env python3
"""
tutorial_poster.py

Posts a local tutorial video to:
- Instagram Business / Creator account (via a public video URL)
- Facebook Page (via direct MP4 upload)
- Instagram & Facebook Stories (auto-trimmed, padded to 9:16 1080x1920 vertical format)

Integrated Enhancements:
- Story Media Pre-processing: Automatically scales, pads to 1080x1920 (9:16), trims to <=58s, 
  and applies +faststart to prevent Facebook Story "Finishing up..." processing hangs.
- Multi-Asset Cloudinary Tracking: Manages pending deletions as a list so main, 
  trimmed story, and Manim uploads are all automatically cleaned up on subsequent runs.
- Meta Resumable Chunk Validation: Automatically aligns chunk byte sizes to 256 KB multiples 
  to satisfy Meta Graph API strict constraints.
- Temp Media Lifecycle Cleanup: Ensures intermediate re-encoded Facebook retry files 
  and formatted Story files are scrubbed after usage.
- Flexible Text Sidecar Cleanup: Removes matching caption sidecars reliably on 
  successful posts without strict name format limitations.
- Robust Filename Matching: Extracts numeric IDs from prefixed (`003_file.mp4`) and 
  suffixed (`tiktok_tutorial_003.mp4`) naming structures, scanning across WATCH_DIR and MARKETING_DIR.

Reliability / Security Enhancements (v2):
- Social Rendition: Builds ONE 1080x1920 / <=30fps / capped-bitrate H.264 copy of long or
  oversized source videos and reuses it for Cloudinary->Instagram AND Facebook. Much faster for
  Meta to process than a 1440x2560 master, and avoids Facebook's code 6000 / 1363019 failures.
- Adaptive Instagram wait: container timeout scales with video length (env IG_CONTAINER_TIMEOUT
  overrides), exponential poll back-off, status changes logged, ERROR / EXPIRED surfaced clearly.
- Container resume: if Instagram is still processing when we give up, the container id is saved
  to poster_state.json and the next run resumes + publishes it instead of re-uploading everything.
- Publish retry: media_publish is retried on "media not ready" (9007 / 2207027).
- Per-platform idempotency: poster_state.json remembers which platforms already succeeded for a
  file, so re-running after an Instagram failure no longer duplicates the Facebook post / stories.
  Use --force to ignore the state.
- Facebook fixes: processing failures are no longer swallowed by the poller (they now trigger the
  smaller-copy retry immediately), resumable/direct routing is consistent with
  FACEBOOK_RESUMABLE_THRESHOLD_BYTES, polling logs are throttled, and the timeout is configurable.
- Secret redaction: access tokens / app secrets are scrubbed from log lines, tracebacks and the
  printed JSON result; urllib3 request logging is off unless DEBUG_HTTP=1.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cloudinary
import cloudinary.uploader
import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SCRIPT_DIR = Path(__file__).resolve().parent
SECRETS_FILE = SCRIPT_DIR / "secrets.env"
load_dotenv(dotenv_path=SECRETS_FILE)

GRAPH_API_VERSION = os.getenv("GRAPH_API_VERSION", "v25.0")
GRAPH_API_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"
GRAPH_API_BASE_NO_VERSION = "https://graph.facebook.com"
GRAPH_VIDEO_API_BASE = f"https://graph-video.facebook.com/{GRAPH_API_VERSION}"

INSTAGRAM_CAPTION_MAX = 2200
FACEBOOK_POST_MAX = 63206

WATCH_DIR = Path(os.getenv("YT_OUTPUT_DIR", r"C:\Users\Jeremy\Desktop\Yt_Outputs"))
MARKETING_DIR = Path(os.getenv("MARKETING_DIR", r"C:\Users\Jeremy\Desktop\Marketting"))

MANIM_STORY_FOLDERS = [
    Path(os.getenv("MANIM_STORY_FOLDER_1", r"C:\Users\Jeremy\Desktop\manim\Output\videos\enhanced_wth_bgvid_advanced\1080p60")),
    Path(os.getenv("MANIM_STORY_FOLDER_2", r"C:\Users\Jeremy\Desktop\manim\Output\videos\spectacular_bgvid_advanced\1080p60")),
    Path(os.getenv("MANIM_STORY_FOLDER_3", r"C:\Users\Jeremy\Desktop\manim\Output\videos\spectacular_pro\1080p60")),
]

# ── Binance Story Configuration ───────────────────────────────────────────
# Folder with Binance screenshot PNGs. The most-recently-modified PNG is
# used each run. A state file prevents re-posting the same image twice;
# add a new PNG to the folder to trigger a new story.
BINANCE_PNG_FOLDER       = Path(os.getenv("BINANCE_PNG_FOLDER", r"C:\Users\Jeremy\Desktop\Binance"))
BINANCE_STORY_STATE_FILE = SCRIPT_DIR / "binance_story_state.json"
BINANCE_MUSIC_DIR        = SCRIPT_DIR / "music"
BINANCE_BIO_LINK_TEXT    = "Coding For Freedom \u2014 Python, Automation & Crypto Signals"
BINANCE_BIO_LINK_URL     = "https://jeremy-dhy98.github.io/"

DELETE_AFTER_SUCCESS = os.getenv("DELETE_AFTER_SUCCESS", "1") == "1"

# -- Tutorial-only mode (POSTER_TUTORIAL_ONLY=1, set by the GitHub workflow) ---------------------------------
# The poster then handles ONLY the tutorial files named NN_tiktok_ready_tutorial.mp4 in WATCH_DIR. It ignores every
# other .mp4 there (for example NN_youtube_ready_tutorial.mp4, which belongs to the YouTube uploader) and it skips
# the marketing video, the Manim stories and the Binance story. Off by default, so running it by hand is unchanged.
TUTORIAL_ONLY = os.getenv("POSTER_TUTORIAL_ONLY", "") == "1"
TUTORIAL_NAME_RE = re.compile(r"^\d+_tiktok_ready_tutorial\.mp4$", re.IGNORECASE)

# YouTube-only files: these belong to the "YouTube tutorials" workflow (verse_canvas_updated.py) and must
# never be picked up by this poster. Matches e.g. 1_youtube_short_teaser.mp4 / 3_youtube_ready_tutorial.mp4.
YOUTUBE_ONLY_NAME_RE = re.compile(r"^(?:\d+_)?youtube_(?:short_teaser|ready_tutorial)(?:_\d+)?\.mp4$", re.IGNORECASE)


def _is_youtube_only(path: Path) -> bool:
    return bool(YOUTUBE_ONLY_NAME_RE.match(path.name))


# ALLOW-LIST for the shared Yt_Outputs folder: this poster only ever posts
#   NN_tiktok_ready_tutorial.mp4   (the tutorial video)   and   NN_pdf_ready_tutorial.pdf   (the carousel PDF).
# Everything else that lands there (poetry such as poem_tiktok_vertical*.mp4, the YouTube teaser, ...) belongs to
# another workflow and is ignored. Marketing and Manim media come from their own folders and are unaffected.
CAROUSEL_PDF_NAME_RE = re.compile(r"^\d+_pdf_ready_tutorial\.pdf$", re.IGNORECASE)
CLOUDINARY_PENDING_DELETE_FILE = SCRIPT_DIR / "cloudinary_pending_delete.json"

INSTAGRAM_STORY_MAX_SECONDS = int(os.getenv("INSTAGRAM_STORY_MAX_SECONDS", "58"))

CLOUDINARY_MAX_UPLOAD_BYTES = int(os.getenv("CLOUDINARY_MAX_UPLOAD_BYTES", str(100 * 1024 * 1024)))
CLOUDINARY_COMPRESSED_DIR = SCRIPT_DIR / "cloudinary_compressed"
CLOUDINARY_PRESET = os.getenv("CLOUDINARY_PRESET", "slow")
CLOUDINARY_AUDIO_BITRATE = os.getenv("CLOUDINARY_AUDIO_BITRATE", "128k")
try:
    CLOUDINARY_CRF_START = int(os.getenv("CLOUDINARY_CRF", "20"))
except ValueError:
    CLOUDINARY_CRF_START = 20

FACEBOOK_RESUMABLE_THRESHOLD_BYTES = int(
    os.getenv("FACEBOOK_RESUMABLE_THRESHOLD_BYTES", str(25 * 1024 * 1024))
)

# Meta requires resumable upload chunks to be exact multiples of 256 KB (262144 bytes)
_raw_chunk_bytes = int(os.getenv("FACEBOOK_RESUMABLE_CHUNK_BYTES", str(4 * 1024 * 1024)))
FACEBOOK_RESUMABLE_CHUNK_BYTES = max(262144, (_raw_chunk_bytes // 262144) * 262144)
FACEBOOK_RESUMABLE_MAX_RETRIES = int(os.getenv("FACEBOOK_RESUMABLE_MAX_RETRIES", "3"))
FACEBOOK_PROCESS_TIMEOUT = int(os.getenv("FACEBOOK_PROCESS_TIMEOUT", "900"))
# The Facebook retry copy used "-preset slow" (about 11 minutes for a 3-minute video); veryfast is plenty.
FACEBOOK_RETRY_PRESET = os.getenv("FACEBOOK_RETRY_PRESET", "veryfast")

# -- Queue behaviour --------------------------------------------------------------------------------
# POSTER_MAX_VIDEOS_PER_RUN: how many tutorials one run may post (default 1 = one every run).
# POSTER_PARK_AFTER_FAILS:   a tutorial that fails this many runs in a row is moved to
#                            <Yt_Outputs>\_needs_attention so it cannot block the ones behind it (0 = never park).
POSTER_MAX_VIDEOS_PER_RUN = max(1, int(os.getenv("POSTER_MAX_VIDEOS_PER_RUN", "1")))
POSTER_PARK_AFTER_FAILS = max(0, int(os.getenv("POSTER_PARK_AFTER_FAILS", "3")))
POSTER_PARK_DIR = WATCH_DIR / "_needs_attention"

# ── Resilience settings ───────────────────────────────────────────────────
# Per-file record of which platforms already succeeded + any pending IG container.
POSTER_STATE_FILE = SCRIPT_DIR / "poster_state.json"

# Social rendition (shared Instagram + Facebook upload copy)
SOCIAL_RENDITION_ENABLED = os.getenv("SOCIAL_RENDITION", "1") == "1"
SOCIAL_RENDITION_DIR = SCRIPT_DIR / "social_renditions"
SOCIAL_RENDITION_PRESET = os.getenv("SOCIAL_RENDITION_PRESET", "medium")
SOCIAL_RENDITION_CRF = os.getenv("SOCIAL_RENDITION_CRF", "23")
SOCIAL_RENDITION_MAXRATE = os.getenv("SOCIAL_RENDITION_MAXRATE", "6M")
SOCIAL_RENDITION_BUFSIZE = os.getenv("SOCIAL_RENDITION_BUFSIZE", "12M")
SOCIAL_MAX_WIDTH = 1080
SOCIAL_MAX_HEIGHT = 1920
SOCIAL_MAX_FPS = 30.5

# Instagram container handling
IG_CONTAINER_TIMEOUT_OVERRIDE = os.getenv("IG_CONTAINER_TIMEOUT", "").strip()
IG_CONTAINER_RESUME_MAX_AGE_SECONDS = int(os.getenv("IG_CONTAINER_RESUME_MAX_AGE_SECONDS", str(20 * 3600)))
IG_REEL_MAX_SECONDS = int(os.getenv("IG_REEL_MAX_SECONDS", "900"))

log_level = logging.DEBUG if os.getenv("DEBUG") == "1" else logging.INFO
_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
logging.basicConfig(level=log_level, format=_LOG_FORMAT)
logger = logging.getLogger("tutorial_poster")

# ── Secret redaction ──────────────────────────────────────────────────────
# Graph API calls carry tokens in the query string, and requests/urllib3 log the
# full URL at DEBUG. These patterns scrub tokens from every log line, traceback
# and the printed result so logs are safe to paste/share.
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(
        r"(?i)\b(access_token|input_token|fb_exchange_token|client_secret|app_secret|api_secret)=([^&\s\"'\\]+)"
    ), r"\1=***"),
    (re.compile(r"(?i)\b(Authorization\W{1,4}(?:OAuth|Bearer)\s+)[A-Za-z0-9_|\-.%]+"), r"\1***"),
    (re.compile(r"\b\d{8,20}(?:\||%7C)[A-Za-z0-9_\-]{16,}"), "***|***"),   # app_id|app_secret
    (re.compile(r"\bEAA[A-Za-z0-9]{20,}"), "EAA***"),                       # Meta access tokens
]


def redact_secrets(value: Any) -> str:
    out = str(value)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


for _handler in logging.getLogger().handlers:
    _handler.setFormatter(RedactingFormatter(_LOG_FORMAT))

# urllib3 DEBUG prints every request URL (incl. query-string tokens). Off unless asked for.
if os.getenv("DEBUG_HTTP") != "1":
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def clean_env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


cloudinary.config(
    cloud_name=clean_env("CLOUDINARY_CLOUD_NAME"),
    api_key=clean_env("CLOUDINARY_API_KEY"),
    api_secret=clean_env("CLOUDINARY_API_SECRET"),
)

NUMERIC_PREFIX_RE = re.compile(r"^(?P<num>\d+)_(?P<base>.+)\.mp4$", re.IGNORECASE)
NUMERIC_SUFFIX_RE = re.compile(r"^(?P<base>.+?)_(?P<num>\d+)\.mp4$", re.IGNORECASE)


def make_session(retries: int = 3, backoff_factor: float = 1.0) -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=retries,
        connect=retries,
        read=retries,
        status=retries,
        backoff_factor=backoff_factor,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


session = make_session()
session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Tutorial-Poster/1.0"})


@dataclass
class TutorialAssets:
    title: str
    caption: str
    local_mp4: Path
    local_json: Path | None = None
    local_txt: Path | None = None
    public_mp4_url: str | None = None
    cloudinary_public_id: str | None = None
    rendition_mp4: Path | None = None


def truncate(text: str, limit: int) -> str:
    if not text:
        return ""
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def load_json_metadata(json_path: Path | None) -> dict[str, Any]:
    if not json_path or not json_path.exists():
        return {}
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("Tutorial JSON must contain an object/dictionary at the top level.")
    return data


def normalize_hashtags(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        raw = re.split(r"[\s,]+", value.strip())
        tags = [t for t in raw if t]
    elif isinstance(value, list):
        tags = [str(t).strip() for t in value if str(t).strip()]
    else:
        return []
    normalized = []
    for tag in tags:
        if not tag.startswith("#"):
            tag = f"#{tag}"
        normalized.append(tag)
    return normalized


def _extract_media_number(path: Path) -> int:
    """Extracts numerical ID from patterns like '003_file.mp4' or 'tiktok_tutorial_003.mp4'."""
    name = path.name.lower()
    
    m_prefix = NUMERIC_PREFIX_RE.match(name)
    if m_prefix:
        return int(m_prefix.group("num"))
        
    m_suffix = NUMERIC_SUFFIX_RE.match(name)
    if m_suffix:
        return int(m_suffix.group("num"))
        
    return 10**18


def _media_sort_key(path: Path) -> tuple[int, str]:
    return _extract_media_number(path), path.name.lower()


def discover_lowest_numbered_media(
    folder: Path = WATCH_DIR
) -> tuple[Path, Path | None, Path | None]:
    """
    Scans the given folder for .mp4 files, picking the one with the smallest
    numeric index and pairing it with matching .json or .txt sidecars.
    Only searches the specified folder — use discover_marketing_media() for
    MARKETING_DIR so the two directories are always processed independently.
    """
    if not folder.exists():
        raise FileNotFoundError(f"Directory not found: {folder}")

    candidates = [p for p in folder.glob("*.mp4") if TUTORIAL_NAME_RE.match(p.name)]

    if not candidates:
        raise FileNotFoundError(
            f"No NN_tiktok_ready_tutorial.mp4 files found in {folder}"
        )

    # Sort files by their extracted numerical index first, then alphabetically
    candidates.sort(key=_media_sort_key)
    video_path = candidates[0]

    json_path = video_path.with_suffix(".json")
    txt_path = video_path.with_suffix(".txt")

    return (
        video_path,
        json_path if json_path.exists() else None,
        txt_path if txt_path.exists() else None,
    )


def discover_tutorial_queue(
    folder: Path = WATCH_DIR,
) -> list[tuple[Path, Path | None, Path | None]]:
    """Every waiting tutorial MP4 in `folder`, lowest number first, with its .json/.txt sidecars."""
    if not folder.exists():
        return []
    candidates = [p for p in folder.glob("*.mp4") if p.is_file() and TUTORIAL_NAME_RE.match(p.name)]
    candidates.sort(key=_media_sort_key)
    queue = []
    for video in candidates:
        j, x = video.with_suffix(".json"), video.with_suffix(".txt")
        queue.append((video, j if j.exists() else None, x if x.exists() else None))
    return queue


def discover_marketing_media() -> tuple[Path, Path | None, Path | None] | None:
    """
    Finds the lowest-numbered .mp4 in MARKETING_DIR along with any matching
    .json / .txt sidecar files.  Returns None if the folder doesn't exist or
    contains no MP4 files, so callers can safely skip the marketing pipeline.
    """
    if not MARKETING_DIR.exists():
        logger.debug("Marketing directory not found, skipping: %s", MARKETING_DIR)
        return None

    candidates = list(MARKETING_DIR.glob("*.mp4"))
    if not candidates:
        logger.info("No MP4 files found in MARKETING_DIR: %s", MARKETING_DIR)
        return None

    candidates.sort(key=_media_sort_key)
    video_path = candidates[0]

    json_path = video_path.with_suffix(".json")
    txt_path = video_path.with_suffix(".txt")

    return (
        video_path,
        json_path if json_path.exists() else None,
        txt_path if txt_path.exists() else None,
    )


def find_newest_mp4_in_folder(folder: Path) -> Path | None:
    if not folder.exists() or not folder.is_dir():
        logger.warning("Manim story folder not found, skipping: %s", folder)
        return None

    candidates = [p for p in folder.glob("*.mp4") if p.is_file()]
    if not candidates:
        logger.info("No MP4 files found in %s", folder)
        return None

    return max(candidates, key=lambda p: p.stat().st_mtime)


def load_caption_from_txt(txt_path: Path | None) -> str | None:
    if not txt_path or not txt_path.exists():
        return None
    try:
        caption = txt_path.read_text(encoding="utf-8").strip()
        return caption or None
    except Exception as e:
        logger.warning("Could not read caption file %s: %s", txt_path, e)
        return None


def build_caption(meta: dict[str, Any], fallback_title: str = "Tutorial") -> str:
    headline = (
        meta.get("instagram_caption")
        or meta.get("facebook_caption")
        or meta.get("caption")
        or meta.get("title")
        or fallback_title
    )
    headline = str(headline).strip()
    explanation = str(meta.get("explanation") or meta.get("description") or "").strip()
    steps = meta.get("steps") or []
    credit = str(meta.get("credit") or meta.get("source") or "").strip()
    hashtags = normalize_hashtags(meta.get("hashtags") or meta.get("tags"))

    lines: list[str] = []
    if headline:
        lines.append(headline)
    if explanation:
        lines.append("")
        lines.append(explanation)
    if isinstance(steps, list) and steps:
        lines.append("")
        lines.append("Steps:")
        for idx, step in enumerate(steps, 1):
            step_text = str(step).strip()
            if step_text:
                lines.append(f"{idx}. {step_text}")
    if credit:
        lines.append("")
        lines.append(f"Credit: {credit}")
    if hashtags:
        lines.append("")
        lines.append(" ".join(hashtags[:20]))
    return "\n".join(lines).strip()


def make_app_token(app_id: str | None = None, app_secret: str | None = None) -> str | None:
    app_id = app_id or clean_env("APP_ID2") or clean_env("APP_ID_") or clean_env("APP_ID")
    app_secret = app_secret or clean_env("APP_SECRET2") or clean_env("APP_SECRET_") or clean_env("APP_SECRET")
    if not app_id or not app_secret:
        return None
    return f"{app_id}|{app_secret}"


def resolve_facebook_app_id() -> str | None:
    logger.info("APP_ID2=%r APP_ID_=%r", os.getenv("APP_ID2"), os.getenv("APP_ID_"))

    for env_name in ("APP_ID2", "APP_ID", "APP_ID_"):
        value = clean_env(env_name)
        if value:
            logger.info("Using %s=%s", env_name, value)
            return value

    logger.warning("No Facebook App ID found in environment.")
    return None


def resolve_facebook_upload_user_token() -> str | None:
    for name in (
        "FB_USER_ACCESS_TOKEN",
        "LONG_USER_TOKEN",
        "USER_ACCESS_TOKEN",
        "IG_ACCESS_TOKEN2",
        "IG_ACCESS_TOKEN_",
        "IG_ACCESS_TOKEN",
    ):
        value = clean_env(name)
        if value:
            return value
    return None


def debug_access_token(token: str, app_token: str) -> dict[str, Any]:
    if not token or not app_token:
        return {}
    r = session.get(
        f"{GRAPH_API_BASE_NO_VERSION}/debug_token",
        params={"input_token": token, "access_token": app_token},
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("data", {})


def token_is_expired(debug_data: dict[str, Any]) -> bool:
    if not debug_data:
        return False
    if not debug_data.get("is_valid", True):
        return True
    expires_at = debug_data.get("expires_at")
    if not expires_at:
        return False
    try:
        return int(expires_at) <= int(datetime.now(timezone.utc).timestamp())
    except Exception:
        return False


def open_json_in_editor(json_path: Path) -> None:
    editor = os.getenv("EDITOR", "").strip()
    if editor:
        cmd = editor.split() + [str(json_path)]
    elif os.name == "nt":
        cmd = ["notepad.exe", str(json_path)]
    elif shutil.which("nano"):
        cmd = ["nano", str(json_path)]
    else:
        cmd = ["vi", str(json_path)]
    logger.info("Opening metadata editor: %s", " ".join(cmd))
    subprocess.run(cmd, check=True)


def maybe_edit_metadata(json_path: Path, auto_prompt: bool = True) -> dict[str, Any]:
    meta = load_json_metadata(json_path)
    if not auto_prompt or not sys.stdin.isatty():
        return meta
    print(f"\nMetadata file: {json_path}")
    print("Press:")
    print("  e = edit metadata now")
    print("  p = proceed without editing")
    print("  q = quit")
    choice = input("> ").strip().lower()
    if choice in {"q", "quit"}:
        raise SystemExit("Cancelled by user.")
    if choice in {"e", "edit", "y", "yes"}:
        open_json_in_editor(json_path)
        meta = load_json_metadata(json_path)
    return meta


def run_cmd(cmd: list[str]) -> None:
    logger.debug("Running command: %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )


def ensure_ffmpeg() -> str:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg was not found on PATH. Install ffmpeg and make sure it is available.")
    return ffmpeg


def ensure_ffprobe() -> str:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe was not found on PATH. It ships with ffmpeg -- make sure it is available too.")
    return ffprobe


def probe_video_info(video_path: Path) -> tuple[float | None, int | None, int | None]:
    """Probes video duration, width, and height using ffprobe."""
    try:
        ffprobe = ensure_ffprobe()
        proc = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            logger.warning("ffprobe failed for %s: %s", video_path, proc.stderr.strip())
            return None, None, None

        data = json.loads(proc.stdout)
        duration = float(data.get("format", {}).get("duration", 0.0)) or None
        streams = data.get("streams", [])
        width = int(streams[0].get("width")) if streams else None
        height = int(streams[0].get("height")) if streams else None
        return duration, width, height
    except Exception as e:
        logger.warning("Could not probe video info for %s: %s", video_path, e)
        return None, None, None


def probe_video_duration_seconds(video_path: Path) -> float | None:
    duration, _, _ = probe_video_info(video_path)
    return duration


def prepare_story_media_file(video_path: Path, max_seconds: int = INSTAGRAM_STORY_MAX_SECONDS) -> tuple[Path, bool]:
    """
    Checks video parameters and re-encodes it if necessary:
    - Trims to max_seconds.
    - Scales and letterboxes/pads into exact 9:16 aspect ratio (1080x1920).
    - Sets h264, yuv420p, 30fps, aac audio, and +faststart.
    Returns (path_to_use, is_temp_file).
    """
    ffmpeg = ensure_ffmpeg()
    duration, width, height = probe_video_info(video_path)

    needs_trim = duration is not None and duration > max_seconds
    is_exact_story_res = (width == 1080 and height == 1920)
    is_9_16 = (width is not None and height is not None and abs((width / height) - (9 / 16)) < 0.02)

    # If it already fits duration and is perfect 1080x1920 9:16, return original
    if not needs_trim and is_exact_story_res and is_9_16:
        logger.info("Story media %s meets all duration and 9:16 (1080x1920) specs.", video_path.name)
        return video_path, False

    story_dir = video_path.parent / "story_formatted"
    story_dir.mkdir(parents=True, exist_ok=True)
    output_path = story_dir / f"{video_path.stem}_story_9x16_{max_seconds}s.mp4"

    logger.info(
        "Formatting Story media %s (duration=%.1fs, res=%sx%s) -> 1080x1920 (9:16) max %ss...",
        video_path.name, duration or 0.0, width, height, max_seconds,
    )

    # Scale to fit inside 1080x1920 while preserving aspect ratio, then pad remaining space with black
    filter_complex = "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1"

    cmd = [
        ffmpeg, "-y",
        "-i", str(video_path),
        "-t", str(max_seconds),
        "-vf", filter_complex,
        "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
        "-r", "30",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(output_path),
    ]

    run_cmd(cmd)
    return output_path, True


def resolve_instagram_story_video_url(local_path: Path, existing_public_url: str | None = None) -> tuple[str, str | None]:
    formatted_path, is_temp = prepare_story_media_file(local_path, INSTAGRAM_STORY_MAX_SECONDS)
    
    # If file was re-encoded for stories, upload the formatted version
    if is_temp:
        try:
            story_url, public_id = upload_video_to_cloudinary_with_fallback(formatted_path)
            return story_url, public_id
        finally:
            delete_local_file(formatted_path)

    if existing_public_url:
        return existing_public_url, None

    story_url, public_id = upload_video_to_cloudinary_with_fallback(local_path)
    return story_url, public_id


def poll_facebook_video_processing(
    video_id: str,
    page_access_token: str,
    timeout_sec: int | None = None,
    poll_interval: int = 5,
) -> None:
    timeout_sec = int(timeout_sec or FACEBOOK_PROCESS_TIMEOUT)
    logger.info("Facebook video upload accepted. Waiting for processing of video %s...", video_id)

    READY_STATES = {"ready", "published", "complete", "completed"}
    FAILURE_STATES = {"error", "failed", "expired"}
    status_url = f"{GRAPH_API_BASE}/{video_id}"
    start_time = time.time()
    last_key: tuple[str, str, str] | None = None
    last_logged_at = 0.0

    while time.time() - start_time < timeout_sec:
        # Only network hiccups are retried here. Real failures must propagate
        # (previously they were swallowed and polled until the timeout).
        try:
            status_resp = session.get(
                status_url,
                params={"fields": "status", "access_token": page_access_token},
                timeout=60,
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(
                "Temporary network error while polling Facebook video processing: %s", redact_secrets(exc)
            )
            time.sleep(poll_interval)
            continue

        try:
            status_json = status_resp.json()
        except Exception:
            status_json = {"raw": status_resp.text}

        if status_resp.status_code >= 400:
            err = status_json.get("error", {}) if isinstance(status_json, dict) else {}
            if err.get("is_transient", False):
                logger.warning("Transient Facebook status error (code=%s). Retrying in %ss...", err.get("code"), poll_interval)
                time.sleep(poll_interval)
                continue

            raise RuntimeError(
                f"Facebook status check failed: {err.get('type')} "
                f"(code={err.get('code')}, subcode={err.get('error_subcode')}) - {err.get('message')}"
            )

        status_obj = status_json.get("status", {}) if isinstance(status_json, dict) else {}
        video_status = str(status_obj.get("video_status") or "").strip().lower()

        processing_phase = status_obj.get("processing_phase", {})
        proc_status = (
            processing_phase.get("status", "").lower()
            if isinstance(processing_phase, dict)
            else str(processing_phase).lower()
        )

        publishing_phase = status_obj.get("publishing_phase", {})
        pub_status = (
            publishing_phase.get("status", "").lower()
            if isinstance(publishing_phase, dict)
            else str(publishing_phase).lower()
        )

        # Log on change, otherwise at most every 30s (was: every 5s, thousands of lines).
        key = (video_status, proc_status, pub_status)
        now = time.time()
        if key != last_key or now - last_logged_at >= 30:
            logger.info(
                "Facebook video %s status: video_status=%s, proc=%s, pub=%s (%ds elapsed)",
                video_id, video_status, proc_status, pub_status, int(now - start_time),
            )
            last_key, last_logged_at = key, now

        if video_status in READY_STATES or (proc_status == "complete" and pub_status in {"complete", ""}):
            logger.info("Facebook video processing completed (%s).", video_status or "complete")
            return

        if video_status in FAILURE_STATES or proc_status == "error" or pub_status == "error":
            # Retryable subclass -> post_to_facebook_video re-encodes a smaller copy right away.
            raise FacebookVideoProcessingFailed(f"Facebook video processing failed: {status_json}")

        time.sleep(poll_interval)

    raise TimeoutError(f"Facebook video {video_id} was not ready after {timeout_sec} seconds.")


def upload_video_to_cloudinary(video_path: Path) -> tuple[str, str]:
    chunk_size = int(clean_env("CLOUDINARY_CHUNK_SIZE", str(20 * 1024 * 1024)))  # default 20 MB chunks
    last_exc: Exception | None = None
    max_attempts = 5

    for attempt in range(1, max_attempts + 1):
        try:
            logger.info("Uploading video to Cloudinary (attempt %d/%d): %s", attempt, max_attempts, video_path)
            result = cloudinary.uploader.upload_large(
                str(video_path),
                resource_type="video",
                chunk_size=chunk_size,
            )

            video_url = result.get("secure_url")
            public_id = result.get("public_id")
            if not video_url or not public_id:
                raise RuntimeError(f"Cloudinary upload failed: {result}")

            logger.info("Cloudinary upload successful: %s", video_url)
            return video_url, public_id

        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            transient = any(
                term in msg
                for term in [
                    "502", "bad gateway", "error parsing server response", "temporary",
                    "timeout", "remotedisconnected", "connection aborted", "connection reset",
                    "nameresolutionerror", "getaddrinfo failed", "max retries exceeded",
                    "ssleoferror", "eof occurred", "ssl", "broken pipe", "protocol error",
                    "10054", "10053",   # WinError connection reset / aborted
                ]
            )
            if transient and attempt < max_attempts:
                wait = min(15 * attempt, 90)   # 15s, 30s, 45s, 60s … capped at 90s
                logger.warning(
                    "Cloudinary transient error on attempt %d/%d: %s. Retrying in %ss...",
                    attempt, max_attempts, exc, wait,
                )
                time.sleep(wait)
                continue
            raise

    raise last_exc if last_exc else RuntimeError("Cloudinary upload failed.")


def compress_video_for_cloudinary(source_path: Path, output_path: Path, crf: int) -> Path:
    ffmpeg = ensure_ffmpeg()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-i", str(source_path),
        "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0",
        "-c:v", "libx264", "-preset", CLOUDINARY_PRESET, "-crf", str(crf),
        "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", CLOUDINARY_AUDIO_BITRATE, "-movflags", "+faststart",
        str(output_path),
    ]
    run_cmd(cmd)
    return output_path


def cloudinary_crf_candidates() -> list[int]:
    start = max(18, min(CLOUDINARY_CRF_START, 30))
    return list(range(start, 31, 2))


def create_cloudinary_compatible_copy(video_path: Path) -> Path:
    size_bytes = video_path.stat().st_size
    if size_bytes <= CLOUDINARY_MAX_UPLOAD_BYTES:
        return video_path
    CLOUDINARY_COMPRESSED_DIR.mkdir(parents=True, exist_ok=True)
    last_output: Path | None = None
    for crf in cloudinary_crf_candidates():
        output_path = CLOUDINARY_COMPRESSED_DIR / f"{video_path.stem}_cloudinary_crf{crf}.mp4"

        # Reuse a compressed copy left over from a previous failed upload run —
        # avoids spending another hour in FFmpeg if the file is already small enough.
        if output_path.exists() and output_path.stat().st_size <= CLOUDINARY_MAX_UPLOAD_BYTES:
            logger.info(
                "Reusing existing compressed copy from previous run: %s (%.2f MB)",
                output_path.name, output_path.stat().st_size / (1024 * 1024),
            )
            return output_path

        if output_path.exists():
            try:
                output_path.unlink()
            except Exception:
                pass
        logger.info("Compressing for Cloudinary using CRF %s (source size %.2f MB)...", crf, size_bytes / (1024 * 1024))
        compress_video_for_cloudinary(video_path, output_path, crf=crf)
        last_output = output_path
        if output_path.stat().st_size <= CLOUDINARY_MAX_UPLOAD_BYTES:
            logger.info("Cloudinary copy ready: %s (%.2f MB)", output_path.name, output_path.stat().st_size / (1024 * 1024))
            return output_path
        logger.info("Compressed file still too large for Cloudinary: %.2f MB", output_path.stat().st_size / (1024 * 1024))
        try:
            output_path.unlink()
        except Exception:
            pass
    if last_output and last_output.exists():
        try:
            last_output.unlink()
        except Exception:
            pass
    raise RuntimeError(
        f"Unable to compress {video_path.name} below Cloudinary's limit of {CLOUDINARY_MAX_UPLOAD_BYTES / (1024 * 1024):.0f} MB."
    )


def upload_video_to_cloudinary_with_fallback(video_path: Path) -> tuple[str, str]:
    temp_copy: Path | None = None
    source_path = video_path
    try:
        if video_path.stat().st_size > CLOUDINARY_MAX_UPLOAD_BYTES:
            source_path = create_cloudinary_compatible_copy(video_path)
            temp_copy = source_path
        try:
            result = upload_video_to_cloudinary(source_path)
            # Only delete the compressed temp copy after a confirmed successful upload.
            if temp_copy and temp_copy.exists() and temp_copy != video_path:
                delete_local_file(temp_copy)
            return result
        except Exception as e:
            if "file size too large" not in str(e).lower():
                # Keep the temp copy on failure — the next run can reuse it and
                # skip the expensive FFmpeg re-compression step.
                logger.info(
                    "Cloudinary upload failed. Keeping compressed copy for next run: %s",
                    temp_copy or source_path,
                )
                raise
            source_path = create_cloudinary_compatible_copy(video_path)
            temp_copy = source_path
            result = upload_video_to_cloudinary(source_path)
            if temp_copy and temp_copy.exists() and temp_copy != video_path:
                delete_local_file(temp_copy)
            return result
    except Exception:
        # Do NOT delete temp_copy here — preserve it for the next run.
        raise


def delete_cloudinary_video(public_id: str) -> None:
    if not public_id:
        return
    try:
        logger.info("Deleting Cloudinary video: %s", public_id)
        result = cloudinary.uploader.destroy(public_id, resource_type="video", invalidate=True)
        logger.debug("Cloudinary delete response: %s", result)
    except Exception as e:
        logger.warning("Cloudinary delete failed for %s: %s", public_id, e)


def load_pending_cloudinary_public_ids() -> list[str]:
    if not CLOUDINARY_PENDING_DELETE_FILE.exists():
        return []
    try:
        with open(CLOUDINARY_PENDING_DELETE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            ids = data.get("public_ids") or []
            if isinstance(ids, list):
                return [str(pid).strip() for pid in ids if pid]
            pid = data.get("public_id")
            if pid:
                return [str(pid).strip()]
    except Exception as e:
        logger.warning("Could not read pending Cloudinary delete file: %s", e)
    return []


def save_pending_cloudinary_public_id(public_id: str | None) -> None:
    if not public_id:
        return
    try:
        existing_ids = load_pending_cloudinary_public_ids()
        if public_id not in existing_ids:
            existing_ids.append(public_id)
        with open(CLOUDINARY_PENDING_DELETE_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {"public_ids": existing_ids, "saved_at": datetime.now(timezone.utc).isoformat()},
                f,
                indent=2,
                ensure_ascii=False,
            )
    except Exception as e:
        logger.warning("Could not save pending Cloudinary delete file: %s", e)


def clear_pending_cloudinary_public_ids() -> None:
    try:
        if CLOUDINARY_PENDING_DELETE_FILE.exists():
            CLOUDINARY_PENDING_DELETE_FILE.unlink()
    except Exception as e:
        logger.warning("Could not clear pending Cloudinary delete file: %s", e)


def delete_previous_cloudinary_upload_if_any() -> None:
    public_ids = load_pending_cloudinary_public_ids()
    if not public_ids:
        return
    for public_id in public_ids:
        delete_cloudinary_video(public_id)
    clear_pending_cloudinary_public_ids()


def verify_public_url(url: str) -> bool:
    try:
        logger.info("Verifying public URL: %s", url)
        r = session.head(url, allow_redirects=True, timeout=20)
        if r.status_code == 405:
            r = session.get(url, stream=True, allow_redirects=True, timeout=20)
        content_type = r.headers.get("Content-Type", "")
        logger.info("URL status: %s, type: %s", r.status_code, content_type)
        if r.status_code != 200:
            return False
        if "video" not in content_type and "octet-stream" not in content_type:
            logger.warning("URL is not serving a video content-type")
            return False
        return True
    except Exception as e:
        logger.error("URL verification failed: %s", e)
        return False


def delete_local_file(path: Path | None) -> None:
    try:
        if path and path.exists():
            path.unlink()
            logger.info("Deleted local file: %s", path)
    except Exception as e:
        logger.warning("Could not delete local file %s: %s", path, e)


def cleanup_uploaded_artifacts_from_assets(assets: TutorialAssets) -> None:
    if not DELETE_AFTER_SUCCESS:
        return

    delete_local_file(assets.local_mp4)

    if assets.local_json:
        delete_local_file(assets.local_json)

    if assets.local_txt:
        delete_local_file(assets.local_txt)

    delete_local_file(assets.local_mp4.with_suffix(".json"))
    delete_local_file(assets.local_mp4.with_suffix(".txt"))


# ══════════════════════════════════════════════════════════════════════════════
# Poster state (per-platform idempotency + resumable Instagram containers)
# ══════════════════════════════════════════════════════════════════════════════

def _state_key(video_path: Path) -> str:
    """Stable key for a source video. Name + size so a re-render with the same name is a new entry."""
    try:
        size = video_path.stat().st_size
    except OSError:
        size = 0
    return f"{video_path.name}|{size}"


def _read_poster_state() -> dict[str, Any]:
    if not POSTER_STATE_FILE.exists():
        return {}
    try:
        with open(POSTER_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning("Could not read poster state file (%s); starting fresh.", e)
        return {}


def _write_poster_state(state: dict[str, Any]) -> None:
    try:
        tmp_path = POSTER_STATE_FILE.with_name(POSTER_STATE_FILE.name + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, POSTER_STATE_FILE)   # atomic on Windows + POSIX
    except Exception as e:
        logger.warning("Could not write poster state file: %s", e)


def get_video_state(key: str) -> dict[str, Any]:
    entry = _read_poster_state().get(key)
    return dict(entry) if isinstance(entry, dict) else {}


def update_video_state(key: str, **fields: Any) -> None:
    """Set fields on a file's state entry. A value of None removes that field."""
    state = _read_poster_state()
    entry = state.get(key) if isinstance(state.get(key), dict) else {}
    for name, value in fields.items():
        if value is None:
            entry.pop(name, None)
        else:
            entry[name] = value
    entry["updated_at"] = datetime.now(timezone.utc).isoformat()
    state[key] = entry
    _write_poster_state(state)


def clear_video_state(key: str) -> None:
    state = _read_poster_state()
    if key in state:
        state.pop(key, None)
        _write_poster_state(state)


def _summarise_failure(res: dict[str, Any]) -> str:
    parts = []
    for name in ("instagram", "facebook", "instagram_story", "facebook_story"):
        val = res.get(name)
        if isinstance(val, dict) and val.get("error"):
            parts.append(f"{name}: {val['error']}")
    if res.get("error"):
        parts.append(str(res["error"]))
    return truncate("; ".join(parts) or "unknown failure", 500)


def record_video_failure(video_path: Path, res: dict[str, Any]) -> int:
    """Count one more failed run for this file (kept in poster_state.json) and remember why."""
    key = _state_key(video_path)
    fails = int(get_video_state(key).get("fail_count") or 0) + 1
    update_video_state(key, fail_count=fails, last_error=_summarise_failure(res))
    logger.warning("[tutorial] %s has now failed %d run(s) in a row%s.", video_path.name, fails,
                   f" (parked after {POSTER_PARK_AFTER_FAILS})" if POSTER_PARK_AFTER_FAILS else "")
    return fails


def park_video(video_path: Path, reason: str) -> None:
    """Move a repeatedly failing tutorial (and its sidecars) out of the queue so the next ones can post.

    Nothing is deleted. Move the files back into Yt_Outputs to try again; the failure counter is reset.
    """
    POSTER_PARK_DIR.mkdir(parents=True, exist_ok=True)
    for src in (video_path, video_path.with_suffix(".json"), video_path.with_suffix(".txt")):
        if not src.exists():
            continue
        dest = POSTER_PARK_DIR / src.name
        if dest.exists():
            dest = POSTER_PARK_DIR / f"{src.stem}_{int(time.time())}{src.suffix}"
        try:
            shutil.move(str(src), str(dest))
        except Exception as exc:
            logger.warning("Could not move %s to %s: %s", src, dest, exc)
    note = POSTER_PARK_DIR / f"{video_path.stem}.parked.txt"
    try:
        note.write_text(f"Parked {datetime.now(timezone.utc).isoformat()}\n{reason}\n", encoding="utf-8")
    except Exception:
        pass
    update_video_state(_state_key(video_path), fail_count=None)
    logger.error("[tutorial] PARKED %s in %s after repeated failures: %s", video_path.name, POSTER_PARK_DIR, reason)


def _fresh_ig_pending_id(entry: dict[str, Any]) -> str | None:
    pending = entry.get("ig_pending") if isinstance(entry, dict) else None
    if not isinstance(pending, dict):
        return None
    creation_id = pending.get("creation_id")
    try:
        created_at = float(pending.get("created_at") or 0)
    except (TypeError, ValueError):
        created_at = 0.0
    # IG containers expire after 24h; stay well inside that.
    if not creation_id or (time.time() - created_at) > IG_CONTAINER_RESUME_MAX_AGE_SECONDS:
        return None
    return str(creation_id)


def has_pending_ig_containers() -> bool:
    return any(_fresh_ig_pending_id(entry) for entry in _read_poster_state().values())


# ══════════════════════════════════════════════════════════════════════════════
# Social rendition (one Meta-friendly copy shared by Instagram + Facebook)
# ══════════════════════════════════════════════════════════════════════════════

def probe_video_details(video_path: Path) -> dict[str, Any]:
    """width/height/fps/codec/duration via ffprobe. Missing values are None."""
    info: dict[str, Any] = {"duration": None, "width": None, "height": None, "fps": None, "codec": None}
    try:
        proc = subprocess.run(
            [
                ensure_ffprobe(), "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,avg_frame_rate,codec_name:format=duration",
                "-of", "json", str(video_path),
            ],
            capture_output=True, text=True,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return info
        data = json.loads(proc.stdout)
        streams = data.get("streams") or [{}]
        stream = streams[0]
        info["width"] = int(stream["width"]) if stream.get("width") else None
        info["height"] = int(stream["height"]) if stream.get("height") else None
        info["codec"] = stream.get("codec_name")
        info["duration"] = float(data.get("format", {}).get("duration") or 0) or None
        num, _, den = str(stream.get("avg_frame_rate") or "0/0").partition("/")
        if float(den or 0):
            info["fps"] = float(num) / float(den)
    except Exception as e:
        logger.warning("Could not probe video details for %s: %s", video_path, e)
    return info


def social_rendition_path_for(video_path: Path) -> Path:
    return SOCIAL_RENDITION_DIR / f"{video_path.stem}_social_1080x1920.mp4"


def build_social_rendition(video_path: Path) -> Path:
    """
    Return a copy of the video that Instagram/Facebook process quickly and reliably:
    fits inside 1080x1920 (never upscales), <=30fps, H.264/yuv420p, capped bitrate, +faststart.
    If the source already satisfies all of that it is returned unchanged. A previously built
    rendition is reused when it is newer than the source.
    """
    if not SOCIAL_RENDITION_ENABLED:
        return video_path

    details = probe_video_details(video_path)
    width, height, fps, codec = details["width"], details["height"], details["fps"], details["codec"]
    too_big = bool(width and height and (width > SOCIAL_MAX_WIDTH or height > SOCIAL_MAX_HEIGHT))
    too_fast = bool(fps and fps > SOCIAL_MAX_FPS)
    wrong_codec = bool(codec and codec != "h264")
    too_heavy = video_path.stat().st_size > CLOUDINARY_MAX_UPLOAD_BYTES

    if not (too_big or too_fast or wrong_codec or too_heavy):
        logger.info("Source already social-friendly (%sx%s, %s fps, %s); no rendition needed.", width, height, fps and round(fps, 1), codec)
        return video_path

    SOCIAL_RENDITION_DIR.mkdir(parents=True, exist_ok=True)
    out_path = social_rendition_path_for(video_path)
    if (
        out_path.exists()
        and out_path.stat().st_size > 1024 * 1024
        and out_path.stat().st_mtime >= video_path.stat().st_mtime
    ):
        logger.info("Reusing existing social rendition: %s (%.2f MB)", out_path.name, out_path.stat().st_size / (1024 * 1024))
        return out_path

    tmp_path = out_path.with_name(out_path.stem + ".part.mp4")
    delete_local_file(tmp_path)
    logger.info(
        "Building social rendition for %s (%sx%s, %s fps, %.1f MB) -> fit within %dx%d, CRF %s, maxrate %s...",
        video_path.name, width, height, fps and round(fps, 1), video_path.stat().st_size / (1024 * 1024),
        SOCIAL_MAX_WIDTH, SOCIAL_MAX_HEIGHT, SOCIAL_RENDITION_CRF, SOCIAL_RENDITION_MAXRATE,
    )

    # Fit inside min(1080, iw) x min(1920, ih): shrinks big sources, never upscales small ones.
    vf = (
        f"scale=w='min({SOCIAL_MAX_WIDTH},iw)':h='min({SOCIAL_MAX_HEIGHT},ih)'"
        ":force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"
    )
    cmd = [
        ensure_ffmpeg(), "-y", "-i", str(video_path),
        "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0",
        "-vf", vf,
    ]
    if too_fast:
        cmd += ["-r", "30"]
    cmd += [
        "-c:v", "libx264", "-preset", SOCIAL_RENDITION_PRESET, "-crf", SOCIAL_RENDITION_CRF,
        "-maxrate", SOCIAL_RENDITION_MAXRATE, "-bufsize", SOCIAL_RENDITION_BUFSIZE,
        "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        str(tmp_path),
    ]
    try:
        run_cmd(cmd)
        os.replace(tmp_path, out_path)
    except Exception:
        delete_local_file(tmp_path)
        raise
    logger.info("Social rendition ready: %s (%.2f MB)", out_path.name, out_path.stat().st_size / (1024 * 1024))
    return out_path


# ══════════════════════════════════════════════════════════════════════════════
# Instagram containers
# ══════════════════════════════════════════════════════════════════════════════

class InstagramContainerError(RuntimeError):
    def __init__(self, message: str, creation_id: str | None = None):
        super().__init__(message)
        self.creation_id = creation_id


class InstagramContainerTimeout(InstagramContainerError):
    """Still processing when we stopped waiting. The container may well finish later."""


class InstagramContainerFailed(InstagramContainerError):
    """Instagram reported ERROR / EXPIRED for the container. It will never publish."""


class InstagramContainerAlreadyPublished(InstagramContainerError):
    """The container was already published (e.g. a previous run died right after publishing)."""


def ig_container_timeout_for(duration_seconds: float | None) -> int:
    """Seconds to wait for a Reel container: ~2x video length + 5 min, 10-40 min range."""
    if IG_CONTAINER_TIMEOUT_OVERRIDE.isdigit():
        return int(IG_CONTAINER_TIMEOUT_OVERRIDE)
    if not duration_seconds:
        return 600
    return int(min(max(600, duration_seconds * 2 + 300), 2400))


def wait_for_ig_container_ready(
    container_id: str,
    access_token: str,
    timeout_seconds: int = 300,
    poll_seconds: int = 5,
    max_poll_seconds: int = 20,
    label: str = "Instagram",
) -> None:
    started = time.time()
    deadline = started + timeout_seconds
    delay = float(poll_seconds)
    last_payload: dict[str, Any] = {}
    last_code: str | None = None
    last_logged_at = 0.0
    network_errors = 0

    while time.time() < deadline:
        try:
            r = session.get(
                f"{GRAPH_API_BASE}/{container_id}",
                params={"fields": "status_code,status", "access_token": access_token},
                timeout=30,
            )
        except requests.exceptions.RequestException as exc:
            network_errors += 1
            if network_errors > 5:
                raise RuntimeError(
                    f"{label} container status check failed repeatedly: {redact_secrets(exc)}"
                ) from None
            logger.warning("%s container status check hit a network error (%d/5): %s", label, network_errors, redact_secrets(exc))
            time.sleep(delay)
            continue
        network_errors = 0

        if r.status_code >= 400:
            try:
                err = r.json().get("error", {})
            except Exception:
                err = {}
            if err.get("is_transient") or r.status_code >= 500:
                logger.warning("%s container status check transient error %s; retrying.", label, r.status_code)
                time.sleep(delay)
                continue
            # (raise_for_status() would embed the token-bearing URL in the message)
            raise RuntimeError(f"{label} container status check failed: {r.status_code} {redact_secrets(r.text)[:500]}")

        try:
            payload = r.json()
        except ValueError:
            payload = {}
        last_payload = payload if isinstance(payload, dict) else {}
        code = str(last_payload.get("status_code") or "").upper()

        now = time.time()
        if code != last_code or now - last_logged_at >= 60:
            logger.info(
                "%s container %s: %s after %ds (%s)",
                label, container_id, code or "UNKNOWN", int(now - started), last_payload.get("status") or "no detail",
            )
            last_code, last_logged_at = code, now

        if code == "FINISHED":
            return
        if code == "PUBLISHED":
            raise InstagramContainerAlreadyPublished(f"{label} container {container_id} is already published.", container_id)
        if code in {"ERROR", "EXPIRED"}:
            raise InstagramContainerFailed(f"{label} container {container_id} {code}: {last_payload}", container_id)

        time.sleep(delay)
        delay = min(delay * 1.25, max_poll_seconds)

    raise InstagramContainerTimeout(
        f"{label} container {container_id} still not ready after {int(time.time() - started)}s "
        f"(last status: {last_payload})",
        container_id,
    )


def _publish_ig_container(base: str, creation_id: str, access_token: str, label: str, max_attempts: int = 6) -> dict[str, Any]:
    """media_publish, retrying the 'media not ready' race (code 9007 / subcode 2207027)."""
    last_text = ""
    for attempt in range(1, max_attempts + 1):
        r = session.post(
            f"{base}/media_publish",
            data={"creation_id": creation_id, "access_token": access_token},
            timeout=60,
        )
        if r.status_code < 400:
            return r.json()
        last_text = r.text
        lowered = last_text.lower()
        not_ready = "2207027" in last_text or '"code":9007' in last_text or "not ready" in lowered
        if not_ready and attempt < max_attempts:
            wait = min(15 * attempt, 60)
            logger.warning("%s container %s not ready to publish yet (attempt %d/%d); retrying in %ss.", label, creation_id, attempt, max_attempts, wait)
            time.sleep(wait)
            continue
        raise RuntimeError(f"{label} publish failed: {r.status_code} {r.text}")
    raise RuntimeError(f"{label} publish failed: {last_text}")


def post_to_instagram_video(
    video_url: str,
    caption: str,
    ig_user_id: str,
    access_token: str,
    *,
    duration_seconds: float | None = None,
    resume_creation_id: str | None = None,
    on_container_created: Any = None,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """
    Publish a Reel. If resume_creation_id is given, that existing container is waited on and
    published instead of creating a new one (video_url is then not needed).
    on_container_created(creation_id) is called right after a NEW container is created so the
    caller can persist it before the (long) wait begins.
    """
    if not all([ig_user_id, access_token]):
        raise ValueError("Missing IG_USER_ID or IG access token.")
    base = f"{GRAPH_API_BASE}/{ig_user_id}"

    if resume_creation_id:
        creation_id = str(resume_creation_id)
        logger.info("Resuming existing Instagram container %s.", creation_id)
    else:
        if not video_url:
            raise ValueError("A public video URL is required to create a new Instagram container.")
        create_payload = {
            "access_token": access_token,
            "caption": truncate(caption, INSTAGRAM_CAPTION_MAX),
            "media_type": "REELS",
            "video_url": video_url,
        }
        logger.info("Creating Instagram video container...")
        r = session.post(f"{base}/media", data=create_payload, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"IG media container failed: {r.status_code} {r.text}")
        creation_id = r.json().get("id")
        if not creation_id:
            raise RuntimeError(f"No IG creation id returned: {r.text}")
        creation_id = str(creation_id)
        if on_container_created:
            try:
                on_container_created(creation_id)
            except Exception as exc:
                logger.warning("on_container_created callback failed: %s", exc)

    timeout = int(timeout_seconds or ig_container_timeout_for(duration_seconds))
    logger.info("Waiting up to %ds for Instagram container %s to finish processing...", timeout, creation_id)
    try:
        wait_for_ig_container_ready(creation_id, access_token, timeout_seconds=timeout)
    except InstagramContainerAlreadyPublished:
        return {"id": None, "creation_id": creation_id, "already_published": True}

    logger.info("Publishing Instagram video container %s...", creation_id)
    return _publish_ig_container(base, creation_id, access_token, "IG")


def _is_retryable_instagram_story_error(err: Exception) -> bool:
    text = str(err)
    return "2207082" in text or "2207001" in text or "media upload has failed" in text.lower()


def _post_to_instagram_story_once(video_url: str, ig_user_id: str, access_token: str) -> dict[str, Any]:
    if not all([ig_user_id, access_token]):
        raise ValueError("Missing IG_USER_ID or IG access token.")
    base = f"{GRAPH_API_BASE}/{ig_user_id}"
    create_payload = {
        "access_token": access_token,
        "media_type": "STORIES",
        "video_url": video_url,
    }
    logger.info("Creating Instagram story container...")
    r = session.post(f"{base}/media", data=create_payload, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"IG story container failed: {r.status_code} {r.text}")
    creation_id = r.json().get("id")
    if not creation_id:
        raise RuntimeError(f"No IG creation id returned for story: {r.text}")
    wait_for_ig_container_ready(creation_id, access_token, timeout_seconds=300, label="Instagram story")
    logger.info("Publishing Instagram story container %s...", creation_id)
    return _publish_ig_container(base, creation_id, access_token, "IG story")


def post_to_instagram_story(
    video_url: str,
    ig_user_id: str,
    access_token: str,
    max_attempts: int = 3,
    retry_delay_seconds: int = 20,
) -> dict[str, Any]:
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return _post_to_instagram_story_once(video_url, ig_user_id, access_token)
        except Exception as e:
            last_exc = e
            if attempt < max_attempts and _is_retryable_instagram_story_error(e):
                logger.warning(
                    "Instagram story attempt %s/%s failed with a known-transient error; retrying in %ss: %s",
                    attempt, max_attempts, retry_delay_seconds, e,
                )
                time.sleep(retry_delay_seconds)
                continue
            raise
    raise last_exc


class FacebookUploadAuthError(RuntimeError):
    pass


class FacebookUploadPublishRetryableError(RuntimeError):
    pass


class FacebookVideoProcessingFailed(FacebookUploadPublishRetryableError):
    """Facebook accepted the upload but reported a processing/publishing failure."""


def _clean_token(value: str | None) -> str:
    return (value or "").strip()


def _facebook_response_json(resp: Any) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _facebook_response_text(resp: Any) -> str:
    try:
        return getattr(resp, "text", "") or ""
    except Exception:
        return ""


def _facebook_error_payload_from_response(resp: Any) -> dict[str, Any]:
    payload = _facebook_response_json(resp)
    return payload if isinstance(payload, dict) else {}


def _facebook_error_code_from_payload(payload: dict[str, Any]) -> int | None:
    try:
        err = payload.get("error", {})
        code = err.get("code")
        return int(code) if code is not None else None
    except Exception:
        return None


def _facebook_error_text(payload: dict[str, Any], resp_text: str = "") -> str:
    err = payload.get("error", {}) if isinstance(payload, dict) else {}
    parts = [
        str(payload),
        str(err.get("message", "")),
        str(err.get("type", "")),
        str(err.get("error_subcode", "")),
        resp_text,
    ]
    return " ".join(p for p in parts if p).lower()


def _is_facebook_invalid_token_payload(payload: dict[str, Any], resp_text: str = "") -> bool:
    code = _facebook_error_code_from_payload(payload)
    text = _facebook_error_text(payload, resp_text)

    return (
        code == 190
        or "oauthexception" in text
        or "invalid oauth access token" in text
        or ("access token" in text and ("invalid" in text or "expired" in text))
        or "got unexpected null" in text
    )


def _is_facebook_recoverable_publish_error(err: Exception | str) -> bool:
    text = str(err)
    return (
        "There was a problem uploading your video file" in text
        or "Video Wasn't Uploaded" in text
        or '"code":6000' in text
        or '"error_subcode":1363019' in text
        or "1363019" in text
        or "please wait a few minutes and try again" in text.lower()
    )


def _is_facebook_request_too_large_error(resp: Any | None = None, exc: Exception | None = None) -> bool:
    if resp is not None:
        status = getattr(resp, "status_code", getattr(getattr(resp, "resp", None), "status", None))
        if status == 413:
            return True

    text = ""
    if resp is not None:
        text = _facebook_response_text(resp).lower()
    if exc is not None:
        text = f"{text} {str(exc).lower()}"

    return "413" in text or "request entity too large" in text


def _reencode_video_for_facebook_retry(
    mp4_path: Path,
    *,
    crf: int = 24,
    audio_bitrate: str = "96k",
) -> Path:
    mp4_path = Path(mp4_path)
    retry_dir = mp4_path.parent / "facebook_reencoded_retry"
    retry_dir.mkdir(parents=True, exist_ok=True)

    out_path = retry_dir / f"{mp4_path.stem}_fb_retry_crf{crf}.mp4"
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"

    cmd = [
        ffmpeg_bin, "-y", "-i", str(mp4_path),
        "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0",
        "-c:v", "libx264", "-preset", FACEBOOK_RETRY_PRESET, "-crf", str(crf),
        "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p",
        "-vf", "scale=1280:1280:force_original_aspect_ratio=decrease",
        "-c:a", "aac", "-b:a", audio_bitrate, "-movflags", "+faststart",
        str(out_path),
    ]

    logger.info("Re-encoding Facebook retry copy (CRF %s) from %s -> %s", crf, mp4_path.name, out_path.name)

    try:
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Facebook retry re-encode failed for {mp4_path.name}: "
            f"{(exc.stderr or exc.stdout or str(exc))[-2000:]}"
        ) from exc

    return out_path


def _is_facebook_video_processing_error(
    payload: dict[str, Any] | None,
    resp_text: str = "",
) -> bool:
    if not isinstance(payload, dict):
        return False

    error = payload.get("error", {})
    if not isinstance(error, dict):
        return False

    code = error.get("code")
    subcode = error.get("error_subcode")

    return (
        code == 6000
        or subcode == 1363019
        or "Video Wasn't Uploaded" in resp_text
        or "problem uploading your video file" in resp_text.lower()
    )


def facebook_resumable_upload_init(
    app_id: str,
    user_access_token: str,
    file_path: Path,
) -> str:
    app_id = _clean_token(app_id)
    user_access_token = _clean_token(user_access_token)

    if not user_access_token:
        raise FacebookUploadAuthError("Missing Facebook user access token for resumable upload.")

    params = {
        "file_name": file_path.name,
        "file_length": str(file_path.stat().st_size),
        "file_type": "video/mp4",
        "access_token": user_access_token,
    }

    logger.info("Initializing Facebook resumable upload session.")
    r = session.post(f"{GRAPH_API_BASE}/{app_id}/uploads", params=params, timeout=60)

    if r.status_code >= 400:
        payload = _facebook_error_payload_from_response(r)
        resp_text = _facebook_response_text(r)

        if _is_facebook_invalid_token_payload(payload, resp_text):
            raise FacebookUploadAuthError("Facebook resumable init failed because the user access token is invalid or expired.")

        if (
            r.status_code == 413
            or _is_facebook_request_too_large_error(resp=r)
            or _is_facebook_video_processing_error(payload, resp_text)
        ):
            raise FacebookUploadPublishRetryableError(f"Facebook resumable init failed for {file_path.name}.")

        raise RuntimeError(f"Facebook resumable init failed: {r.status_code} {r.text}")

    data = r.json()
    upload_session_id = data.get("id")
    if not upload_session_id:
        raise RuntimeError(f"Facebook resumable init returned no session id: {r.text}")

    upload_session_id = str(upload_session_id)
    if upload_session_id.startswith("upload:"):
        upload_session_id = upload_session_id.split("upload:", 1)[1]

    return upload_session_id


def facebook_resumable_upload_status(
    upload_session_id: str,
    user_access_token: str,
) -> int | None:
    try:
        r = session.get(
            f"{GRAPH_API_BASE}/upload:{upload_session_id}",
            headers={"Authorization": f"OAuth {_clean_token(user_access_token)}"},
            timeout=60,
        )
        if r.status_code >= 400:
            return None
        data = r.json()
        file_offset = data.get("file_offset")
        if file_offset is None:
            return None
        return int(file_offset)
    except Exception:
        return None


def facebook_resumable_upload_chunk(
    upload_session_id: str,
    user_access_token: str,
    file_path: Path,
    file_offset: int,
    chunk: bytes,
) -> dict[str, Any]:
    r = session.post(
        f"{GRAPH_API_BASE}/upload:{upload_session_id}",
        headers={
            "Authorization": f"OAuth {_clean_token(user_access_token)}",
            "file_offset": str(file_offset),
        },
        data=chunk,
        timeout=300,
    )

    if r.status_code >= 400:
        payload = _facebook_error_payload_from_response(r)
        resp_text = _facebook_response_text(r)

        if _is_facebook_invalid_token_payload(payload, resp_text):
            raise FacebookUploadAuthError("Facebook resumable chunk upload failed because the user access token is invalid or expired.")

        if (
            r.status_code == 413
            or _is_facebook_request_too_large_error(resp=r)
            or _is_facebook_video_processing_error(payload, resp_text)
        ):
            raise FacebookUploadPublishRetryableError(f"Facebook resumable chunk upload failed at offset {file_offset}.")

        raise RuntimeError(f"Facebook resumable chunk failed: {r.status_code} {r.text}")

    try:
        return r.json()
    except Exception:
        return {}


def is_facebook_resumable_publish_error(err: Exception | str) -> bool:
    text = str(err)
    if "1363019" in text or "code 6000" in text or "code=6000" in text or "Video Wasn't Uploaded" in text:
        return True
    if "problem uploading your video file" in text.lower():
        return True
    return _is_facebook_recoverable_publish_error(text)


def publish_facebook_video_from_handle(
    page_id: str,
    page_access_token: str,
    caption: str,
    upload_handle: str,
    title: str | None = None,
) -> dict[str, Any]:
    page_id = _clean_token(page_id)
    page_access_token = _clean_token(page_access_token)

    base = f"{GRAPH_VIDEO_API_BASE}/{page_id}/videos"
    data = {
        "access_token": page_access_token,
        "description": truncate(caption, FACEBOOK_POST_MAX),
        "fbuploader_video_file_chunk": upload_handle,
    }
    if title:
        data["title"] = title

    logger.info("Publishing Facebook video from resumable upload handle.")
    r = session.post(base, data=data, timeout=180)
    logger.debug("Facebook resumable publish response: %s %s", r.status_code, r.text[:1000])

    if r.status_code >= 400:
        payload = _facebook_error_payload_from_response(r)
        resp_text = _facebook_response_text(r)

        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        code = error.get("code")
        subcode = error.get("error_subcode")

        if _is_facebook_video_processing_error(payload, resp_text):
            raise FacebookUploadPublishRetryableError(
                f"Facebook video processing failed (code={code}, subcode={subcode})."
            )

        if _is_facebook_invalid_token_payload(payload, resp_text):
            raise FacebookUploadAuthError("Facebook resumable publish failed because the page access token is invalid or expired.")

        if r.status_code == 413 or _is_facebook_request_too_large_error(resp=r):
            raise FacebookUploadPublishRetryableError(f"Facebook resumable publish failed with HTTP 413 for page {page_id}.")

        if _is_facebook_recoverable_publish_error(resp_text) or is_facebook_resumable_publish_error(resp_text):
            raise FacebookUploadPublishRetryableError("Facebook resumable publish failed with a retryable video-processing error.")

        raise RuntimeError(f"Facebook resumable publish failed: {r.status_code} {r.text}")

    result = r.json()
    video_id = result.get("id")
    if video_id:
        poll_facebook_video_processing(str(video_id), page_access_token)

    return result


def upload_facebook_video_direct(
    page_id: str,
    page_access_token: str,
    caption: str,
    mp4_path: Path,
    title: str | None = None,
) -> dict[str, Any]:
    if not all([page_id, page_access_token]):
        raise ValueError("Missing PAGE_ID or PAGE_ACCESS_TOKEN.")

    base = f"{GRAPH_API_BASE}/{page_id}"
    file_size_bytes = mp4_path.stat().st_size
    file_size_mb = file_size_bytes / (1024 * 1024)

    logger.info("Uploading MP4 to Facebook Page.")
    logger.info("Facebook upload file size: %.2f MB", file_size_mb)

    if file_size_bytes >= FACEBOOK_RESUMABLE_THRESHOLD_BYTES:
        raise FacebookUploadPublishRetryableError(
            f"Direct Facebook upload skipped for {mp4_path.name} because it is too large ({file_size_mb:.2f} MB)."
        )

    timeout_seconds = 900 if file_size_bytes >= 100 * 1024 * 1024 else 300

    with open(mp4_path, "rb") as f:
        files = {"source": (mp4_path.name, f, "video/mp4")}
        data = {
            "description": truncate(caption, FACEBOOK_POST_MAX),
            "access_token": page_access_token,
            "published": "true",
        }
        if title:
            data["title"] = title

        r = session.post(
            f"{base}/videos",
            data=data,
            files=files,
            timeout=timeout_seconds,
        )

    logger.debug("Facebook upload response: %s %s", r.status_code, r.text[:1000])

    if r.status_code == 413:
        raise FacebookUploadPublishRetryableError(f"Facebook direct upload failed with HTTP 413 for {mp4_path.name}.")

    if r.status_code >= 400:
        payload = _facebook_error_payload_from_response(r)
        resp_text = _facebook_response_text(r)

        if _is_facebook_invalid_token_payload(payload, resp_text):
            raise FacebookUploadAuthError("Facebook direct upload failed because the page access token is invalid or expired.")

        if _is_facebook_video_processing_error(payload, resp_text):
            raise FacebookUploadPublishRetryableError("Facebook direct upload reached Facebook but the video failed processing.")

        raise RuntimeError(f"Facebook video upload failed: {r.status_code} {r.text}")

    result = r.json()
    video_id = result.get("id")
    if video_id:
        poll_facebook_video_processing(str(video_id), page_access_token)
    return result


def _raise_facebook_http_error(r: Any, what: str) -> None:
    """Turn an HTTP error from the Page video API into the exception types the retry logic understands."""
    payload = _facebook_error_payload_from_response(r)
    resp_text = _facebook_response_text(r)
    if _is_facebook_invalid_token_payload(payload, resp_text):
        raise FacebookUploadAuthError(f"Facebook {what} failed because the page access token is invalid or expired.")
    if (
        r.status_code in (413, 500, 502, 503, 504)
        or _is_facebook_request_too_large_error(resp=r)
        or _is_facebook_video_processing_error(payload, resp_text)
        or _is_facebook_recoverable_publish_error(resp_text)
    ):
        err = payload.get("error", {}) if isinstance(payload, dict) else {}
        raise FacebookUploadPublishRetryableError(
            f"Facebook {what} failed (HTTP {r.status_code}, code={err.get('code')}, subcode={err.get('error_subcode')})."
        )
    raise RuntimeError(f"Facebook {what} failed: {r.status_code} {r.text[:500]}")


def upload_facebook_video_phased(
    page_id: str,
    page_access_token: str,
    caption: str,
    mp4_path: Path,
    title: str | None = None,
) -> dict[str, Any]:
    """Meta's documented chunked upload for Page videos: start -> transfer (as many as asked) -> finish.

    Uses the PAGE token only (no separate app-level upload session), and Facebook tells us which byte
    range to send next, so a dropped chunk is simply asked for again.
    """
    page_id = _clean_token(page_id)
    token = _clean_token(page_access_token)
    total = mp4_path.stat().st_size
    base = f"{GRAPH_VIDEO_API_BASE}/{page_id}/videos"
    logger.info("Uploading Facebook video via the chunked Page upload (%.2f MB).", total / (1024 * 1024))

    r = session.post(base, data={"upload_phase": "start", "file_size": str(total), "access_token": token}, timeout=120)
    if r.status_code >= 400:
        _raise_facebook_http_error(r, "chunked upload start")
    info = r.json()
    session_id = info.get("upload_session_id")
    video_id = info.get("video_id")
    if not session_id:
        raise RuntimeError(f"Facebook chunked upload start returned no session id: {r.text[:300]}")
    start, end = int(info.get("start_offset", 0)), int(info.get("end_offset", 0))

    last_log = 0.0
    with open(mp4_path, "rb") as f:
        while start < end:
            f.seek(start)
            chunk = f.read(end - start)
            if not chunk:
                break
            for attempt in range(1, FACEBOOK_RESUMABLE_MAX_RETRIES + 1):
                try:
                    r = session.post(
                        base,
                        data={"upload_phase": "transfer", "upload_session_id": session_id,
                              "start_offset": str(start), "access_token": token},
                        files={"video_file_chunk": ("chunk.bin", chunk, "application/octet-stream")},
                        timeout=300,
                    )
                    if r.status_code < 400:
                        break
                    if attempt >= FACEBOOK_RESUMABLE_MAX_RETRIES:
                        _raise_facebook_http_error(r, f"chunked upload transfer at byte {start}")
                    logger.warning("Facebook transfer at byte %s got HTTP %s (attempt %s/%s).",
                                   start, r.status_code, attempt, FACEBOOK_RESUMABLE_MAX_RETRIES)
                except (FacebookUploadAuthError, FacebookUploadPublishRetryableError):
                    raise
                except Exception as exc:
                    if attempt >= FACEBOOK_RESUMABLE_MAX_RETRIES:
                        raise FacebookUploadPublishRetryableError(
                            f"Facebook chunk at byte {start} failed after {attempt} attempts: {exc}") from exc
                    logger.warning("Facebook transfer at byte %s failed (attempt %s): %s", start, attempt, exc)
                time.sleep(min(5 * attempt, 20))
            step = r.json()
            start, end = int(step.get("start_offset", end)), int(step.get("end_offset", end))
            if time.time() - last_log > 30:
                logger.info("  Facebook upload: %.0f%%", 100.0 * min(start, total) / max(total, 1))
                last_log = time.time()

    data = {"upload_phase": "finish", "upload_session_id": session_id, "access_token": token,
            "description": truncate(caption, FACEBOOK_POST_MAX)}
    if title:
        data["title"] = title
    logger.info("Publishing Facebook video (chunked upload finish).")
    r = session.post(base, data=data, timeout=180)
    logger.debug("Facebook chunked finish response: %s %s", r.status_code, r.text[:1000])
    if r.status_code >= 400:
        _raise_facebook_http_error(r, "chunked upload finish")
    out = r.json() if r.text else {}
    if out.get("success") is False:
        raise FacebookUploadPublishRetryableError("Facebook chunked upload finish reported success=false.")
    if video_id:
        poll_facebook_video_processing(str(video_id), token)
    return {"id": video_id, **out}


def post_facebook_video_from_url(
    page_id: str,
    page_access_token: str,
    caption: str,
    video_url: str,
    title: str | None = None,
) -> dict[str, Any]:
    """Let Facebook download the video itself from a public URL (no slow upload from this PC)."""
    token = _clean_token(page_access_token)
    data = {"file_url": video_url, "description": truncate(caption, FACEBOOK_POST_MAX),
            "access_token": token, "published": "true"}
    if title:
        data["title"] = title
    logger.info("Posting video URL to the Facebook Page (Facebook fetches it).")
    r = session.post(f"{GRAPH_VIDEO_API_BASE}/{_clean_token(page_id)}/videos", data=data, timeout=180)
    logger.debug("Facebook URL upload response: %s %s", r.status_code, r.text[:1000])
    if r.status_code >= 400:
        _raise_facebook_http_error(r, "video URL post")
    res = r.json()
    if res.get("id"):
        poll_facebook_video_processing(str(res["id"]), token)
    return res


def upload_facebook_video_resumable(
    page_id: str,
    page_access_token: str,
    caption: str,
    mp4_path: Path,
    title: str | None = None,
    user_access_token: str | None = None,
    _retry_on_publish_error: bool = True,
) -> dict[str, Any]:
    app_id = resolve_facebook_app_id()
    token = user_access_token or resolve_facebook_upload_user_token()
    if not token:
        raise FacebookUploadAuthError("Missing Facebook user access token for resumable upload.")
    user_access_token = _clean_token(token)
    page_access_token = _clean_token(page_access_token)

    if not app_id:
        raise RuntimeError("Cannot execute resumable upload: missing Facebook APP_ID.")

    upload_session_id = facebook_resumable_upload_init(app_id, user_access_token, mp4_path)

    total_size = mp4_path.stat().st_size
    offset = 0
    handle: str | None = None

    logger.info("Uploading Facebook video via resumable upload (%s MB).", round(total_size / (1024 * 1024), 2))

    with open(mp4_path, "rb") as f:
        while offset < total_size:
            f.seek(offset)
            chunk = f.read(FACEBOOK_RESUMABLE_CHUNK_BYTES)
            if not chunk:
                break

            succeeded = False

            for attempt in range(1, FACEBOOK_RESUMABLE_MAX_RETRIES + 1):
                try:
                    resp = facebook_resumable_upload_chunk(
                        upload_session_id=upload_session_id,
                        user_access_token=user_access_token,
                        file_path=mp4_path,
                        file_offset=offset,
                        chunk=chunk,
                    )

                    if resp.get("h"):
                        handle = str(resp["h"])
                        offset = total_size
                        succeeded = True
                        break

                    returned_offset = resp.get("file_offset")
                    if returned_offset is not None:
                        new_offset = int(returned_offset)
                        if new_offset > offset:
                            offset = new_offset
                        else:
                            offset += len(chunk)
                    else:
                        offset += len(chunk)

                    succeeded = True
                    break

                except FacebookUploadAuthError:
                    raise

                except FacebookUploadPublishRetryableError:
                    raise

                except Exception as e:
                    logger.warning("Facebook resumable chunk upload failed at offset %s (attempt %s/%s): %s", offset, attempt, FACEBOOK_RESUMABLE_MAX_RETRIES, e)

                    status_offset = facebook_resumable_upload_status(upload_session_id, user_access_token)
                    if status_offset is not None and status_offset > offset:
                        offset = status_offset
                        succeeded = True
                        break

                    if attempt >= FACEBOOK_RESUMABLE_MAX_RETRIES:
                        raise

                    time.sleep(min(5 * attempt, 20))

            if handle:
                break

            if not succeeded:
                continue

    if not handle:
        status_offset = facebook_resumable_upload_status(upload_session_id, user_access_token)
        if status_offset is not None and status_offset >= total_size:
            raise FacebookUploadPublishRetryableError("Facebook resumable upload completed but no file handle was returned.")
        raise FacebookUploadPublishRetryableError("Facebook resumable upload did not complete successfully.")

    try:
        return publish_facebook_video_from_handle(
            page_id=page_id,
            page_access_token=page_access_token,
            caption=caption,
            upload_handle=handle,
            title=title,
        )
    except FacebookUploadAuthError:
        raise
    except FacebookUploadPublishRetryableError:
        raise
    except Exception as e:
        if _retry_on_publish_error and is_facebook_resumable_publish_error(e):
            raise FacebookUploadPublishRetryableError(str(e))
        raise


def post_to_facebook_video(
    page_id: str,
    page_access_token: str,
    caption: str,
    mp4_path: Path | None = None,
    video_url: str | None = None,
    fallback_link: str | None = None,
    title: str | None = None,
    url_factory: Any = None,
) -> dict[str, Any]:
    if not all([page_id, page_access_token]):
        raise ValueError("Missing PAGE_ID or PAGE_ACCESS_TOKEN.")

    base = f"{GRAPH_API_BASE}/{page_id}"

    if mp4_path and mp4_path.exists():
        mp4_path = Path(mp4_path)

        def _attempt_local_upload(path: Path) -> dict[str, Any]:
            file_size_bytes = path.stat().st_size
            file_size_mb = file_size_bytes / (1024 * 1024)

            logger.info("Uploading MP4 to Facebook Page.")
            logger.info("Facebook upload file size: %.2f MB", file_size_mb)

            # Direct upload refuses files >= FACEBOOK_RESUMABLE_THRESHOLD_BYTES, so route those
            # to resumable up front instead of failing direct -> re-encoding needlessly.
            prefer_resumable = file_size_bytes >= FACEBOOK_RESUMABLE_THRESHOLD_BYTES

            def _try_direct():
                return upload_facebook_video_direct(
                    page_id=page_id,
                    page_access_token=page_access_token,
                    caption=caption,
                    mp4_path=path,
                    title=title,
                )

            def _try_resumable():
                # 1) Meta's documented chunked Page upload, 2) the app-level resumable handle upload.
                try:
                    return upload_facebook_video_phased(
                        page_id=page_id,
                        page_access_token=page_access_token,
                        caption=caption,
                        mp4_path=path,
                        title=title,
                    )
                except FacebookUploadAuthError:
                    raise
                except Exception as phased_exc:
                    logger.warning("Chunked Page upload failed (%s); trying the app-level resumable upload.", phased_exc)
                return upload_facebook_video_resumable(
                    page_id=page_id,
                    page_access_token=page_access_token,
                    caption=caption,
                    mp4_path=path,
                    title=title,
                )

            if prefer_resumable:
                logger.info("Large video detected (%.2f MB). Trying resumable upload first.", file_size_mb)
                try:
                    return _try_resumable()
                except FacebookUploadAuthError:
                    raise
                except FacebookUploadPublishRetryableError:
                    raise
                except Exception as exc:
                    logger.warning("Resumable upload failed. Trying direct upload once: %s", exc)
                    return _try_direct()

            logger.info("Small/medium video detected (%.2f MB). Trying direct upload first.", file_size_mb)

            try:
                return _try_direct()
            except FacebookUploadAuthError:
                raise
            except FacebookUploadPublishRetryableError:
                raise
            except Exception as exc:
                logger.warning("Direct upload failed. Trying resumable upload once: %s", exc)
                return _try_resumable()

        try:
            return _attempt_local_upload(mp4_path)

        except FacebookUploadPublishRetryableError as exc:
            # Before spending minutes re-encoding: let Facebook pull the file from a public Cloudinary URL.
            if video_url or url_factory:
                logger.warning("Facebook local upload failed (%s); asking Facebook to fetch the video from a public URL.", exc)
                try:
                    return post_facebook_video_from_url(
                        page_id, page_access_token, caption, video_url or url_factory(), title=title)
                except FacebookUploadAuthError:
                    raise
                except Exception as url_exc:
                    logger.warning("Facebook URL post failed too (%s); trying a re-encoded copy.", url_exc)
            logger.warning("Facebook post is retryable; re-encoding a smaller copy and retrying once: %s", exc)
            reencoded_path = _reencode_video_for_facebook_retry(mp4_path)

            try:
                return _attempt_local_upload(reencoded_path)
            except FacebookUploadAuthError:
                raise
            except FacebookUploadPublishRetryableError:
                raise
            except Exception as exc2:
                raise FacebookUploadPublishRetryableError(
                    f"Facebook retry with re-encoded copy failed for {mp4_path.name}: {exc2}"
                ) from exc2
            finally:
                delete_local_file(reencoded_path)

    if video_url:
        logger.info("Posting video URL to Facebook Page.")
        r = session.post(
            f"{base}/videos",
            data={
                "file_url": video_url,
                "description": truncate(caption, FACEBOOK_POST_MAX),
                "access_token": page_access_token,
                "published": "true",
            },
            timeout=180,
        )
        logger.debug("Facebook URL upload response: %s %s", r.status_code, r.text[:1000])

        if r.status_code >= 400:
            payload = _facebook_error_payload_from_response(r)
            resp_text = _facebook_response_text(r)
            if _is_facebook_invalid_token_payload(payload, resp_text):
                raise FacebookUploadAuthError("Facebook video URL post failed because the page access token is invalid or expired.")
            if r.status_code == 413 or _is_facebook_request_too_large_error(resp=r) or _is_facebook_video_processing_error(payload, resp_text):
                raise FacebookUploadPublishRetryableError("Facebook video URL post failed with a retryable upload/publish error.")
            raise RuntimeError(f"Facebook video URL post failed: {r.status_code} {r.text}")

        return r.json()

    logger.info("Falling back to Facebook link post.")
    message = truncate(caption, FACEBOOK_POST_MAX)
    r = session.post(
        f"{base}/feed",
        data={
            "message": message,
            "link": fallback_link or "https://www.facebook.com/",
            "access_token": page_access_token,
        },
        timeout=60,
    )
    logger.debug("Facebook feed response: %s %s", r.status_code, r.text[:1000])

    if r.status_code >= 400:
        payload = _facebook_error_payload_from_response(r)
        resp_text = _facebook_response_text(r)
        if _is_facebook_invalid_token_payload(payload, resp_text):
            raise FacebookUploadAuthError("Facebook feed post failed because the page access token is invalid or expired.")
        raise RuntimeError(f"Facebook feed post failed: {r.status_code} {r.text}")

    return r.json()


def post_to_facebook_video_story(
    page_id: str,
    page_access_token: str,
    mp4_path: Path,
) -> dict[str, Any]:
    if not mp4_path.exists():
        raise RuntimeError(f"Video story source not found: {mp4_path}")

    # Ensure Story video is trimmed to <=58s and padded into exact 9:16 (1080x1920) vertical format
    upload_target, is_temp = prepare_story_media_file(mp4_path, INSTAGRAM_STORY_MAX_SECONDS)

    try:
        base = f"{GRAPH_API_BASE}/{page_id}/video_stories"
        page_access_token = _clean_token(page_access_token)

        start_resp = session.post(
            base,
            data={"upload_phase": "start", "access_token": page_access_token},
            timeout=60,
        )
        if start_resp.status_code >= 400:
            raise RuntimeError(f"Facebook video story init failed: {start_resp.status_code} {start_resp.text}")

        start_json = start_resp.json()
        video_id = start_json.get("video_id")
        upload_url = start_json.get("upload_url")
        if not video_id or not upload_url:
            raise RuntimeError(f"Facebook video story init returned no video_id/upload_url: {start_json}")

        file_size = upload_target.stat().st_size
        with open(upload_target, "rb") as f:
            upload_resp = session.post(
                upload_url,
                headers={
                    "Authorization": f"OAuth {page_access_token}",
                    "offset": "0",
                    "file_size": str(file_size),
                },
                data=f,
                timeout=300,
            )
        if upload_resp.status_code >= 400:
            raise RuntimeError(f"Facebook video story upload failed: {upload_resp.status_code} {upload_resp.text}")

        finish_resp = session.post(
            base,
            data={"upload_phase": "finish", "video_id": video_id, "access_token": page_access_token},
            timeout=60,
        )
        if finish_resp.status_code >= 400:
            raise RuntimeError(f"Facebook video story publish failed: {finish_resp.status_code} {finish_resp.text}")

        logger.info("Facebook video story upload finished. Polling for readiness...")
        poll_facebook_video_processing(video_id, page_access_token)

        logger.info("Facebook video story successfully processed and visible.")
        return finish_resp.json()
    finally:
        if is_temp:
            delete_local_file(upload_target)



# ══════════════════════════════════════════════════════════════════════════════
# Binance Story helpers
# ══════════════════════════════════════════════════════════════════════════════

def load_binance_story_state() -> "dict[str, Any]":
    """Return persisted state (last-posted PNG path + mtime)."""
    if not BINANCE_STORY_STATE_FILE.exists():
        return {}
    try:
        with open(BINANCE_STORY_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_binance_story_state(state: "dict[str, Any]") -> None:
    with open(BINANCE_STORY_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def get_latest_binance_png() -> "Path | None":
    """
    Return the most-recently-modified PNG in BINANCE_PNG_FOLDER,
    or None if the folder does not exist or contains no PNGs.
    """
    folder = BINANCE_PNG_FOLDER
    if not folder.exists() or not folder.is_dir():
        logger.warning("Binance PNG folder not found: %s", folder)
        return None
    pngs = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".png"]
    if not pngs:
        logger.info("No PNG files found in Binance folder: %s", folder)
        return None
    return max(pngs, key=lambda p: p.stat().st_mtime)


def is_binance_png_already_posted(png_path: "Path") -> bool:
    """
    True if this exact PNG (same resolved path AND same mtime) was already
    used in a previous Binance Story run. A file replaced at the same name
    but with a newer mtime is treated as fresh content.
    """
    state = load_binance_story_state()
    last_path  = state.get("last_posted_path")
    last_mtime = state.get("last_posted_mtime")
    if not last_path or last_mtime is None:
        return False
    try:
        current_mtime = png_path.stat().st_mtime
        return (
            str(png_path.resolve()) == last_path
            and abs(current_mtime - float(last_mtime)) < 1.0
        )
    except Exception:
        return False


def mark_binance_png_as_posted(png_path: "Path") -> None:
    state = {
        "last_posted_path":  str(png_path.resolve()),
        "last_posted_mtime": png_path.stat().st_mtime,
        "posted_at":         datetime.now(timezone.utc).isoformat(),
        "posted_name":       png_path.name,
    }
    save_binance_story_state(state)
    logger.info("Binance story state updated: %s", png_path.name)


def _pick_binance_music() -> "Path | None":
    """Return a random audio file from BINANCE_MUSIC_DIR, or None."""
    if not BINANCE_MUSIC_DIR.exists():
        return None
    import random
    audio_exts = {".mp3", ".wav", ".aac", ".m4a", ".ogg"}
    tracks = [p for p in BINANCE_MUSIC_DIR.iterdir()
              if p.is_file() and p.suffix.lower() in audio_exts]
    return random.choice(tracks) if tracks else None


def build_binance_story_video(png_path: "Path", output_mp4: "Path") -> "Path":
    """
    Render a 6-second 1080x1920 (9:16) branded story video from a Binance PNG.

    Visual layout
    -------------
    - Background : blurred + darkened version of the PNG fills the full canvas.
    - Foreground : PNG centred with a gentle Ken-Burns zoom.
    - Text block (bottom 22% of frame, semi-transparent dark backdrop):
        Line 1 — bold white  (36 pt, shadow) : BINANCE_BIO_LINK_TEXT
        Line 2 — gold/amber  (28 pt, shadow) : BINANCE_BIO_LINK_URL
        Line 3 — bold white  (30 pt, shadow) : "Link in BIO  v"  (CTA)
    - Audio: random track from BINANCE_MUSIC_DIR (silent if none found).
    """
    ffmpeg = ensure_ffmpeg()
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    fps    = 30
    crf    = "23"
    preset = "medium"
    dur    = 6
    w, h   = 1080, 1920

    music_file = _pick_binance_music()
    if music_file:
        logger.info("Binance story audio: %s", music_file.name)

    # FFmpeg drawtext: forward-slash paths, colon escaped as \:
    font_bold = "C:/Windows/Fonts/arialbd.ttf".replace(":", "\\:")
    font_reg  = "C:/Windows/Fonts/arial.ttf".replace(":", "\\:")

    def _esc(s: str) -> str:
        return s.replace("'", "\\'").replace(":", "\\:")

    box_y = int(h * 0.72)
    box_h = int(h * 0.22)
    t1_y  = int(h * 0.74)
    t2_y  = int(h * 0.82)
    t3_y  = int(h * 0.89)

    link_text = _esc(BINANCE_BIO_LINK_TEXT)
    url_text  = _esc(BINANCE_BIO_LINK_URL)
    cta_text  = "Link in BIO  v"

    filter_complex = (
        # 1. Blurred + darkened background
        f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},boxblur=20:8,"
        f"colorchannelmixer=.3:.3:.3:0:.3:.3:.3:0:.3:.3:.3:0[bg];"
        # 2. Centred foreground with Ken-Burns zoom
        f"[0:v]zoompan=z='min(zoom+0.0008,1.08)':"
        f"d={dur * fps}:s=900x1600:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)',"
        f"scale=900:1600:force_original_aspect_ratio=disable,setsar=1[fg];"
        # 3. Composite
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2[composite];"
        # 4. Semi-transparent backdrop
        f"[composite]drawbox=x=0:y={box_y}:w={w}:h={box_h}:color=0x000000AA:t=fill[boxed];"
        # 5. Title text
        f"[boxed]drawtext=fontfile='{font_bold}':text='{link_text}':"
        f"fontcolor=white:fontsize=36:x=(w-text_w)/2:y={t1_y}:"
        f"shadowcolor=black:shadowx=2:shadowy=2:box=0[t1];"
        # 6. URL text (gold)
        f"[t1]drawtext=fontfile='{font_reg}':text='{url_text}':"
        f"fontcolor=0xFFD700:fontsize=28:x=(w-text_w)/2:y={t2_y}:"
        f"shadowcolor=black:shadowx=1:shadowy=1:box=0[t2];"
        # 7. Bio CTA
        f"[t2]drawtext=fontfile='{font_bold}':text='{cta_text}':"
        f"fontcolor=white:fontsize=30:x=(w-text_w)/2:y={t3_y}:"
        f"shadowcolor=black:shadowx=2:shadowy=2:box=0[out]"
    )

    cmd = [ffmpeg, "-y", "-loop", "1", "-i", str(png_path)]
    if music_file and music_file.exists():
        cmd += ["-stream_loop", "-1", "-i", str(music_file)]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]

    cmd += ["-filter_complex", filter_complex, "-map", "[out]", "-map", "1:a"]
    if music_file and music_file.exists():
        cmd += ["-af", "volume=1.5"]
    cmd += [
        "-t", str(dur), "-r", str(fps),
        "-c:v", "libx264", "-profile:v", "main", "-level", "4.0",
        "-pix_fmt", "yuv420p", "-crf", crf, "-preset", preset,
        "-g", str(fps * 2),
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        "-shortest", "-movflags", "+faststart",
        str(output_mp4),
    ]

    run_cmd(cmd)

    if not output_mp4.exists() or output_mp4.stat().st_size == 0:
        raise RuntimeError(f"Binance story video was not created: {output_mp4}")

    logger.info(
        "Binance story video built: %s (%.1f MB)",
        output_mp4.name, output_mp4.stat().st_size / (1024 * 1024),
    )
    return output_mp4


def post_binance_story(
    ig_user_id: str,
    ig_access_token: str,
    page_id: str,
    page_access_token: str,
) -> "dict[str, Any]":
    """
    Full Binance story pipeline (runs AFTER all Manim stories):
      1. Pick the most-recently-modified PNG from BINANCE_PNG_FOLDER.
      2. Skip if already posted (dedup via binance_story_state.json).
      3. Render a 6-second branded 9:16 video with bio-link overlay + audio.
      4. Upload to Cloudinary → post to Instagram Story.
      5. Post the local MP4 directly to Facebook Story.
      6. Save state so the same PNG is not re-posted next run.

    Returns a result dict with keys:
      instagram_story, facebook_story, skipped (if no new PNG), error.
    """
    result: "dict[str, Any]" = {}

    # 1. Pick PNG
    png_path = get_latest_binance_png()
    if png_path is None:
        logger.info("Binance story skipped: no PNG in %s", BINANCE_PNG_FOLDER)
        result["skipped"] = "no_png_found"
        return result

    if is_binance_png_already_posted(png_path):
        logger.info(
            "Binance story skipped: '%s' already posted. "
            "Add a new PNG to %s to trigger a new story.",
            png_path.name, BINANCE_PNG_FOLDER,
        )
        result["skipped"] = f"already_posted:{png_path.name}"
        return result

    logger.info("Binance story: selected PNG '%s'", png_path.name)

    # 2. Build video
    tmp_dir    = SCRIPT_DIR / "binance_story_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    safe_stem  = re.sub(r"[^A-Za-z0-9._-]+", "_", png_path.stem)[:40]
    output_mp4 = tmp_dir / f"binance_story_{safe_stem}.mp4"

    try:
        build_binance_story_video(png_path, output_mp4)
    except Exception as e:
        logger.exception("Binance story video build failed")
        result["error"] = str(e)
        return result

    ig_ok = False
    fb_ok = False

    # 3. Instagram Story
    try:
        story_url, story_pid = upload_video_to_cloudinary_with_fallback(output_mp4)
        if story_pid:
            save_pending_cloudinary_public_id(story_pid)
        if story_url and verify_public_url(story_url):
            result["instagram_story"] = post_to_instagram_story(
                video_url=story_url,
                ig_user_id=ig_user_id,
                access_token=ig_access_token,
            )
            ig_ok = True
            logger.info("Binance story posted to Instagram Story.")
        else:
            result["instagram_story"] = {"skipped": True, "reason": "cloudinary_url_not_public"}
    except Exception as e:
        logger.exception("Binance IG story failed")
        result["instagram_story"] = {"error": str(e)}

    # 4. Facebook Story (direct upload — no Cloudinary needed)
    try:
        result["facebook_story"] = post_to_facebook_video_story(
            page_id=page_id,
            page_access_token=page_access_token,
            mp4_path=output_mp4,
        )
        fb_ok = True
        logger.info("Binance story posted to Facebook Story.")
    except Exception as e:
        logger.exception("Binance FB story failed")
        result["facebook_story"] = {"error": str(e)}

    # 5. Persist state only if at least one platform succeeded
    if ig_ok or fb_ok:
        mark_binance_png_as_posted(png_path)
    else:
        logger.warning(
            "Binance story failed on all platforms; state NOT updated "
            "so it will be retried on the next run."
        )

    # 6. Clean up temp video
    try:
        if output_mp4.exists():
            output_mp4.unlink()
    except Exception:
        pass

    return result

def post_manim_renders_to_stories(
    ig_user_id: str,
    ig_access_token: str,
    page_id: str,
    page_access_token: str,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []

    for folder in MANIM_STORY_FOLDERS:
        entry: dict[str, Any] = {
            "folder": str(folder),
            "file": None,
            "instagram_story": None,
            "facebook_story": None,
        }

        video_path = find_newest_mp4_in_folder(folder)
        if not video_path:
            entry["skipped"] = True
            entry["reason"] = "no_mp4_found"
            results.append(entry)
            continue

        entry["file"] = str(video_path)
        logger.info("Selected Manim render for Story posting: %s", video_path)

        try:
            story_url, public_id = resolve_instagram_story_video_url(video_path)
            if public_id:
                save_pending_cloudinary_public_id(public_id)
            if not verify_public_url(story_url):
                raise RuntimeError("Cloudinary upload did not produce a verifiable public URL.")
            entry["instagram_story"] = post_to_instagram_story(
                video_url=story_url,
                ig_user_id=ig_user_id,
                access_token=ig_access_token,
            )
            logger.info("Instagram story initiated successfully.")
        except Exception as e:
            logger.exception("Instagram story failed for Manim render %s", video_path)
            entry["instagram_story"] = {"error": str(e)}

        try:
            logger.info("Attempting Facebook story upload and verification for: %s", video_path)
            facebook_result = post_to_facebook_video_story(
                page_id=page_id,
                page_access_token=page_access_token,
                mp4_path=video_path,
            )
            entry["facebook_story"] = facebook_result
            logger.info("Facebook story successfully uploaded and verified as 'ready'.")
        except Exception as e:
            logger.exception("Facebook story failed for Manim render %s", video_path)
            entry["facebook_story"] = {"error": str(e)}

        results.append(entry)

    return results


def prepare_tutorial_assets(
    video_path: Path,
    json_path: Path | None = None,
    txt_path: Path | None = None,
    allow_edit: bool = True,
) -> TutorialAssets:
    if not video_path.exists():
        raise FileNotFoundError(f"Missing tutorial video: {video_path}")

    meta = load_json_metadata(json_path) if json_path else {}
    if json_path and allow_edit and sys.stdin.isatty() and json_path.exists():
        meta = maybe_edit_metadata(json_path, auto_prompt=True)

    txt_caption = load_caption_from_txt(txt_path)

    fallback_title = "PYTHON CODING TUTORIALS"
    fallback_description = (
        "A short-form tutorial video for learning, refreshing and advancing your python coding skills. "
        "Learn Python your way to freedom with practical tutorials."
    )

    if not meta:
        meta = {
            "title": fallback_title,
            "description": fallback_description,
            "caption": txt_caption or fallback_title,
        }

    title = str(meta.get("title") or fallback_title).strip()

    if txt_caption:
        caption = txt_caption
    else:
        caption = build_caption(meta, fallback_title=title)

    if not caption:
        caption = title

    return TutorialAssets(
        title=title,
        caption=caption,
        local_mp4=video_path,
        local_json=json_path,
        local_txt=txt_path,
    )


def _already_posted(previous: Any) -> dict[str, Any]:
    return {"skipped": True, "reason": "already_posted_in_earlier_run", "previous": previous}


def _post_single_video_pipeline(
    assets: TutorialAssets,
    *,
    ig_user_id: str,
    ig_access_token: str,
    page_id: str,
    page_access_token: str,
    pipeline_label: str = "tutorial",
    force: bool = False,
) -> dict[str, Any]:
    """
    Runs the full Cloudinary -> Instagram -> Facebook -> Stories pipeline for one
    set of TutorialAssets.  Returns a result dict that mirrors the structure
    used by main() so callers can merge or nest it as needed.

    Idempotent per platform: results are recorded in poster_state.json, so after a
    partial failure a re-run only retries what is missing (and resumes a pending
    Instagram container instead of re-uploading). force=True ignores that state.
    """
    result: dict[str, Any] = {
        "ok": False,
        "label": pipeline_label,
        "video_file": str(assets.local_mp4),
        "json_file": str(assets.local_json) if assets.local_json else None,
        "txt_file": str(assets.local_txt) if assets.local_txt else None,
        "title": assets.title,
        "caption": assets.caption,
        "instagram": None,
        "facebook": None,
        "instagram_story": None,
        "facebook_story": None,
        "ig_public_video_url": None,
        "cloudinary_public_id": None,
        "rendition_file": None,
        "facebook_retryable": False,
    }

    state_key = _state_key(assets.local_mp4)
    if force:
        clear_video_state(state_key)
    vstate: dict[str, Any] = {} if force else get_video_state(state_key)

    done_before = [k for k in ("instagram", "facebook", "instagram_story", "facebook_story") if vstate.get(k)]
    if done_before:
        logger.info("[%s] Already posted in an earlier run (skipping): %s", pipeline_label, ", ".join(done_before))

    duration = probe_video_details(assets.local_mp4).get("duration")
    if duration and duration > IG_REEL_MAX_SECONDS:
        logger.warning(
            "[%s] Video is %.0fs; Instagram Reels may reject videos longer than ~%ds.",
            pipeline_label, duration, IG_REEL_MAX_SECONDS,
        )

    need_ig = not vstate.get("instagram")
    need_fb = not vstate.get("facebook")
    resume_id = _fresh_ig_pending_id(vstate) if need_ig else None

    # One Meta-friendly copy shared by Instagram (via Cloudinary) and Facebook.
    upload_source = assets.local_mp4
    if (need_ig and not resume_id) or need_fb:
        try:
            upload_source = build_social_rendition(assets.local_mp4)
        except Exception as exc:
            logger.warning("[%s] Could not build social rendition (%s); using the original file.", pipeline_label, exc)
            upload_source = assets.local_mp4
    if upload_source != assets.local_mp4:
        assets.rendition_mp4 = upload_source
        result["rendition_file"] = str(upload_source)

    # ── Instagram video ──────────────────────────────────────────────────────
    ig_ok = not need_ig

    def _remember_container(creation_id: str) -> None:
        update_video_state(
            state_key,
            ig_pending={"creation_id": creation_id, "created_at": time.time(), "video": assets.local_mp4.name},
        )

    def _run_instagram_video() -> dict[str, Any]:
        if resume_id:
            try:
                resp = post_to_instagram_video(
                    "", assets.caption, ig_user_id, ig_access_token,
                    duration_seconds=duration, resume_creation_id=resume_id,
                )
                # Old Cloudinary uploads were intentionally kept while this container was pending.
                delete_previous_cloudinary_upload_if_any()
                return resp
            except InstagramContainerFailed as exc:
                logger.warning("[%s] Pending Instagram container is unusable (%s); creating a new one.", pipeline_label, exc)
                update_video_state(state_key, ig_pending=None)

        public_url, public_id = upload_video_to_cloudinary_with_fallback(upload_source)
        assets.public_mp4_url = public_url
        assets.cloudinary_public_id = public_id
        result["ig_public_video_url"] = public_url
        result["cloudinary_public_id"] = public_id
        save_pending_cloudinary_public_id(public_id)

        if not verify_public_url(public_url):
            raise RuntimeError(f"Uploaded video is not publicly reachable: {public_url}")
        return post_to_instagram_video(
            public_url, assets.caption, ig_user_id, ig_access_token,
            duration_seconds=duration, on_container_created=_remember_container,
        )

    if not need_ig:
        result["instagram"] = _already_posted(vstate.get("instagram"))
    else:
        try:
            result["instagram"] = _run_instagram_video()
            ig_ok = True
            update_video_state(state_key, instagram=result["instagram"], ig_pending=None)
        except InstagramContainerTimeout as e:
            # Keep ig_pending in state: the next run resumes this container instead of starting over.
            logger.error("[%s] Instagram is still processing the Reel. Re-run later to resume: %s", pipeline_label, e)
            result["instagram"] = {"error": redact_secrets(e), "pending_creation_id": e.creation_id, "resumable": True}
        except Exception as e:
            logger.exception("[%s] Instagram post failed", pipeline_label)
            if isinstance(e, InstagramContainerFailed):
                update_video_state(state_key, ig_pending=None)   # dead container: don't resume it
            result["instagram"] = {"error": redact_secrets(e)}

    # ── Facebook video ───────────────────────────────────────────────────────
    def _public_url_for_facebook() -> str:
        """Public Cloudinary copy for Facebook's own fetch (reuses the Instagram upload when there is one)."""
        if assets.public_mp4_url:
            return assets.public_mp4_url
        public_url, public_id = upload_video_to_cloudinary_with_fallback(upload_source)
        assets.public_mp4_url = public_url
        assets.cloudinary_public_id = public_id
        result["ig_public_video_url"] = public_url
        result["cloudinary_public_id"] = public_id
        save_pending_cloudinary_public_id(public_id)
        if not verify_public_url(public_url):
            raise RuntimeError(f"Uploaded video is not publicly reachable: {public_url}")
        return public_url

    fb_ok = not need_fb
    fb_retryable = False
    if not need_fb:
        result["facebook"] = _already_posted(vstate.get("facebook"))
    else:
        try:
            result["facebook"] = post_to_facebook_video(
                page_id=page_id,
                page_access_token=page_access_token,
                caption=assets.caption,
                mp4_path=upload_source,
                video_url=assets.public_mp4_url,
                title=assets.title,
                url_factory=_public_url_for_facebook,
            )
            fb_ok = True
            update_video_state(state_key, facebook=result["facebook"])
        except FacebookUploadPublishRetryableError as e:
            logger.warning("[%s] Facebook post is retryable: %s", pipeline_label, e)
            result["facebook"] = {"error": redact_secrets(e), "retryable": True}
            fb_retryable = True
        except FacebookUploadAuthError as e:
            logger.error("[%s] Facebook auth failed", pipeline_label)
            result["facebook"] = {"error": redact_secrets(e), "retryable": False}
        except Exception as e:
            logger.exception("[%s] Facebook post failed", pipeline_label)
            result["facebook"] = {"error": redact_secrets(e), "retryable": False}

    result["facebook_retryable"] = fb_retryable

    # ── Instagram Story ──────────────────────────────────────────────────────
    if vstate.get("instagram_story"):
        result["instagram_story"] = _already_posted(vstate.get("instagram_story"))
    else:
        try:
            story_url, story_pid = resolve_instagram_story_video_url(
                assets.local_mp4, existing_public_url=assets.public_mp4_url
            )
            if story_pid:
                save_pending_cloudinary_public_id(story_pid)
            if story_url and verify_public_url(story_url):
                result["instagram_story"] = post_to_instagram_story(
                    video_url=story_url,
                    ig_user_id=ig_user_id,
                    access_token=ig_access_token,
                )
                if isinstance(result["instagram_story"], dict) and result["instagram_story"].get("id"):
                    update_video_state(state_key, instagram_story=result["instagram_story"])
            else:
                result["instagram_story"] = {"skipped": True, "reason": "no_public_url_for_instagram_story"}
        except Exception as e:
            logger.exception("[%s] Instagram story failed", pipeline_label)
            result["instagram_story"] = {"error": redact_secrets(e)}

    # ── Facebook Story ───────────────────────────────────────────────────────
    if vstate.get("facebook_story"):
        result["facebook_story"] = _already_posted(vstate.get("facebook_story"))
    else:
        try:
            result["facebook_story"] = post_to_facebook_video_story(
                page_id=page_id,
                page_access_token=page_access_token,
                mp4_path=assets.local_mp4,
            )
            if isinstance(result["facebook_story"], dict) and (
                result["facebook_story"].get("success") or result["facebook_story"].get("post_id")
            ):
                update_video_state(state_key, facebook_story=result["facebook_story"])
        except Exception as e:
            logger.exception("[%s] Facebook story failed", pipeline_label)
            result["facebook_story"] = {"error": redact_secrets(e)}

    # A tutorial counts as posted only when BOTH feed posts are up and neither Story errored. Anything that
    # failed stays in poster_state.json as "missing" and is retried on the next run (finished platforms are
    # skipped). After POSTER_PARK_AFTER_FAILS runs a Story that keeps failing no longer holds the file back.
    def _errored(res: Any) -> bool:
        return isinstance(res, dict) and bool(res.get("error"))

    stories_ok = not (_errored(result["instagram_story"]) or _errored(result["facebook_story"]))
    prior_fails = int(vstate.get("fail_count") or 0)
    story_giveup = bool(POSTER_PARK_AFTER_FAILS) and (prior_fails + 1) >= POSTER_PARK_AFTER_FAILS
    result["stories_ok"] = stories_ok
    result["ok"] = ig_ok and fb_ok and (stories_ok or story_giveup)
    if ig_ok and fb_ok and not stories_ok and story_giveup:
        logger.warning("[%s] A Story keeps failing; finishing the tutorial without it.", pipeline_label)

    if result["ok"]:
        update_video_state(state_key, fail_count=None, last_error=None)
        # Derived temp copies: always safe to drop (also covers one built in an earlier run).
        if assets.rendition_mp4:
            delete_local_file(assets.rendition_mp4)
        stale = social_rendition_path_for(assets.local_mp4)
        delete_local_file(stale)
        delete_local_file(stale.with_name(stale.stem + ".part.mp4"))
        if DELETE_AFTER_SUCCESS:
            cleanup_uploaded_artifacts_from_assets(assets)
            clear_video_state(state_key)
        # With --keep-files the state is kept so a re-run won't repost this file (use --force).

    return result


# ══════════════════════════════════════════════════════════════════════════════
# Instagram carousel posts from exported tutorial PDFs (Yt_Outputs\*.pdf + same-name .txt caption)
# ══════════════════════════════════════════════════════════════════════════════
# tutorial_pdf.py drops "<name>.pdf" and "<name>.txt" (the caption) into Yt_Outputs. Each run posts at most
# CAROUSEL_MAX_PER_RUN of them as ONE Instagram carousel (one image per PDF page), then deletes the PDF, its
# caption/json sidecars, the temporary page images and the Cloudinary copies.
CAROUSEL_MAX_PER_RUN = max(1, int(os.getenv("POSTER_MAX_CAROUSELS_PER_RUN", "1")))
CAROUSEL_SIZE = (1080, 1350)       # 4:5 portrait, inside Instagram's allowed feed aspect range
CAROUSEL_MAX_SLIDES = 10           # Instagram limit per carousel
CAROUSEL_JPEG_QUALITY = int(os.getenv("CAROUSEL_JPEG_QUALITY", "92"))


def discover_carousel_pdfs(folder: Path = WATCH_DIR) -> list[Path]:
    """Exported tutorial PDFs waiting in `folder`, lowest number first (in-progress *.part files never match)."""
    if not folder.exists():
        return []
    pdfs = [p for p in folder.glob("*.pdf") if p.is_file() and CAROUSEL_PDF_NAME_RE.match(p.name)]
    def _pdf_key(p: Path) -> tuple[int, str]:
        m = re.match(r"^(\d+)_", p.name)          # 7_pdf_ready_tutorial.pdf -> 7 (the batch number)
        return (int(m.group(1)) if m else 10**18, p.name.lower())
    pdfs.sort(key=_pdf_key)
    return pdfs


def carousel_pdfs_waiting() -> bool:
    return (not TUTORIAL_ONLY) and bool(discover_carousel_pdfs())


def load_carousel_caption(pdf_path: Path) -> str:
    """Caption exported next to the PDF (.txt first, then .json metadata), else a minimal fallback."""
    caption = load_caption_from_txt(pdf_path.with_suffix(".txt"))
    if caption:
        return caption
    json_path = pdf_path.with_suffix(".json")
    if json_path.exists():
        try:
            built = build_caption(load_json_metadata(json_path), fallback_title=pdf_path.stem.replace("_", " ").title())
            if built:
                return built
        except Exception as exc:
            logger.warning("Could not build a caption from %s: %s", json_path, exc)
    logger.warning("No caption file next to %s; using a minimal fallback caption.", pdf_path.name)
    return pdf_path.stem.replace("_", " ").replace("-", " ").title()


def render_pdf_to_carousel_images(pdf_path: Path, out_dir: Path) -> list[Path]:
    """One JPEG per PDF page, fitted onto a 4:5 canvas. More than 10 pages -> first 9 + the last one."""
    from PIL import Image  # Pillow is already a requirement of tutorial_pdf.py

    out_dir.mkdir(parents=True, exist_ok=True)
    target_w, target_h = CAROUSEL_SIZE
    pages: list["Image.Image"] = []

    try:
        import fitz  # PyMuPDF
        doc = fitz.open(str(pdf_path))
        try:
            for i in range(len(doc)):
                page = doc.load_page(i)
                zoom = max(target_w / max(1.0, page.rect.width), target_h / max(1.0, page.rect.height))
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                pages.append(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
        finally:
            doc.close()
    except ImportError:
        try:
            from pdf2image import convert_from_path
        except ImportError as exc:
            raise RuntimeError("Neither PyMuPDF (pip install pymupdf) nor pdf2image is installed; cannot render the PDF.") from exc
        pages = [pg.convert("RGB") for pg in convert_from_path(str(pdf_path), dpi=200, poppler_path=clean_env("POPPLER_PATH") or None)]

    if not pages:
        raise RuntimeError(f"{pdf_path.name} has no pages.")
    if len(pages) > CAROUSEL_MAX_SLIDES:
        logger.warning("%s has %d pages; Instagram allows %d. Posting the first %d and the last page.",
                       pdf_path.name, len(pages), CAROUSEL_MAX_SLIDES, CAROUSEL_MAX_SLIDES - 1)
        pages = pages[: CAROUSEL_MAX_SLIDES - 1] + [pages[-1]]

    files: list[Path] = []
    for idx, img in enumerate(pages, 1):
        scale = min(target_w / img.width, target_h / img.height)
        resized = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.LANCZOS)
        canvas = Image.new("RGB", (target_w, target_h), img.getpixel((2, 2)))   # pad with the slide's own edge colour
        canvas.paste(resized, ((target_w - resized.width) // 2, (target_h - resized.height) // 2))
        fp = out_dir / f"slide_{idx:02d}.jpg"
        canvas.save(fp, format="JPEG", quality=CAROUSEL_JPEG_QUALITY, optimize=True)
        files.append(fp)
    return files


def upload_image_to_cloudinary(image_path: Path) -> tuple[str, str]:
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            logger.info("Uploading image to Cloudinary (attempt %d/3): %s", attempt, image_path.name)
            res = cloudinary.uploader.upload(str(image_path), resource_type="image")
            url, public_id = res.get("secure_url"), res.get("public_id")
            if not url or not public_id:
                raise RuntimeError(f"Cloudinary image upload failed: {res}")
            return url, public_id
        except Exception as exc:
            last_exc = exc
            if attempt < 3:
                wait = 10 * attempt
                logger.warning("Cloudinary image upload error (%s); retrying in %ss.", exc, wait)
                time.sleep(wait)
    raise last_exc if last_exc else RuntimeError("Cloudinary image upload failed.")


def delete_cloudinary_image(public_id: str) -> None:
    if not public_id:
        return
    try:
        logger.info("Deleting Cloudinary image: %s", public_id)
        cloudinary.uploader.destroy(public_id, resource_type="image", invalidate=True)
    except Exception as exc:
        logger.warning("Cloudinary image delete failed for %s: %s", public_id, exc)


def verify_public_image_url(url: str) -> bool:
    try:
        r = session.head(url, allow_redirects=True, timeout=20)
        if r.status_code == 405:
            r = session.get(url, stream=True, allow_redirects=True, timeout=20)
        ok = r.status_code == 200 and "image" in r.headers.get("Content-Type", "")
        if not ok:
            logger.warning("Image URL not ready: %s (status %s, type %s)", url, r.status_code, r.headers.get("Content-Type"))
        return ok
    except Exception as exc:
        logger.warning("Image URL check failed for %s: %s", url, exc)
        return False


def post_instagram_carousel(image_urls: list[str], caption: str, ig_user_id: str, access_token: str) -> dict[str, Any]:
    """Publish 1 image (plain photo post) or 2-10 images (carousel) to the Instagram feed."""
    if not image_urls:
        raise ValueError("No images to post.")
    base = f"{GRAPH_API_BASE}/{ig_user_id}"
    caption = truncate(caption, INSTAGRAM_CAPTION_MAX)

    if len(image_urls) == 1:
        r = session.post(f"{base}/media", data={"access_token": access_token, "image_url": image_urls[0], "caption": caption}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"IG photo container failed: {r.status_code} {r.text}")
        creation_id = str(r.json().get("id"))
    else:
        child_ids: list[str] = []
        for n, url in enumerate(image_urls, 1):
            r = session.post(f"{base}/media", data={"access_token": access_token, "image_url": url, "is_carousel_item": "true"}, timeout=60)
            if r.status_code >= 400:
                raise RuntimeError(f"IG carousel item {n} failed: {r.status_code} {r.text}")
            child_ids.append(str(r.json().get("id")))
        for n, cid in enumerate(child_ids, 1):
            wait_for_ig_container_ready(cid, access_token, timeout_seconds=180, label=f"IG carousel item {n}")
        r = session.post(
            f"{base}/media",
            data={"access_token": access_token, "media_type": "CAROUSEL", "children": ",".join(child_ids), "caption": caption},
            timeout=60,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"IG carousel container failed: {r.status_code} {r.text}")
        creation_id = str(r.json().get("id"))

    logger.info("Waiting for Instagram carousel container %s...", creation_id)
    wait_for_ig_container_ready(creation_id, access_token, timeout_seconds=300, label="IG carousel")
    logger.info("Publishing Instagram carousel container %s...", creation_id)
    return _publish_ig_container(base, creation_id, access_token, "IG carousel")


# post_to_tiktok_advanced.py posts the same PDF to TikTok (as a slideshow video). Each script writes
# "<stem>.<who>.done" once it has posted; the files are deleted when BOTH have posted, or CAROUSEL_MAX_AGE_DAYS
# after the first one did. CAROUSEL_WAIT_FOR_TIKTOK=0 deletes right after Instagram (old behaviour).
CAROUSEL_WAIT_FOR_TIKTOK = os.getenv("CAROUSEL_WAIT_FOR_TIKTOK", "1").strip() != "0"
CAROUSEL_MAX_AGE_DAYS = float(os.getenv("CAROUSEL_MAX_AGE_DAYS", "3"))


def _carousel_marker(pdf_path: Path, who: str) -> Path:
    return pdf_path.with_name(f"{pdf_path.stem}.{who}.done")


def delete_carousel_files(pdf_path: Path) -> None:
    """Remove the exported PDF, its caption/json sidecars and the posted-markers from Yt_Outputs."""
    for p in (pdf_path, pdf_path.with_suffix(".txt"), pdf_path.with_suffix(".json"),
              _carousel_marker(pdf_path, "ig"), _carousel_marker(pdf_path, "tiktok")):
        delete_local_file(p)


def finalize_carousel(pdf_path: Path) -> bool:
    """Delete the PDF set once Instagram AND TikTok have posted it (or it is old enough). True if deleted."""
    if not _carousel_marker(pdf_path, "ig").exists():
        return False
    try:
        aged = (time.time() - pdf_path.stat().st_mtime) > CAROUSEL_MAX_AGE_DAYS * 86400
    except OSError:
        aged = False
    if _carousel_marker(pdf_path, "tiktok").exists() or not CAROUSEL_WAIT_FOR_TIKTOK or aged:
        if DELETE_AFTER_SUCCESS:
            delete_carousel_files(pdf_path)
            return True
        return False
    logger.info("%s is on Instagram; keeping it until the TikTok run has posted it too.", pdf_path.name)
    return False


def _park_carousel(pdf_path: Path, reason: str) -> None:
    try:
        POSTER_PARK_DIR.mkdir(parents=True, exist_ok=True)
        for p in (pdf_path, pdf_path.with_suffix(".txt"), pdf_path.with_suffix(".json")):
            if p.exists():
                shutil.move(str(p), str(POSTER_PARK_DIR / p.name))
        logger.error("Carousel %s moved to %s after repeated failures: %s", pdf_path.name, POSTER_PARK_DIR, reason)
    except Exception as exc:
        logger.warning("Could not park %s: %s", pdf_path.name, exc)


def post_waiting_carousels(*, ig_user_id: str, ig_access_token: str) -> dict[str, Any]:
    """Post up to CAROUSEL_MAX_PER_RUN exported PDFs from Yt_Outputs as Instagram carousels."""
    import tempfile

    pdfs = discover_carousel_pdfs()
    if not pdfs:
        return {"ok": True, "posted": 0, "reason": "no_pdf_waiting"}
    logger.info("Carousel queue: %d PDF(s) waiting in %s", len(pdfs), WATCH_DIR)

    # Already on Instagram (never post twice): only see whether the PDF set can be deleted yet.
    for waiting in list(pdfs):
        if _carousel_marker(waiting, "ig").exists():
            finalize_carousel(waiting)
            pdfs.remove(waiting)
    if not pdfs:
        return {"ok": True, "posted": 0, "reason": "all_waiting_pdfs_already_on_instagram"}

    attempts: list[dict[str, Any]] = []
    posted = 0
    for pdf in pdfs:
        if posted >= CAROUSEL_MAX_PER_RUN:
            break
        key = _state_key(pdf)
        entry: dict[str, Any] = {"pdf": pdf.name, "ok": False, "parked": False}
        attempts.append(entry)
        state = get_video_state(key)

        public_ids: list[str] = []
        try:
            logger.info("=== Running carousel pipeline: %s ===", pdf.name)
            caption = load_carousel_caption(pdf)
            with tempfile.TemporaryDirectory(prefix="carousel_") as tmp:
                images = render_pdf_to_carousel_images(pdf, Path(tmp))
                logger.info("Rendered %d slide image(s) from %s", len(images), pdf.name)
                urls: list[str] = []
                for img in images:
                    url, pid = upload_image_to_cloudinary(img)
                    public_ids.append(pid)
                    if not verify_public_image_url(url):
                        time.sleep(5)
                    urls.append(url)
                published = post_instagram_carousel(urls, caption, ig_user_id, ig_access_token)
            update_video_state(key, ig_carousel=published)
            _carousel_marker(pdf, "ig").write_text(datetime.now().isoformat(), encoding="utf-8")
            entry.update({"ok": True, "instagram": published, "slides": len(urls), "caption": caption})
            posted += 1
        except Exception as exc:
            logger.exception("[carousel] %s failed", pdf.name)
            entry["error"] = redact_secrets(exc)
            fails = int(state.get("failed_runs", 0)) + 1
            update_video_state(key, failed_runs=fails, last_error=redact_secrets(exc)[:300])
            entry["failed_runs"] = fails
            if POSTER_PARK_AFTER_FAILS and fails >= POSTER_PARK_AFTER_FAILS:
                _park_carousel(pdf, redact_secrets(exc)[:300])
                clear_video_state(key)
                entry["parked"] = True
        finally:
            for pid in public_ids:        # the temporary public copies are not needed any more, success or not
                delete_cloudinary_image(pid)

        if entry["ok"]:
            finalize_carousel(pdf)
            clear_video_state(key)
        elif not entry["parked"]:
            break                          # retry this same PDF on the next run

    failed = bool(attempts) and not attempts[-1]["ok"] and not attempts[-1]["parked"]
    return {"ok": not failed, "posted": posted, "attempts": attempts}


def main(
    video_path: Path | None = None,
    json_path: Path | None = None,
    txt_path: Path | None = None,
    dry_run: bool = False,
    edit_json: bool = True,
    marketing_only: bool = False,
    binance_only: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    if TUTORIAL_ONLY:
        if marketing_only or binance_only:
            raise ValueError("--marketing-only and --binance are switched off in tutorial-only mode (POSTER_TUTORIAL_ONLY=1).")
        if video_path is not None and not TUTORIAL_NAME_RE.match(Path(video_path).name):
            raise ValueError(f"Tutorial-only mode: {Path(video_path).name} is not named NN_tiktok_ready_tutorial.mp4.")
    ig_user_id = clean_env("IG_USER_ID2") or clean_env("IG_USER_ID_")
    page_id = clean_env("PAGE_ID2") or clean_env("PAGE_ID_")
    page_access_token = (
        clean_env("PAGE_ACCESS_TOKEN2")
        or clean_env("PAGE_ACCESS_TOKEN_")
        or clean_env("PAGE_ACCESS_TOKEN")
    )
    ig_access_token = (
        clean_env("IG_ACCESS_TOKEN2")
        or clean_env("IG_ACCESS_TOKEN_")
        or clean_env("IG_ACCESS_TOKEN")
        or page_access_token
    )

    if not ig_user_id:
        raise ValueError("Missing required environment variable: IG_USER_ID2 (or IG_USER_ID)")
    if not page_id:
        raise ValueError("Missing required environment variable: PAGE_ID2 (or PAGE_ID)")
    if not page_access_token:
        raise ValueError("Missing required environment variable: PAGE_ACCESS_TOKEN2 (or PAGE_ACCESS_TOKEN)")

    # ── Resolve tutorial video path ──────────────────────────────────────────
    # In --marketing-only mode we skip the tutorial video entirely.
    tutorial_video_path = None
    tutorial_json_path = None
    tutorial_txt_path = None

    if not marketing_only:
        if video_path is not None:
            tutorial_video_path = Path(video_path).expanduser().resolve()
            tutorial_json_path = Path(json_path).expanduser().resolve() if json_path else (
                tutorial_video_path.with_suffix(".json")
                if tutorial_video_path.with_suffix(".json").exists() else None
            )
            tutorial_txt_path = Path(txt_path).expanduser().resolve() if txt_path else (
                tutorial_video_path.with_suffix(".txt")
                if tutorial_video_path.with_suffix(".txt").exists() else None
            )
        else:
            try:
                tutorial_video_path, tutorial_json_path, tutorial_txt_path = (
                    discover_lowest_numbered_media(WATCH_DIR)
                )
            except FileNotFoundError as exc:
                # An empty queue is normal, not an error. (The workflow used to find this by text-matching
                # the log, and it also matched the harmless "No MP4 files found in MARKETING_DIR" line.)
                if not carousel_pdfs_waiting():
                    logger.info("Nothing to post: %s", exc)
                    return {"ok": True, "nothing_to_post": True, "reason": str(exc)}
                logger.info("No tutorial video waiting, but an exported carousel PDF is: continuing.")

    # ── Token validation ─────────────────────────────────────────────────────
    app_token = make_app_token()
    token_checks: dict[str, dict[str, Any]] = {}
    if app_token:
        try:
            token_checks["page_access_token"] = debug_access_token(page_access_token, app_token)
            if ig_access_token and ig_access_token != page_access_token:
                token_checks["ig_access_token"] = debug_access_token(ig_access_token, app_token)
        except Exception as e:
            logger.warning("Token debug check failed: %s", e)

    if token_is_expired(token_checks.get("page_access_token", {})):
        return {"ok": False, "error": "PAGE_ACCESS_TOKEN is expired or invalid.", "token_checks": token_checks}
    if token_is_expired(token_checks.get("ig_access_token", token_checks.get("page_access_token", {}))):
        return {"ok": False, "error": "IG_ACCESS_TOKEN is expired or invalid.", "token_checks": token_checks}

    if not dry_run:
        if has_pending_ig_containers() and not force:
            # An Instagram container from an earlier run may still be fetching/processing its
            # Cloudinary URL; deleting it now could break that container.
            logger.info("Keeping earlier Cloudinary uploads: an Instagram container is still pending.")
        else:
            delete_previous_cloudinary_upload_if_any()

    # ── Binance-only shortcut ─────────────────────────────────────────────────
    # When --binance is passed, skip every other task and just run the
    # Binance story pipeline (find PNG → render video → post IG+FB Stories).
    if binance_only:
        logger.info("=== Running Binance story task only ===")
        try:
            binance_result = post_binance_story(
                ig_user_id=ig_user_id,
                ig_access_token=ig_access_token,
                page_id=page_id,
                page_access_token=page_access_token,
            )
        except Exception as e:
            logger.exception("Binance story task failed")
            binance_result = {"error": str(e)}
        return {
            "ok": "error" not in binance_result and "skipped" not in binance_result,
            "token_checks": token_checks,
            "binance_story": binance_result,
        }

    # ── Dry-run shortcut ─────────────────────────────────────────────────────
    if dry_run:
        result: dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "token_checks": token_checks,
            "marketing_only": marketing_only,
        }
        if tutorial_video_path:
            assets = prepare_tutorial_assets(
                tutorial_video_path, tutorial_json_path, tutorial_txt_path, allow_edit=edit_json
            )
            result.update({
                "title": assets.title,
                "caption": assets.caption,
                "video_file": str(assets.local_mp4),
                "json_file": str(assets.local_json) if assets.local_json else None,
                "txt_file": str(assets.local_txt) if assets.local_txt else None,
            })
        return result

    # ── Shared credentials shorthand ─────────────────────────────────────────
    creds = dict(
        ig_user_id=ig_user_id,
        ig_access_token=ig_access_token,
        page_id=page_id,
        page_access_token=page_access_token,
    )

    result: dict[str, Any] = {
        "ok": True,
        "token_checks": token_checks,
        "marketing_only": marketing_only,
        # Tutorial fields (populated below unless --marketing-only)
        "title": None,
        "caption": None,
        "video_file": None,
        "json_file": None,
        "txt_file": None,
        "instagram": None,
        "facebook": None,
        "instagram_story": None,
        "facebook_story": None,
        "ig_public_video_url": None,
        "cloudinary_public_id": None,
        "facebook_retryable": False,
        # Marketing pipeline result (populated if MARKETING_DIR has a video)
        "marketing": None,
        # Skipped when --marketing-only is active
        "manim_stories": None,
        # Binance story (posted after Manim stories)
        "binance_story": None,
    }

    try:
        # ── Tutorial pipeline ─────────────────────────────────────────────────
        if not marketing_only and tutorial_video_path:
            queue = (
                [(tutorial_video_path, tutorial_json_path, tutorial_txt_path)]
                if video_path is not None
                else discover_tutorial_queue(WATCH_DIR)
            ) or [(tutorial_video_path, tutorial_json_path, tutorial_txt_path)]
            logger.info("Tutorial queue: %d video(s) waiting in %s", len(queue), WATCH_DIR)

            attempts: list[dict[str, Any]] = []
            parked_names: list[str] = []
            posted_count = 0
            last_result: dict[str, Any] = {}
            for q_video, q_json, q_txt in queue:
                if posted_count >= POSTER_MAX_VIDEOS_PER_RUN:
                    break
                logger.info("=== Running tutorial pipeline: %s ===", q_video.name)
                try:
                    assets = prepare_tutorial_assets(q_video, q_json, q_txt, allow_edit=edit_json)
                    tutorial_result = _post_single_video_pipeline(
                        assets, pipeline_label="tutorial", force=force, **creds
                    )
                except Exception as exc:
                    logger.exception("[tutorial] %s failed unexpectedly", q_video.name)
                    tutorial_result = {"ok": False, "video_file": str(q_video), "error": redact_secrets(exc)}
                last_result = tutorial_result

                entry: dict[str, Any] = {"video": q_video.name, "ok": bool(tutorial_result.get("ok")), "parked": False}
                attempts.append(entry)
                if entry["ok"]:
                    posted_count += 1
                    continue

                fails = record_video_failure(q_video, tutorial_result)
                entry["failed_runs"] = fails
                if POSTER_PARK_AFTER_FAILS and fails >= POSTER_PARK_AFTER_FAILS:
                    park_video(q_video, _summarise_failure(tutorial_result))
                    entry["parked"] = True
                    parked_names.append(q_video.name)
                    continue          # parked: keep draining the queue with the next tutorial
                break                 # not parked yet: retry this same tutorial on the next run

            result.update({
                "title": last_result.get("title"),
                "caption": last_result.get("caption"),
                "video_file": last_result.get("video_file"),
                "json_file": last_result.get("json_file"),
                "txt_file": last_result.get("txt_file"),
                "instagram": last_result.get("instagram"),
                "facebook": last_result.get("facebook"),
                "instagram_story": last_result.get("instagram_story"),
                "facebook_story": last_result.get("facebook_story"),
                "ig_public_video_url": last_result.get("ig_public_video_url"),
                "cloudinary_public_id": last_result.get("cloudinary_public_id"),
                "facebook_retryable": bool(last_result.get("facebook_retryable")),
                "tutorial_attempts": attempts,
            })
            if parked_names:
                result["parked_videos"] = parked_names
            last_failed = bool(attempts) and not attempts[-1]["ok"] and not attempts[-1]["parked"]
            result["ok"] = posted_count > 0 and not last_failed

        # ── Instagram carousel: exported PDFs waiting in Yt_Outputs ───────────
        result["carousel"] = None
        if video_path is None and not marketing_only and not TUTORIAL_ONLY:
            try:
                result["carousel"] = post_waiting_carousels(ig_user_id=ig_user_id, ig_access_token=ig_access_token)
            except Exception as e:
                logger.exception("Carousel pipeline failed")
                result["carousel"] = {"ok": False, "error": str(e)}
            if not result["carousel"].get("ok", True):
                result["ok"] = False

        # ── Marketing pipeline ────────────────────────────────────────────────
        marketing_files = None if TUTORIAL_ONLY else discover_marketing_media()
        if marketing_files:
            m_video, m_json, m_txt = marketing_files
            logger.info("=== Running marketing pipeline: %s ===", m_video.name)
            try:
                m_assets = prepare_tutorial_assets(m_video, m_json, m_txt, allow_edit=False)
                marketing_result = _post_single_video_pipeline(
                    m_assets, pipeline_label="marketing", force=force, **creds
                )
                result["marketing"] = marketing_result
                # In marketing-only mode the overall ok reflects the marketing run
                if marketing_only:
                    result["ok"] = marketing_result["ok"]
                    result["title"] = marketing_result["title"]
                    result["caption"] = marketing_result["caption"]
                    result["video_file"] = marketing_result["video_file"]
            except Exception as e:
                logger.exception("Marketing pipeline failed")
                result["marketing"] = {"ok": False, "error": str(e)}
                if marketing_only:
                    result["ok"] = False
        else:
            if marketing_only:
                logger.warning("--marketing-only requested but no MP4 found in MARKETING_DIR: %s", MARKETING_DIR)
                result["ok"] = False
                result["marketing"] = {"skipped": True, "reason": "no_mp4_in_marketing_dir"}

        # ── Manim stories (skipped in --marketing-only mode) ─────────────────
        if marketing_only or TUTORIAL_ONLY:
            logger.info("%s: skipping Manim story renders.", "tutorial-only mode" if TUTORIAL_ONLY else "--marketing-only")
            result["manim_stories"] = {"skipped": True, "reason": "tutorial_only" if TUTORIAL_ONLY else "marketing_only"}
        else:
            try:
                result["manim_stories"] = post_manim_renders_to_stories(
                    ig_user_id=ig_user_id,
                    ig_access_token=ig_access_token,
                    page_id=page_id,
                    page_access_token=page_access_token,
                )
            except Exception as e:
                logger.exception("Manim render Story batch failed")
                result["manim_stories"] = {"error": str(e)}

        # ── Binance Story — runs AFTER all Manim stories ─────────────────────
        # Picks the newest non-duplicate PNG from BINANCE_PNG_FOLDER, renders
        # a 6-second branded 9:16 video with bio-link overlay + audio, then
        # posts it to both Instagram Story and Facebook Story.
        # Skipped in --marketing-only mode (no stories run in that mode).
        if marketing_only or TUTORIAL_ONLY:
            logger.info("%s: skipping Binance story.", "tutorial-only mode" if TUTORIAL_ONLY else "--marketing-only")
            result["binance_story"] = {"skipped": True, "reason": "tutorial_only" if TUTORIAL_ONLY else "marketing_only"}
        else:
            try:
                result["binance_story"] = post_binance_story(
                    ig_user_id=ig_user_id,
                    ig_access_token=ig_access_token,
                    page_id=page_id,
                    page_access_token=page_access_token,
                )
            except Exception as e:
                logger.exception("Binance story task failed")
                result["binance_story"] = {"error": str(e)}

        logger.info("Workflow complete")
        return result

    except Exception as e:
        logger.exception("Fatal workflow error")
        return {"ok": False, "error": str(e), "token_checks": token_checks}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Post a local tutorial video to Instagram and Facebook.")
    parser.add_argument("--video", dest="video", default=None, help="Optional explicit MP4 file.")
    parser.add_argument("--json", dest="json_file", default=None, help="Optional explicit JSON metadata file.")
    parser.add_argument("--txt", dest="txt_file", default=None, help="Optional explicit TXT caption file.")
    parser.add_argument("--dry-run", action="store_true", help="Validate files and tokens without posting.")
    parser.add_argument("--no-edit-json", action="store_true", help="Skip the interactive JSON edit prompt.")
    parser.add_argument("--keep-files", action="store_true", help="Keep local source files after posting.")
    parser.add_argument(
        "--marketing-only",
        action="store_true",
        help=(
            "Skip the tutorial (Yt_Outputs) pipeline entirely and only process "
            "the lowest-numbered video found in MARKETING_DIR. "
            "Manim stories still run as normal. "
            "Useful when you have already posted the tutorial and only need to "
            "push a fresh marketing/motivational video."
        ),
    )
    parser.add_argument(
        "--binance",
        dest="run_binance",
        action="store_true",
        help=(
            "Run ONLY the Binance story task. Picks the newest non-duplicate PNG "
            r"from C:\\Users\\Jeremy\\Desktop\\Binance, renders a 6-second branded 9:16 "
            "video with bio-link overlay and music, then posts it to both Instagram "
            "Story and Facebook Story. No tutorial, marketing, or Manim tasks run. "
            "Add a new PNG to the Binance folder to trigger a new post."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Ignore poster_state.json and re-post to every platform, even ones that already "
            "succeeded for this file in an earlier run."
        ),
    )
    args = parser.parse_args()

    if args.keep_files:
        os.environ["DELETE_AFTER_SUCCESS"] = "0"

    if args.run_binance:
        # ── Standalone Binance story task ─────────────────────────────────────
        # No tutorial, no marketing, no Manim stories.
        # Uses the same credentials as the main workflow.
        ig_user_id      = clean_env("IG_USER_ID2") or clean_env("IG_USER_ID_")
        page_id         = clean_env("PAGE_ID2") or clean_env("PAGE_ID_")
        page_access_token = (
            clean_env("PAGE_ACCESS_TOKEN2")
            or clean_env("PAGE_ACCESS_TOKEN_")
            or clean_env("PAGE_ACCESS_TOKEN")
        )
        ig_access_token = (
            clean_env("IG_ACCESS_TOKEN2")
            or clean_env("IG_ACCESS_TOKEN_")
            or clean_env("IG_ACCESS_TOKEN")
            or page_access_token
        )
        if not all([ig_user_id, page_id, page_access_token]):
            print("ERROR: Missing one or more required env vars: "
                  "IG_USER_ID2, PAGE_ID2, PAGE_ACCESS_TOKEN2")
            raise SystemExit(1)
        output = post_binance_story(
            ig_user_id=ig_user_id,
            ig_access_token=ig_access_token,
            page_id=page_id,
            page_access_token=page_access_token,
        )
    else:
        output = main(
            video_path=Path(args.video).expanduser().resolve() if args.video else None,
            json_path=Path(args.json_file).expanduser().resolve() if args.json_file else None,
            txt_path=Path(args.txt_file).expanduser().resolve() if args.txt_file else None,
            dry_run=args.dry_run,
            edit_json=not args.no_edit_json,
            marketing_only=args.marketing_only,
            force=args.force,
        )
    print(json.dumps(redact_obj(output), indent=2, ensure_ascii=False))

    # Stable machine-readable summary for the GitHub workflow (it no longer guesses from log text).
    _status = "ok"
    if isinstance(output, dict):
        if output.get("nothing_to_post"):
            _status = "nothing_to_post"
        elif "ok" in output:
            _status = "ok" if output["ok"] else "failed"
        elif output.get("error"):
            _status = "failed"
    if isinstance(output, dict) and output.get("parked_videos"):
        print("POSTER_PARKED: " + "; ".join(output["parked_videos"]))
    print(f"POSTER_STATUS: {_status}")
    if _status == "failed":
        sys.exit(1)