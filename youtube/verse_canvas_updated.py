#!/usr/bin/env python3
"""
Multi-channel YouTube uploader for a poetry + Python tutorials workflow.

Expected folder layout:
 
TUTORIALS_MOTIVATION/
│  app.py
│  client_secret.json
│  config.json
│
├─Yt_Outputs/
├─queue/
│  ├─python/
│  └─poetry/
├─uploaded/
│  ├─python/
│  └─poetry/
├─failed/
│  ├─python/
│  └─poetry/
├─tokens/
│  ├─python.json
│  └─poetry.json
├─state/
└─logs/

Usage:
  python app.py --auth python
  python app.py --auth poetry
  python app.py
  python app.py --once
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from httplib2 import HttpLib2Error
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError, ResumableUploadError
from googleapiclient.http import MediaFileUpload

# Temporary network trouble (DNS failure, dropped TLS connection, timeout, ...). These must never crash a
# worker thread: the video stays queued and the next run resumes it.
NETWORK_ERRORS = (ConnectionError, TimeoutError, socket.timeout, socket.gaierror, ssl.SSLError,
                  HttpLib2Error, TransportError)

# SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
#           "https://www.googleapis.com/auth/youtube.readonly",]

# Existing logins keep the scopes they were granted (nothing that works today is touched).
SCOPES = ["https://www.googleapis.com/auth/youtube"]
# YouTube only allows posting comments with this extra permission. It is requested when a login is
# created or upgraded:  python verse_canvas_updated.py --auth CHANNEL
COMMENT_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
AUTH_SCOPES = ["https://www.googleapis.com/auth/youtube", COMMENT_SCOPE]

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
CLIENT_SECRET_FILE = ROOT / "client_secret.json"

# Intake folder: numbered exports are dropped here before routing.
WATCH_DIR = Path(r"C:\Users\Jeremy\Desktop\Yt_Outputs")
QUEUE_DIR = ROOT / "queue"
UPLOADED_DIR = ROOT / "uploaded"
FAILED_DIR = ROOT / "failed"
TOKENS_DIR = ROOT / "tokens"
STATE_DIR = ROOT / "state"
UPLOAD_STATE_DIR = ROOT / "upload_state"
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "app.log"

# Explicit filename-to-channel rules.
# The dispatcher normalizes numbered exports like:
#   1_youtube_ready_tutorial.mp4 -> youtube_ready_tutorial.mp4
#   poem_tiktok_vertical_1.mp4   -> poem_tiktok_vertical.mp4
ROUTING_RULES = {
    "youtube_ready_tutorial.mp4": "python",
    "youtube_short_teaser.mp4": "python",     # Shorts teasers made by make_short_teaser.py
    "poem_tiktok_vertical.mp4": "poetry",
}

ALLOWED_ROUTING_NAMES = set(ROUTING_RULES.keys())

LEADING_NUM_RE = re.compile(r"^(?P<num>\d+)_(?P<base>.+)\.mp4$", re.IGNORECASE)
TRAILING_NUM_RE = re.compile(r"^(?P<base>.+)_(?P<num>\d+)\.mp4$", re.IGNORECASE)

ACTIVE_UPLOADS_LOCK = threading.Lock()
ACTIVE_UPLOADS = 0


@dataclass
class ChannelConfig:
    name: str
    token_file: Path
    queue_dir: Path
    uploaded_dir: Path
    failed_dir: Path
    privacy_status: str = "public"
    category_id: str = "22"
    title_template: str = "{stem}"
    description_template: str = "Video: {filename}"
    tags: Optional[list[str]] = None
    expected_channel_title: Optional[str] = None
    expected_channel_id: Optional[str] = None


def load_json(path: Path, default: Optional[dict] = None) -> dict:
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    return default or {}


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(
            f"Missing config file: {CONFIG_FILE}\n"
            f"Create config.json in the project root first."
        )
    cfg = load_json(CONFIG_FILE)
    if "channels" not in cfg or not isinstance(cfg["channels"], dict):
        raise ValueError("config.json must contain a top-level 'channels' object.")
    if "client_secret_file" not in cfg:
        cfg["client_secret_file"] = "client_secret.json"
    if "watch_dir" not in cfg:
        cfg["watch_dir"] = r"C:\Users\Jeremy\Desktop\Yt_Outputs"
    if "poll_seconds" not in cfg:
        cfg["poll_seconds"] = 20
    if "processing_poll_seconds" not in cfg:
        cfg["processing_poll_seconds"] = 30
    if "default_channel" not in cfg:
        cfg["default_channel"] = next(iter(cfg["channels"].keys()))
    return cfg


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(formatter)

    file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_handler.setFormatter(formatter)

    if not logger.handlers:
        logger.addHandler(stream)
        logger.addHandler(file_handler)


def ensure_base_dirs(config: dict) -> None:
    WATCH_DIR.mkdir(parents=True, exist_ok=True)
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADED_DIR.mkdir(parents=True, exist_ok=True)
    FAILED_DIR.mkdir(parents=True, exist_ok=True)
    TOKENS_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    for channel_name in config["channels"].keys():
        (QUEUE_DIR / channel_name).mkdir(parents=True, exist_ok=True)
        (UPLOADED_DIR / channel_name).mkdir(parents=True, exist_ok=True)
        (FAILED_DIR / channel_name).mkdir(parents=True, exist_ok=True)


def channel_from_config(name: str, raw: dict) -> ChannelConfig:
    return ChannelConfig(
        name=name,
        token_file=ROOT / raw.get("token_file", f"tokens/{name}.json"),
        queue_dir=ROOT / raw.get("queue_dir", f"queue/{name}"),
        uploaded_dir=ROOT / raw.get("uploaded_dir", f"uploaded/{name}"),
        failed_dir=ROOT / raw.get("failed_dir", f"failed/{name}"),
        privacy_status=raw.get("privacy_status", "public"),
        category_id=str(raw.get("category_id", "22")),
        title_template=raw.get("title_template", "{stem}"),
        description_template=raw.get("description_template", "Video: {filename}"),
        tags=raw.get("tags", []),
        expected_channel_title=raw.get("expected_channel_title"),
        expected_channel_id=raw.get("expected_channel_id"),
    )


def load_channel_configs(config: dict) -> dict[str, ChannelConfig]:
    return {
        name: channel_from_config(name, raw)
        for name, raw in config["channels"].items()
    }


def state_file_for(channel_name: str) -> Path:
    return STATE_DIR / f"{channel_name}.json"


def load_state(channel_name: str) -> set[str]:
    path = state_file_for(channel_name)
    if path.exists():
        return set(load_json(path, default=[]))
    return set()


def save_state(channel_name: str, state_set: set[str]) -> None:
    save_json(state_file_for(channel_name), sorted(state_set))


def clear_state(channel_name: str) -> None:
    path = state_file_for(channel_name)
    if path.exists():
        path.unlink()


def clear_all_state(channel_configs: dict[str, ChannelConfig]) -> None:
    for channel_name in channel_configs.keys():
        clear_state(channel_name)


def upload_state_file_for(video_path: Path) -> Path:
    return UPLOAD_STATE_DIR / f"{video_path.stem}.json"


def load_upload_state(video_path: Path) -> dict:
    path = upload_state_file_for(video_path)
    if path.exists():
        return load_json(path, default={})
    return {}


def save_upload_state(video_path: Path, data: dict) -> None:
    save_json(upload_state_file_for(video_path), data)


def clear_upload_state(video_path: Path) -> None:
    path = upload_state_file_for(video_path)
    if path.exists():
        path.unlink()


def is_file_stable(path: Path, checks: int = 2, delay: float = 1.0) -> bool:
    """
    Return True only when the file size hasn't changed across all checks.
    A still-growing file returns False so it is never routed mid-write.
    """
    try:
        last_size = path.stat().st_size
        for _ in range(checks):
            time.sleep(delay)
            new_size = path.stat().st_size
            if new_size != last_size:
                return False          # file is still being written
            last_size = new_size
        return True
    except FileNotFoundError:
        return False


# ---------------------------------------------------------------------------
# Poetry cadence: one poem per calendar day, and a long-form poem at least once a week.
# The schedule lives in state/poetry_schedule.json (NOT named after a channel, so --once never clears it).
# ---------------------------------------------------------------------------
POETRY_FAMILY = "poem_tiktok_vertical.mp4"
POETRY_SCHEDULE_FILE = STATE_DIR / "poetry_schedule.json"
POETRY_LONG_EVERY_DAYS = 7


def load_poetry_schedule() -> dict:
    try:
        return load_json(POETRY_SCHEDULE_FILE, default={})
    except Exception:
        return {}


def _days_since(iso_date) -> Optional[int]:
    if not iso_date:
        return None
    try:
        return (datetime.date.today() - datetime.date.fromisoformat(str(iso_date))).days
    except ValueError:
        return None


def poetry_interval_ok(config: dict) -> bool:
    """True when at least `poetry_min_days` (config.json, default 1) calendar days have passed since the last poem.
    Set POETRY_IGNORE_INTERVAL=1 to bypass for a manual run."""
    if os.getenv("POETRY_IGNORE_INTERVAL") == "1":
        return True
    min_days = int(config.get("poetry_min_days", 1))
    days = _days_since(load_poetry_schedule().get("last_upload_date"))
    return days is None or days >= min_days


_MISMATCH_LOGGED: set = set()


def _sidecar_agrees_with_rule(video_path: Path) -> bool:
    """A file whose sidecar names a different channel than its filename rule is never routed (logged once)."""
    rule = ROUTING_RULES.get(_normalized_video_name(video_path))
    declared = str(read_sidecar_metadata(video_path).get("channel", "")).strip().lower()
    if rule and declared and declared != rule:
        if video_path.name not in _MISMATCH_LOGGED:
            _MISMATCH_LOGGED.add(video_path.name)
            logging.error("Channel mismatch: %s is named for '%s' but its sidecar says '%s'. Leaving it in place; "
                          "fix the sidecar or the name.", video_path.name, rule, declared)
        return False
    return True


def poetry_long_due() -> bool:
    days = _days_since(load_poetry_schedule().get("last_long_date"))
    return days is None or days >= POETRY_LONG_EVERY_DAYS


def record_poetry_upload(video_path: Path, meta: dict) -> None:
    try:
        kind = str(meta.get("kind", "")).lower() or _infer_kind(video_path)
        sched = load_poetry_schedule()
        today = datetime.date.today().isoformat()
        sched["last_upload_date"] = today
        if kind == "long":
            sched["last_long_date"] = today
        save_json(POETRY_SCHEDULE_FILE, sched)
        logging.info("Poetry schedule updated: last upload %s (kind=%s).", today, kind)
    except Exception as exc:
        logging.warning("Could not update the poetry schedule: %s", exc)


def pick_next_poem(candidates: list[Path]) -> Optional[Path]:
    """Oldest poem first, except: when no long-form poem has gone out for a week, the oldest long-form one
    goes next; otherwise Shorts go first so the long-form keeps its weekly rhythm."""
    if not candidates:
        return None
    ordered = sorted(candidates, key=_extract_batch_number)
    kinds = {}
    for p in ordered:
        kinds[p] = str(read_sidecar_metadata(p).get("kind", "")).lower() or _infer_kind(p)
    longs = [p for p in ordered if kinds[p] == "long"]
    shorts = [p for p in ordered if kinds[p] != "long"]
    if poetry_long_due() and longs:
        return longs[0]
    if shorts:
        return shorts[0]
    return ordered[0]


def _extract_batch_number(video_path: Path) -> int:
    """
    Extract a numeric counter from either:
      1_youtube_ready_tutorial.mp4
      poem_tiktok_vertical_18.mp4

    Files without a numeric counter are sorted last.
    """
    m = LEADING_NUM_RE.match(video_path.name)
    if m:
        return int(m.group("num"))

    m = TRAILING_NUM_RE.match(video_path.name)
    if m:
        return int(m.group("num"))

    return 10**18


def _normalized_video_name(video_path: Path) -> str:
    """
    Normalize numbered output names to the routing filename.
    Examples:
      1_youtube_ready_tutorial.mp4 -> youtube_ready_tutorial.mp4
      poem_tiktok_vertical_18.mp4   -> poem_tiktok_vertical.mp4
    """
    m = LEADING_NUM_RE.match(video_path.name)
    if m:
        return f"{m.group('base')}.mp4"

    m = TRAILING_NUM_RE.match(video_path.name)
    if m:
        return f"{m.group('base')}.mp4"

    return video_path.name


def read_caption_sidecar(video_path: Path) -> str:
    """
    Read the exported caption sidecar next to the media file.
    Example:
      1_youtube_ready_tutorial.mp4
      1_youtube_ready_tutorial.txt
    """
    caption_path = video_path.with_suffix(".txt")
    if caption_path.exists():
        try:
            text = caption_path.read_text(encoding="utf-8").strip()
            if text:
                return text
        except Exception as exc:
            logging.warning("Failed reading caption for %s: %s", video_path.name, exc)
    return ""


def read_sidecar_metadata(video_path: Path) -> dict:
    meta_path = video_path.with_suffix(".json")
    if meta_path.exists():
        try:
            return load_json(meta_path, default={})
        except Exception as exc:
            logging.warning("Invalid metadata JSON for %s: %s", video_path.name, exc)
    return {}


GENERIC_TITLES = {"PYTHON CODING TUTORIALS", "VERSECANVASPOETRY"}      # titles that tell viewers nothing
HASHTAG_RE = re.compile(r"(?<!\w)#([A-Za-z0-9_]{2,30})")


def title_from_caption(caption_text: str) -> str:
    """First non-empty, non-hashtag line of the exported caption is the video title."""
    for line in (caption_text or "").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line
    return ""


def tags_from_caption(caption_text: str) -> list[str]:
    seen, tags = set(), []
    for tag in HASHTAG_RE.findall(caption_text or ""):
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            tags.append(low)
    return tags


def clean_youtube_text(text: str, limit: int) -> str:
    """YouTube rejects < and > in titles/descriptions and caps the title at 100 characters."""
    text = (text or "").replace("<", "(").replace(">", ")").strip()
    return text[:limit].rstrip()


def clean_tags(tags: list[str], limit: int = 480) -> list[str]:
    out, total, seen = [], 0, set()
    for tag in tags or []:
        tag = str(tag).replace("<", "").replace(">", "").strip()
        key = tag.lower()
        if not tag or key in seen:
            continue
        cost = len(tag) + 1 + (2 if " " in tag else 0)     # YouTube counts quotes around multi-word tags
        if total + cost > limit:
            break
        seen.add(key)
        out.append(tag)
        total += cost
    return out


def generate_default_metadata(video_path: Path, channel_name: str, channel_cfg: ChannelConfig) -> dict:
    """
    Generate default metadata when no JSON sidecar exists.

    For the python channel the title now comes from the exported caption sidecar
    (first line), so every upload gets a specific, searchable title instead of the
    same generic one.  The generic title is only a last resort.
    """
    caption_text = read_caption_sidecar(video_path)

    if channel_name == "python":
        caption_title = title_from_caption(caption_text)
        if caption_title:
            clean_title = clean_youtube_text(caption_title, 100)
        else:
            logging.warning("No caption found for %s: falling back to the generic title.", video_path.name)
            clean_title = "PYTHON CODING TUTORIALS"
    else:
        clean_title = "VERSECANVASPOETRY"

    if channel_name == "python":
        description = caption_text.strip() or (
            f"{clean_title}\n\n"
            f"A short-form tutorial video for learning, refreshing and advancing your python coding skills. "
            f"Learn Python with practical tutorials."
        )
    else:
        description = f"{clean_title}\n\nA visual poetry experience."

    return {
        "channel": channel_name,
        "title": clean_title,
        "description": description,
        "privacy_status": "public",
        "category_id": channel_cfg.category_id,
        "tags": clean_tags((channel_cfg.tags or []) + tags_from_caption(caption_text)),
    }


def infer_channel_name(video_path: Path, meta: dict, config: dict) -> str:
    channels = config["channels"]

    # 1) Sidecar JSON always wins.
    meta_channel = str(meta.get("channel", "")).strip().lower()
    if meta_channel in channels:
        return meta_channel

    # 2) Exact filename rules.
    exact_name = video_path.name.lower()
    if exact_name in ROUTING_RULES:
        return ROUTING_RULES[exact_name]

    # 3) Optional stem-prefix fallback.
    stem = video_path.stem.lower()
    for channel_name in channels.keys():
        if stem.startswith(f"{channel_name}__") or stem.startswith(f"{channel_name}-"):
            return channel_name

    # 4) Refuse unknown files so they never go to the wrong channel.
    raise ValueError(f"No channel rule found for file: {video_path.name}")


def make_channel_body(video_path: Path, meta: dict, channel_cfg: ChannelConfig, caption_text: str = "") -> dict:
    stem_title = video_path.stem.replace("_", " ").replace("-", " ")
    title = meta.get("title") or channel_cfg.title_template.format(stem=stem_title, filename=video_path.name)

    # A generic or missing title is replaced by the first line of the exported caption.
    if str(title).strip().upper() in GENERIC_TITLES:
        better = title_from_caption(caption_text)
        if better:
            title = better
    title = clean_youtube_text(title, 100)

    # Exported caption wins first, then metadata description, then config fallback.
    description = (
        caption_text.strip()
        if caption_text and caption_text.strip()
        else meta.get("description")
        or channel_cfg.description_template.format(stem=stem_title, filename=video_path.name)
    )
    description = clean_youtube_text(description, 5000)

    tags = clean_tags(list(meta.get("tags") or channel_cfg.tags or []) + tags_from_caption(caption_text))

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": str(meta.get("category_id") or channel_cfg.category_id),
        },
        "status": {
            "privacyStatus": str(meta.get("privacy_status") or channel_cfg.privacy_status),
        },
    }

    if tags:
        body["snippet"]["tags"] = tags

    return body


def _normalize_identity(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").casefold())


def get_authenticated_channel_info(youtube) -> tuple[str, str]:
    resp = youtube.channels().list(part="id,snippet", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        raise RuntimeError("Could not determine the authenticated YouTube channel.")

    item = items[0]
    channel_id = item.get("id", "")
    channel_title = item.get("snippet", {}).get("title", "")
    return channel_id, channel_title


def verify_channel_binding(youtube, channel_cfg: ChannelConfig) -> None:
    actual_id, actual_title = get_authenticated_channel_info(youtube)

    logging.info(
        "Authenticated channel for %s: %s (%s)",
        channel_cfg.name,
        actual_title,
        actual_id,
    )

    if channel_cfg.expected_channel_id:
        if actual_id != channel_cfg.expected_channel_id:
            try:
                channel_cfg.token_file.unlink()
            except FileNotFoundError:
                pass
            raise RuntimeError(
                f"Token for '{channel_cfg.name}' is bound to channel ID '{actual_id}', "
                f"but expected '{channel_cfg.expected_channel_id}'. Re-authenticate."
            )

    if channel_cfg.expected_channel_title:
        if _normalize_identity(actual_title) != _normalize_identity(channel_cfg.expected_channel_title):
            try:
                channel_cfg.token_file.unlink()
            except FileNotFoundError:
                pass
            raise RuntimeError(
                f"Token for '{channel_cfg.name}' is bound to channel title '{actual_title}', "
                f"but expected '{channel_cfg.expected_channel_title}'. Re-authenticate."
            )


def get_credentials(channel_cfg: ChannelConfig, client_secret_file: Path, upgrade: bool = False) -> Credentials:
    """Load (and refresh) the saved login. Unattended runs never ask for new permissions: the token keeps the
    scopes it was granted. With upgrade=True (used by --auth) a login that cannot post comments is re-authorised
    once in the browser with the comment permission added."""
    creds = None

    if channel_cfg.token_file.exists():
        # no scopes passed on purpose: refreshing must only ask for what was already granted
        creds = Credentials.from_authorized_user_file(str(channel_cfg.token_file))

    if upgrade and creds is not None and COMMENT_SCOPE not in (creds.scopes or []):
        logging.info("The saved login for %s cannot post comments; asking for the extra permission.", channel_cfg.name)
        creds = None   # fall through to the browser consent below; the old token is only replaced on success

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            logging.warning(
                "Refresh token invalid for %s; deleting token and re-authenticating.",
                channel_cfg.name,
            )
            try:
                channel_cfg.token_file.unlink()
            except FileNotFoundError:
                pass
            creds = None

    if not creds or not creds.valid:
        if not client_secret_file.exists():
            raise FileNotFoundError(f"Missing OAuth client secret file: {client_secret_file}")

        flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_file), AUTH_SCOPES)
        creds = flow.run_local_server(port=0)

    channel_cfg.token_file.parent.mkdir(parents=True, exist_ok=True)
    channel_cfg.token_file.write_text(creds.to_json(), encoding="utf-8")
    return creds


def build_youtube_service(creds: Credentials):
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def _error_text(exc: Exception) -> str:
    parts = [str(exc)]
    for attr in ("content", "error_details", "reason"):
        val = getattr(exc, attr, None)
        if not val:
            continue
        if isinstance(val, (bytes, bytearray)):
            parts.append(val.decode("utf-8", errors="ignore"))
        else:
            parts.append(str(val))
    return " ".join(parts)


def _is_upload_limit_exceeded(exc: Exception) -> bool:
    text = _error_text(exc).lower()
    return "uploadlimitexceeded" in text or "exceeded the number of videos they may upload" in text


# ---------------------------------------------------------------------------
# Post-upload growth helpers: custom thumbnail, playlist, challenge comment.
# Every step is best-effort: a failure here is logged and never affects the upload.
# ---------------------------------------------------------------------------
_PLAYLIST_CACHE: dict[tuple, str] = {}
_PLAYLIST_LOCK = threading.Lock()


def _ffprobe_duration(video_path: Path) -> float:
    exe = shutil.which("ffprobe")
    if not exe:
        return 0.0
    try:
        r = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video_path)],
                           capture_output=True, text=True, timeout=60)
        return float((r.stdout or "0").strip() or 0)
    except Exception:
        return 0.0


def _thumb_font(size: int):
    from PIL import ImageFont
    for name in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "C:/Windows/Fonts/arialbd.ttf",
                 "C:/Windows/Fonts/segoeuib.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def make_thumbnail(video_path: Path, text: str, out_path: Path, duration: float) -> bool:
    """1280x720 thumbnail: blurred frame background, the real frame on the right, big title text on the left."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logging.info("Thumbnail skipped: ffmpeg not found.")
        return False
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageEnhance
    except ImportError:
        logging.info("Thumbnail skipped: Pillow is not installed (pip install pillow).")
        return False

    frame_path = out_path.with_suffix(".frame.png")
    seek = max(3.0, min(duration * 0.35, 40.0)) if duration else 5.0       # a frame with code on screen
    r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{seek}", "-i", str(video_path),
                        "-frames:v", "1", str(frame_path)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not frame_path.exists():
        logging.info("Thumbnail skipped: could not grab a frame (%s).", (r.stderr or "").strip()[:200])
        return False

    W, H = 1280, 720
    frame = Image.open(frame_path).convert("RGB")
    bg = frame.copy()
    scale = max(W / bg.width, H / bg.height)
    bg = bg.resize((int(bg.width * scale) + 1, int(bg.height * scale) + 1))
    left, top = (bg.width - W) // 2, (bg.height - H) // 2
    bg = bg.crop((left, top, left + W, top + H)).filter(ImageFilter.GaussianBlur(24))
    bg = ImageEnhance.Brightness(bg).enhance(0.38)

    fh = H - 60
    fw = int(frame.width * fh / frame.height)
    if fw > W // 2:                                       # landscape frame: limit its width
        fw = W // 2 - 30
        fh = int(frame.height * fw / frame.width)
    shot = frame.resize((fw, fh))
    d = ImageDraw.Draw(bg)
    sx, sy = W - fw - 40, (H - fh) // 2
    d.rectangle([sx - 6, sy - 6, sx + fw + 6, sy + fh + 6], fill=(255, 214, 10))
    bg.paste(shot, (sx, sy))

    words = text.upper().split()
    font = _thumb_font(104)
    max_w = sx - 80
    lines, cur = [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if d.textlength(trial, font=font) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    lines = lines[:4]
    y = (H - len(lines) * 118) // 2 - 20
    for i, line in enumerate(lines):
        d.text((50, y), line, font=font, fill=(255, 214, 10) if i == 0 else (255, 255, 255),
               stroke_width=6, stroke_fill=(0, 0, 0))
        y += 118
    d.text((52, H - 70), "CODINGFORFREEDOM", font=_thumb_font(38), fill=(190, 210, 255))

    bg.save(out_path, "JPEG", quality=90)
    try:
        frame_path.unlink()
    except OSError:
        pass
    return True


# ---------------------------------------------------------------------------
# VerseCanvas (poetry channel) growth features
# ---------------------------------------------------------------------------
POETRY_BRAND = "VERSECANVAS"
ALL_POEMS_PLAYLIST = "Every Poem | VerseCanvas"
# Playlist titles MUST match THEME_PLAYLISTS / ALL_POEMS_PLAYLIST in poetry_love.py.
POETRY_PLAYLISTS = {
    "Longing & Heartbreak Poems": "Poems about longing, heartbreak and love that hurts. Read aloud and set to music by VerseCanvas.",
    "Love Poems & Devotion": "Classic love poems about devotion, tenderness and romance, read aloud and set to music by VerseCanvas.",
    "Poems of Grief & Memory": "Poems for remembering, mourning and holding on. Read aloud and set to music by VerseCanvas.",
    "Night, Moon & Stars Poetry": "Quiet poems for late hours: night, moonlight and stars. Read aloud and set to music by VerseCanvas.",
    "Poems of Hope & Resilience": "Poems of hope, courage and new beginnings. Read aloud and set to music by VerseCanvas.",
    ALL_POEMS_PLAYLIST: "Every VerseCanvas poem in one place. Poetry read aloud and set to music.",
}
SHORTS_MAX_SECS = 180   # YouTube classes vertical/square videos up to 3:00 as Shorts


def _ffprobe_size(video_path: Path) -> tuple[int, int]:
    exe = shutil.which("ffprobe")
    if not exe:
        return 0, 0
    try:
        r = subprocess.run([exe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                            "-of", "csv=p=0:s=x", str(video_path)], capture_output=True, text=True, timeout=60)
        w, h = (r.stdout or "").strip().split("x")[:2]
        return int(w), int(h)
    except Exception:
        return 0, 0


def _infer_kind(video_path: Path) -> str:
    """Used only when a poetry sidecar has no "kind": vertical/square videos up to 3:00 are Shorts."""
    w, h = _ffprobe_size(video_path)
    dur = _ffprobe_duration(video_path)
    if w and h and h >= w and 0 < dur <= SHORTS_MAX_SECS:
        return "short"
    return "long"


def _poetry_font(size: int, style: str = "bold"):
    from PIL import ImageFont
    names = {
        "bold": ("georgiab.ttf", "C:/Windows/Fonts/georgiab.ttf", "timesbd.ttf", "C:/Windows/Fonts/timesbd.ttf",
                 "DejaVuSerif-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"),
        "italic": ("georgiai.ttf", "C:/Windows/Fonts/georgiai.ttf", "timesi.ttf", "C:/Windows/Fonts/timesi.ttf",
                   "DejaVuSerif-Italic.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf"),
    }[style]
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return _thumb_font(size)


def make_poetry_thumbnail(video_path: Path, title: str, out_path: Path, duration: float,
                          author: str = "", theme: str = "") -> bool:
    """1280x720 poem thumbnail: darkened, blurred frame; gold-framed card; poem title in a serif face;
    poet's name underneath; theme label on top and the channel name at the bottom."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logging.info("Poetry thumbnail skipped: ffmpeg not found.")
        return False
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageEnhance
    except ImportError:
        logging.info("Poetry thumbnail skipped: Pillow is not installed (pip install pillow).")
        return False

    frame_path = out_path.with_suffix(".frame.png")
    seek = max(1.0, min(duration * 0.4, 40.0)) if duration else 3.0
    r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{seek}", "-i", str(video_path),
                        "-frames:v", "1", str(frame_path)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not frame_path.exists():
        logging.info("Poetry thumbnail skipped: could not grab a frame (%s).", (r.stderr or "").strip()[:200])
        return False

    W, H = 1280, 720
    CREAM, GOLD = (250, 244, 230), (212, 175, 55)
    bg = Image.open(frame_path).convert("RGB")
    scale = max(W / bg.width, H / bg.height)
    bg = bg.resize((int(bg.width * scale) + 1, int(bg.height * scale) + 1))
    left, top = (bg.width - W) // 2, (bg.height - H) // 2
    bg = bg.crop((left, top, left + W, top + H)).filter(ImageFilter.GaussianBlur(30))
    bg = ImageEnhance.Brightness(bg).enhance(0.5)

    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rounded_rectangle([60, 60, W - 60, H - 60], radius=18,
                                              fill=(0, 0, 0, 85), outline=GOLD + (255,), width=3)
    bg = Image.alpha_composite(bg.convert("RGBA"), overlay).convert("RGB")
    d = ImageDraw.Draw(bg)

    def spaced(center_y: int, text: str, font, fill, gap: int = 6):
        widths = [d.textlength(ch, font=font) for ch in text]
        x = (W - (sum(widths) + gap * (len(text) - 1))) / 2
        for ch, w in zip(text, widths):
            d.text((x, center_y), ch, font=font, fill=fill)
            x += w + gap

    def wrap(text: str, font, max_w: int) -> list[str]:
        lines, cur = [], ""
        for word in text.split():
            trial = (cur + " " + word).strip()
            if d.textlength(trial, font=font) <= max_w:
                cur = trial
            else:
                if cur:
                    lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
        return lines

    text = " ".join(str(title).split())
    max_w = W - 260
    size, font, lines = 124, None, []
    for size in (124, 108, 94, 82, 70, 60):
        font = _poetry_font(size)
        lines = wrap(text, font, max_w)
        if len(lines) <= 3 and all(d.textlength(l, font=font) <= max_w for l in lines):
            break
    lines = lines[:4]
    line_h = int(size * 1.2)
    author_txt = f"by {author}" if author else ""
    total = len(lines) * line_h + (30 + 3 + 30 + 56 if author_txt else 0)
    y = (H - total) // 2 + 6

    for line in lines:
        x = (W - d.textlength(line, font=font)) // 2
        d.text((x, y), line, font=font, fill=CREAM, stroke_width=3, stroke_fill=(0, 0, 0))
        y += line_h
    if author_txt:
        y += 30
        d.line([(W // 2 - 90, y), (W // 2 + 90, y)], fill=GOLD, width=3)
        y += 33
        af = _poetry_font(46, "italic")
        d.text(((W - d.textlength(author_txt, font=af)) // 2, y), author_txt, font=af, fill=(232, 200, 120))
    if theme:
        spaced(92, theme.upper(), _poetry_font(28), GOLD)
    spaced(H - 112, POETRY_BRAND, _poetry_font(28), (205, 205, 205), gap=8)

    bg.save(out_path, "JPEG", quality=92)
    try:
        frame_path.unlink()
    except OSError:
        pass
    return True


def get_or_create_playlist(youtube, title: str, description: str = "") -> str:
    """Playlist IDs are cached PER YouTube client (= per channel) so one channel's worker can never
    pick up a playlist that belongs to the other channel."""
    with _PLAYLIST_LOCK:
        client = id(youtube)
        if (client, title) in _PLAYLIST_CACHE:
            return _PLAYLIST_CACHE[(client, title)]
        page_token = None
        while True:
            resp = youtube.playlists().list(part="snippet", mine=True, maxResults=50, pageToken=page_token).execute()
            for item in resp.get("items", []):
                _PLAYLIST_CACHE[(client, item["snippet"]["title"])] = item["id"]
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        if (client, title) not in _PLAYLIST_CACHE:
            created = youtube.playlists().insert(
                part="snippet,status",
                body={"snippet": {"title": title[:150],
                                  "description": (description or f"{title} - from CODINGFORFREEDOM. Watch in order.")[:5000]},
                      "status": {"privacyStatus": "public"}},
            ).execute()
            _PLAYLIST_CACHE[(client, title)] = created["id"]
            logging.info("Created playlist '%s'", title)
        return _PLAYLIST_CACHE[(client, title)]


def _comment_hint(exc: Exception, channel_name: str) -> str:
    if "insufficient" in str(exc).lower():
        return (f"  FIX: comments need an extra permission. Run once on the PC:  "
                f"python verse_canvas_updated.py --auth {channel_name or 'CHANNEL'}  and approve it.")
    return ""


def enhance_uploaded_video(youtube, video_id: str, video_path: Path, meta: dict, caption_text: str,
                           channel_name: str = "") -> None:
    """Thumbnail (long videos), playlists, and comments.  Best-effort."""
    channel_name = (channel_name or str(meta.get("channel") or "")).strip().lower()
    poetry = channel_name == "poetry"
    kind = str(meta.get("kind", "")).lower()
    if not kind and poetry:
        kind = _infer_kind(video_path)
    is_short = kind == "short"

    # 1) custom thumbnail for long-form videos (Shorts use a frame of the video itself)
    if not is_short:
        try:
            duration = _ffprobe_duration(video_path)
            text = meta.get("thumbnail_text") or title_from_caption(caption_text)
            thumb = video_path.with_suffix(".thumb.jpg")
            if poetry:
                made = bool(text) and make_poetry_thumbnail(video_path, str(text), thumb, duration,
                                                            str(meta.get("poet") or ""), str(meta.get("theme") or ""))
            else:
                made = bool(text) and make_thumbnail(video_path, str(text), thumb, duration)
            if made:
                youtube.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(thumb), mimetype="image/jpeg")).execute()
                logging.info("Custom thumbnail set for %s", video_id)
                try:
                    thumb.unlink()
                except OSError:
                    pass
        except Exception as exc:
            logging.warning("Thumbnail step failed for %s (custom thumbnails need a verified channel): %s", video_id, exc)

    # 2) playlists (series / theme).  "playlists" is a list; "playlist" (single) still works.
    playlists = [str(p).strip() for p in (meta.get("playlists") or []) if str(p).strip()]
    single = str(meta.get("playlist") or "").strip()
    if single and single not in playlists:
        playlists.append(single)
    for playlist_title in playlists:
        if not poetry and playlist_title in POETRY_PLAYLISTS:
            logging.warning("Skipping poetry playlist '%s' for a non-poetry video.", playlist_title)
            continue
        try:
            description = POETRY_PLAYLISTS.get(playlist_title, "") if poetry else ""
            playlist_id = get_or_create_playlist(youtube, playlist_title, description)
            youtube.playlistItems().insert(
                part="snippet",
                body={"snippet": {"playlistId": playlist_id,
                                  "resourceId": {"kind": "youtube#video", "videoId": video_id}}},
            ).execute()
            logging.info("Added %s to playlist '%s'", video_id, playlist_title)
        except Exception as exc:
            logging.warning("Playlist step failed for %s (%s): %s", video_id, playlist_title, exc)

    # 3) challenge comment (the channel owner can pin it in YouTube Studio with one click)
    challenge = str(meta.get("challenge") or "").strip()
    if challenge and not is_short:
        try:
            youtube.commentThreads().insert(
                part="snippet",
                body={"snippet": {"videoId": video_id,
                                  "topLevelComment": {"snippet": {"textOriginal": f"Challenge: {challenge}\n\nPost your answer below!"}}}},
            ).execute()
            logging.info("Challenge comment posted on %s", video_id)
        except Exception as exc:
            logging.warning("Comment step failed for %s: %s%s", video_id, exc, _comment_hint(exc, channel_name))

    # 4) first comment: a question that invites replies (poetry sidecars set "first_comment")
    first_comment = str(meta.get("first_comment") or "").strip()
    if first_comment:
        try:
            youtube.commentThreads().insert(
                part="snippet",
                body={"snippet": {"videoId": video_id,
                                  "topLevelComment": {"snippet": {"textOriginal": first_comment[:500]}}}},
            ).execute()
            logging.info("First comment posted on %s", video_id)
        except Exception as exc:
            logging.warning("First-comment step failed for %s: %s%s", video_id, exc, _comment_hint(exc, channel_name))


def upload_video(
    youtube,
    video_path: Path,
    body: dict,
    *,
    chunksize: int = 8 * 1024 * 1024,
    max_retries: int = 6,
) -> str:
    media = MediaFileUpload(str(video_path), chunksize=chunksize, resumable=True)

    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    response = None
    retries = 0

    while response is None:
        try:
            status, response = request.next_chunk(num_retries=0)
            if status:
                pct = int(status.progress() * 100)
                logging.info("Uploading %s: %s%%", video_path.name, pct)
            retries = 0

        except (ConnectionResetError, TimeoutError, OSError, HttpLib2Error) as exc:
            retries += 1
            if retries > max_retries:
                raise

            wait_seconds = min(60, 2 ** retries)
            logging.warning(
                "Upload connection dropped for %s: %s. Retrying in %ss (%d/%d).",
                video_path.name,
                exc,
                wait_seconds,
                retries,
                max_retries,
            )
            time.sleep(wait_seconds)

        except (HttpError, ResumableUploadError) as exc:
            if _is_upload_limit_exceeded(exc):
                raise RuntimeError(
                    f"YouTube upload limit reached for {video_path.name}. "
                    f"Leaving file in queue for retry later."
                ) from exc

            status_code = getattr(getattr(exc, "resp", None), "status", None)
            if status_code in (500, 502, 503, 504):
                retries += 1
                if retries > max_retries:
                    raise

                wait_seconds = min(60, 2 ** retries)
                logging.warning(
                    "Transient HTTP error for %s: %s. Retrying in %ss (%d/%d).",
                    video_path.name,
                    status_code,
                    wait_seconds,
                    retries,
                    max_retries,
                )
                time.sleep(wait_seconds)
            else:
                raise

    return response["id"]


def wait_for_processing(
    youtube,
    video_id: str,
    poll_seconds: int,
    stop_event: threading.Event,
    *,
    max_missing_retries: int = 10,
    max_network_failures: int = 20,
    processing_timeout: int = 60 * 60,
) -> str:
    """
    Wait for YouTube processing to finish.

    Enhancements:
    - Handles temporary empty API responses after upload
    - Retries transient missing states
    - Supports long processing windows
    - Detects rejected/deleted uploads cleanly
    - Prevents false FAILED moves
    """

    start_time = time.time()
    missing_retries = 0
    network_failures = 0

    while not stop_event.is_set():
        elapsed = time.time() - start_time

        if elapsed > processing_timeout:
            logging.warning(
                "Processing timeout reached for video %s after %.0f seconds.",
                video_id,
                elapsed,
            )
            return "timeout"

        try:
            resp = youtube.videos().list(
                part="processingDetails,status",
                id=video_id,
            ).execute()
        except HttpError as exc:
            status_code = getattr(exc.resp, "status", None)
            logging.warning("Transient processing API error for %s: %s", video_id, status_code)
            if stop_event.wait(poll_seconds):
                return "stopped"
            continue
        except NETWORK_ERRORS as exc:
            network_failures += 1
            if network_failures > max_network_failures:
                logging.error(
                    "Network kept failing while checking video %s (%s: %s). The video is already on YouTube; "
                    "leaving it in the queue so the next run resumes the check.",
                    video_id, type(exc).__name__, exc)
                return "stopped"
            logging.warning(
                "Network problem while checking video %s (%s: %s). Retrying in %ss (%d/%d).",
                video_id, type(exc).__name__, exc, poll_seconds, network_failures, max_network_failures)
            if stop_event.wait(poll_seconds):
                return "stopped"
            continue

        network_failures = 0
        items = resp.get("items", [])

        # YouTube sometimes temporarily returns no items immediately after upload.
        if not items:
            missing_retries += 1
            logging.warning(
                "Video %s temporarily missing from API (%d/%d). Retrying...",
                video_id,
                missing_retries,
                max_missing_retries,
            )

            if missing_retries >= max_missing_retries:
                logging.error("Video %s remained missing after retries.", video_id)
                return "pending"

            if stop_event.wait(poll_seconds):
                return "stopped"
            continue

        missing_retries = 0

        item = items[0]
        processing = item.get("processingDetails", {})
        status = item.get("status", {})

        upload_status = status.get("uploadStatus")
        processing_status = processing.get("processingStatus")

        logging.info(
            "Video %s status: uploadStatus=%s processingStatus=%s",
            video_id,
            upload_status,
            processing_status,
        )

        if upload_status == "rejected":
            return "rejected"

        if upload_status == "failed":
            return "failed"

        if upload_status == "deleted":
            return "deleted"

        if processing_status == "succeeded":
            return "succeeded"

        if processing_status in ("failed", "rejected"):
            return processing_status

        if stop_event.wait(poll_seconds):
            return "stopped"

    return "stopped"


def move_with_sidecar(src_video: Path, dst_dir: Path) -> Path:
    """
    Move the uploaded/failed .mp4 and its .json/.txt sidecars together.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_video = dst_dir / src_video.name
    shutil.move(str(src_video), str(dst_video))

    for suffix in (".json", ".txt"):
        src_sidecar = src_video.with_suffix(suffix)
        if src_sidecar.exists():
            shutil.move(str(src_sidecar), str(dst_dir / src_sidecar.name))

    return dst_video


def move_with_caption_sidecar(src_video: Path, dst_dir: Path) -> Path:
    """
    Move the intake .mp4 plus its .txt and .json sidecars out of Yt_Outputs.
    This prevents the same media from being picked again on the next run.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_video = dst_dir / src_video.name
    shutil.move(str(src_video), str(dst_video))

    for suffix in (".txt", ".json"):
        src_sidecar = src_video.with_suffix(suffix)
        if src_sidecar.exists():
            shutil.move(str(src_sidecar), str(dst_dir / src_sidecar.name))

    return dst_video


def is_metadata_valid(meta: dict) -> bool:
    if not meta:
        return False

    required_fields = ["channel", "title", "description"]
    for field in required_fields:
        if not str(meta.get(field, "")).strip():
            return False

    return True


def increment_active_uploads() -> None:
    global ACTIVE_UPLOADS
    with ACTIVE_UPLOADS_LOCK:
        ACTIVE_UPLOADS += 1


def decrement_active_uploads() -> None:
    global ACTIVE_UPLOADS
    with ACTIVE_UPLOADS_LOCK:
        ACTIVE_UPLOADS = max(0, ACTIVE_UPLOADS - 1)


def get_active_uploads() -> int:
    with ACTIVE_UPLOADS_LOCK:
        return ACTIVE_UPLOADS


def has_pending_files(config: dict, channel_configs: dict[str, ChannelConfig]) -> bool:
    """
    Only count files that belong to the allowed routing family.
    This prevents unrelated files from blocking --once shutdown.
    """
    if WATCH_DIR.exists():
        for video_path in WATCH_DIR.glob("*.mp4"):
            if _normalized_video_name(video_path) in ALLOWED_ROUTING_NAMES:
                return True

    for channel_cfg in channel_configs.values():
        for video_path in channel_cfg.queue_dir.glob("*.mp4"):
            if _normalized_video_name(video_path) in ALLOWED_ROUTING_NAMES:
                return True

    return False


def has_queue_files(channel_configs: dict[str, ChannelConfig]) -> bool:
    """
    Check if there are queued files belonging to the allowed routing family.
    """
    for channel_cfg in channel_configs.values():
        for video_path in channel_cfg.queue_dir.glob("*.mp4"):
            if _normalized_video_name(video_path) in ALLOWED_ROUTING_NAMES:
                return True
    return False


def route_pending_files(config: dict, channel_configs: dict[str, ChannelConfig]) -> None:
    if not WATCH_DIR.exists():
        return

    # Select ONLY the lowest-numbered file from the allowed routing family.
    selected_files: dict[str, Path] = {}

    for video_path in WATCH_DIR.glob("*.mp4"):
        routing_name = _normalized_video_name(video_path)
        if routing_name not in ALLOWED_ROUTING_NAMES:
            continue
        if not _sidecar_agrees_with_rule(video_path):
            continue

        current = selected_files.get(routing_name)
        if current is None or _extract_batch_number(video_path) < _extract_batch_number(current):
            selected_files[routing_name] = video_path

    # Poetry cadence: one poem per calendar day; a long-form poem at least once a week.
    if POETRY_FAMILY in selected_files:
        poem_files = [p for p in WATCH_DIR.glob("*.mp4")
                      if _normalized_video_name(p) == POETRY_FAMILY and _sidecar_agrees_with_rule(p)]
        poetry_cfg = channel_configs.get("poetry")
        if poetry_cfg is not None and any(poetry_cfg.queue_dir.glob("*.mp4")):
            logging.info("A poem is already waiting in the poetry queue; not routing another.")
            del selected_files[POETRY_FAMILY]
        elif not poetry_interval_ok(config):
            logging.info("Poetry: one poem per day and today's is already up; the next poem waits for tomorrow.")
            del selected_files[POETRY_FAMILY]
        else:
            chosen = pick_next_poem(poem_files)
            if chosen is not None:
                selected_files[POETRY_FAMILY] = chosen
                logging.info("Next poem: %s (long-form due: %s)", chosen.name, poetry_long_due())

    if not selected_files:
        return

    # Route exactly one file per run (the lowest-numbered across all channels).
    for video_path in sorted(selected_files.values(), key=_extract_batch_number):
        if not is_file_stable(video_path):
            continue

        meta = read_sidecar_metadata(video_path)

        routing_name = _normalized_video_name(video_path)
        routing_path = video_path.with_name(routing_name)

        try:
            channel_name = infer_channel_name(routing_path, meta, config)
        except ValueError as exc:
            logging.warning("%s", exc)
            continue

        if channel_name not in channel_configs:
            logging.warning(
                "Unknown channel for %s; skipping instead of guessing.",
                video_path.name,
            )
            continue

        # The filename rule and the sidecar must agree. A poem must never land on the python channel (or the reverse).
        rule_channel = ROUTING_RULES.get(routing_name)
        if rule_channel and rule_channel != channel_name:
            logging.error(
                "Channel mismatch for %s: its filename belongs to '%s' but its sidecar says '%s'. "
                "Skipping instead of guessing.", video_path.name, rule_channel, channel_name)
            continue

        channel_cfg = channel_configs[channel_name]

        if not is_metadata_valid(meta):
            default_meta = generate_default_metadata(
                video_path,
                channel_name,
                channel_cfg,
            )

            if not meta:
                meta = default_meta
            else:
                for key, value in default_meta.items():
                    if not str(meta.get(key, "")).strip():
                        meta[key] = value

            save_json(video_path.with_suffix(".json"), meta)
            logging.info("Auto-fixed metadata for %s", video_path.name)

        logging.info(
            "Routing %s (normalized as %s) -> %s",
            video_path.name,
            routing_name,
            channel_name,
        )

        move_with_caption_sidecar(
            video_path,
            channel_cfg.queue_dir,
        )

        # selected_files holds only the lowest-numbered file of each routing family,
        # so a run dispatches at most one long lesson and one Short teaser (never a backlog).

def process_channel_queue(
    channel_cfg: ChannelConfig,
    config: dict,
    stop_event: threading.Event,
    once: bool = False,
) -> None:
    client_secret_file = ROOT / config["client_secret_file"]
    processed = load_state(channel_cfg.name)

    creds = get_credentials(channel_cfg, client_secret_file)
    youtube = build_youtube_service(creds)

    # A network drop here must NOT be reported as a channel mismatch: a mismatch sets stop_event, which
    # ends the whole run (and cuts every other channel's upload in half). Only a real mismatch does that.
    for attempt in range(1, 5):
        try:
            verify_channel_binding(youtube, channel_cfg)
            break
        except NETWORK_ERRORS as exc:
            if attempt == 4:
                logging.error(
                    "Network problem while verifying channel %s (%s: %s). Skipping this channel for this run; "
                    "the other channels continue.", channel_cfg.name, type(exc).__name__, exc)
                return
            wait_seconds = 5 * attempt
            logging.warning(
                "Network problem while verifying channel %s (%s: %s). Retrying in %ss (%d/4).",
                channel_cfg.name, type(exc).__name__, exc, wait_seconds, attempt)
            if stop_event.wait(wait_seconds):
                return
        except Exception as exc:
            logging.error("Channel mismatch for %s: %s", channel_cfg.name, exc)
            stop_event.set()
            return

    logging.info("Channel worker started: %s", channel_cfg.name)
    logging.info("Watching queue: %s", channel_cfg.queue_dir)

    poll_seconds = int(config.get("processing_poll_seconds", 30))
    idle_seconds = 1 if once else int(config.get("poll_seconds", 20))

    while not stop_event.is_set():
        queue_candidates = [
            p for p in channel_cfg.queue_dir.glob("*.mp4")
            if p.name not in processed
            and is_file_stable(p)
            and _normalized_video_name(p) in ALLOWED_ROUTING_NAMES
        ]

        if not queue_candidates:
            if once:
                return
            if stop_event.wait(idle_seconds):
                break
            continue

        video_path = sorted(queue_candidates, key=_extract_batch_number)[0]

        increment_active_uploads()
        try:
            meta = read_sidecar_metadata(video_path)

            # Safety net: this worker only uploads media that belongs to ITS channel.
            routing_name = _normalized_video_name(video_path)
            rule_owner = ROUTING_RULES.get(routing_name)
            try:
                owner = infer_channel_name(video_path.with_name(routing_name), meta, config)
            except ValueError:
                owner = None
            if owner != channel_cfg.name or (rule_owner and rule_owner != channel_cfg.name):
                logging.error(
                    "Refusing to upload %s to '%s' (it belongs to '%s'). Moving it to failed.",
                    video_path.name, channel_cfg.name, owner or rule_owner or "unknown")
                move_with_sidecar(video_path, channel_cfg.failed_dir)
                processed.add(video_path.name)
                save_state(channel_cfg.name, processed)
                continue

            caption_text = read_caption_sidecar(video_path)
            body = make_channel_body(video_path, meta, channel_cfg, caption_text=caption_text)

            existing_upload_state = load_upload_state(video_path)
            video_id = existing_upload_state.get("video_id")

            if video_id:
                logging.info(
                    "Resuming processing check for [%s] %s -> %s",
                    channel_cfg.name,
                    video_path.name,
                    video_id,
                )
                final_status = wait_for_processing(youtube, video_id, poll_seconds, stop_event)
            else:
                logging.info("Uploading [%s] %s", channel_cfg.name, video_path.name)

                try:
                    video_id = upload_video(youtube, video_path, body)
                except RuntimeError as exc:
                    if "upload limit reached" in str(exc).lower():
                        logging.error("%s", exc)

                        if once:
                            stop_event.set()
                            return

                        if stop_event.wait(300):
                            return
                        continue
                    raise

                save_upload_state(
                    video_path,
                    {
                        "video_id": video_id,
                        "status": "processing",
                        "updated_at": time.time(),
                    },
                )

                if channel_cfg.name == "poetry":
                    record_poetry_upload(video_path, meta)

                try:
                    enhance_uploaded_video(youtube, video_id, video_path, meta, caption_text, channel_name=channel_cfg.name)
                except Exception as exc:
                    logging.warning("Post-upload enhancements failed for %s: %s", video_id, exc)

                final_status = wait_for_processing(youtube, video_id, poll_seconds, stop_event)

            if final_status == "succeeded":
                moved = move_with_sidecar(video_path, channel_cfg.uploaded_dir)
                clear_upload_state(video_path)
                logging.info(
                    "Uploaded OK [%s] %s -> %s",
                    channel_cfg.name,
                    moved.name,
                    video_id,
                )
                processed.add(video_path.name)
                save_state(channel_cfg.name, processed)

            elif final_status == "stopped":
                logging.info("Stopped during processing wait for %s", video_path.name)
                return

            elif final_status in ("failed", "rejected", "deleted", "timeout"):
                moved = move_with_sidecar(video_path, channel_cfg.failed_dir)
                clear_upload_state(video_path)
                logging.warning(
                    "Upload finished with status=%s [%s] %s -> %s",
                    final_status,
                    channel_cfg.name,
                    moved.name,
                    video_id,
                )
                processed.add(video_path.name)
                save_state(channel_cfg.name, processed)

            else:
                # Pending: the full API-retry cycle was exhausted without a
                # terminal status.  Track how many cycles have been attempted
                # across runs so we can eventually declare the video gone
                # rather than looping forever.
                MAX_MISSING_CYCLES = 3
                missing_cycles = existing_upload_state.get("missing_cycles", 0) + 1

                if missing_cycles >= MAX_MISSING_CYCLES:
                    moved = move_with_sidecar(video_path, channel_cfg.failed_dir)
                    clear_upload_state(video_path)
                    logging.error(
                        "Video %s missing from API after %d retry cycles. "
                        "Giving up and moving to failed: %s",
                        video_id,
                        missing_cycles,
                        moved.name,
                    )
                    processed.add(video_path.name)
                    save_state(channel_cfg.name, processed)
                else:
                    save_upload_state(
                        video_path,
                        {
                            "video_id": video_id,
                            "status": final_status,
                            "updated_at": time.time(),
                            "missing_cycles": missing_cycles,
                        },
                    )
                    logging.warning(
                        "Video %s still pending (missing cycle %d/%d); "
                        "keeping in queue for retry.",
                        video_id,
                        missing_cycles,
                        MAX_MISSING_CYCLES,
                    )
                    if stop_event.wait(120):
                        return
                    continue

        except NETWORK_ERRORS as exc:
            # Network trouble that survived the inner retries. Do not crash the worker: the file stays in
            # the queue (and a saved video_id lets the next run resume without uploading twice).
            logging.error(
                "Network problem while handling %s: %s: %s. Leaving it in the queue for the next run.",
                video_path.name, type(exc).__name__, exc)
            if once:
                return
            if stop_event.wait(60):
                return
            continue

        finally:
            decrement_active_uploads()

        # In --once mode the worker keeps going until ITS queue is empty (the empty-queue
        # check at the top of the loop returns). The router already limits a run to one long
        # tutorial + one Short teaser, so draining the queue never uploads a backlog. Returning
        # here after the first file left the second video (the tutorial) stranded in the queue.

    if once:
        return

def auth_only(channel_name: str, config: dict, channel_configs: dict[str, ChannelConfig]) -> None:
    if channel_name not in channel_configs:
        raise ValueError(f"Unknown channel: {channel_name}")

    client_secret_file = ROOT / config["client_secret_file"]
    creds = get_credentials(channel_configs[channel_name], client_secret_file, upgrade=True)
    youtube = build_youtube_service(creds)

    try:
        verify_channel_binding(youtube, channel_configs[channel_name])
    except Exception as exc:
        logging.error("Channel mismatch for %s during auth: %s", channel_name, exc)
        raise

    print(f"Authentication saved for channel '{channel_name}' at {channel_configs[channel_name].token_file}")
    print("Comments allowed:", "yes" if COMMENT_SCOPE in (creds.scopes or []) else "NO - approve every permission on the Google screen")


def setup_poetry_playlists(config: dict, channel_configs: dict[str, ChannelConfig]) -> None:
    """Create the VerseCanvas theme playlists (safe to re-run) and try to feature them on the channel homepage."""
    if "poetry" not in channel_configs:
        raise ValueError("No 'poetry' channel in config.json")

    cfg = channel_configs["poetry"]
    creds = get_credentials(cfg, ROOT / config["client_secret_file"])
    youtube = build_youtube_service(creds)
    try:
        verify_channel_binding(youtube, cfg)
    except Exception as exc:
        logging.error("Channel mismatch for poetry during playlist setup: %s", exc)
        raise

    ids: dict[str, str] = {}
    for title, description in POETRY_PLAYLISTS.items():
        ids[title] = get_or_create_playlist(youtube, title, description)
        print(f"  {title}: https://www.youtube.com/playlist?list={ids[title]}")

    # Best effort: a "Poems by theme" row on the channel homepage.  If YouTube refuses (for example the
    # homepage layout is not customised yet) add it by hand: Customize channel > Layout > Add section.
    theme_ids = [ids[t] for t in POETRY_PLAYLISTS if t != ALL_POEMS_PLAYLIST]
    section_title = "Poems by theme"
    try:
        existing = youtube.channelSections().list(part="snippet", mine=True).execute()
        titles = {(it.get("snippet") or {}).get("title") for it in existing.get("items", [])}
        if section_title in titles:
            print(f"Homepage section '{section_title}' already exists.")
        else:
            youtube.channelSections().insert(
                part="snippet,contentDetails",
                body={"snippet": {"type": "multiplePlaylists", "style": "horizontalRow", "title": section_title},
                      "contentDetails": {"playlists": theme_ids}},
            ).execute()
            print(f"Added homepage section '{section_title}'.")
    except Exception as exc:
        logging.warning("Could not add the homepage section automatically (%s). Playlists were still created.", exc)
    print("Playlist setup finished.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-channel YouTube uploader")
    parser.add_argument(
        "--auth",
        choices=["python", "poetry"],
        help="Authenticate and save token for only one channel, then exit.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process pending files once and exit when finished.",
    )
    parser.add_argument(
        "--setup-playlists",
        action="store_true",
        help="Create the VerseCanvas theme playlists (and a homepage row), then exit. Safe to re-run.",
    )
    args = parser.parse_args()

    setup_logging()
    config = load_config()
    channel_configs = load_channel_configs(config)
    ensure_base_dirs(config)

    if args.once:
        clear_all_state(channel_configs)

    if args.auth:
        auth_only(args.auth, config, channel_configs)
        return

    if args.setup_playlists:
        setup_poetry_playlists(config, channel_configs)
        return

    stop_event = threading.Event()

    def dispatcher_loop():
        logging.info("Dispatcher watching: %s", WATCH_DIR)

        while not stop_event.is_set():
            try:
                route_pending_files(config, channel_configs)
            except Exception as exc:
                logging.exception("Dispatcher error: %s", exc)

            if stop_event.wait(int(config.get("poll_seconds", 20))):
                break

    dispatcher_thread = None

    if args.once:
        # Route the next eligible batch exactly once before workers start.
        logging.info("Dispatcher watching: %s", WATCH_DIR)
        try:
            route_pending_files(config, channel_configs)
        except Exception as exc:
            logging.exception("Dispatcher error: %s", exc)
    else:
        dispatcher_thread = threading.Thread(target=dispatcher_loop, daemon=True)
        dispatcher_thread.start()

    worker_threads = []
    for channel_name, channel_cfg in channel_configs.items():
        t = threading.Thread(
            target=process_channel_queue,
            args=(channel_cfg, config, stop_event, args.once),
            daemon=True,
            name=f"worker-{channel_name}",
        )
        t.start()
        worker_threads.append(t)

    logging.info("All workers started.")
    try:
        while not stop_event.is_set():
            # In --once mode we only wait for the already-routed queue items to finish.
            if args.once and not has_queue_files(channel_configs) and get_active_uploads() == 0:
                logging.info("All uploads completed. Exiting (--once mode).")
                stop_event.set()
                break
            # Safety net: if every worker has finished but files are still queued (e.g. upload limit
            # reached), exit instead of waiting until the workflow timeout kills the run.
            if args.once and worker_threads and not any(t.is_alive() for t in worker_threads):
                logging.warning("All workers finished but files remain in the queue; exiting (--once mode).")
                stop_event.set()
                break
            time.sleep(1)
    except KeyboardInterrupt:
        logging.info("Stopping...")
        stop_event.set()

    if dispatcher_thread is not None:
        dispatcher_thread.join(timeout=5)
    for t in worker_threads:
        t.join(timeout=5)

    if args.once:
        clear_all_state(channel_configs)

    logging.info("Shutdown complete.")


if __name__ == "__main__":
    main()