#!/usr/bin/env python3
"""
poetry_love.py (enhanced)

- Fetches SHORT poems (est. narration 45s-4min, configurable) and skips poems already used
- Natural, poetic narration with edge-tts (per-stanza, concurrent, mastered) with fallbacks:
  edge-tts -> ElevenLabs -> gTTS -> pyttsx3
- Caption timing follows the real narration (measured per stanza)
- Faster first render: backgrounds pre-scaled by ffmpeg, jobs run in parallel, faster x264 preset
- Background music picked from the poetry_music folder (Pixabay music only as fallback)
- Gemini (GOOGLE_API_KEY) writes a precise caption + hashtags; saved next to the video with the poem
- Output: Desktop/Yt_Outputs (video + _post.txt/_post.json)
"""

# configure image-magick
# moviepy v2 removed change_settings. Set IMAGEMAGICK_BINARY in a cross-version-safe way.
import os
try:
    import moviepy.config as _mpcfg
    try:
        _mpcfg.IMAGEMAGICK_BINARY = r"C:\Program Files\ImageMagick-7.1.1-Q16-HDRI\magick.exe"
    except Exception:
        # If assignment fails for any reason, set env var fallback
        os.environ["IMAGEMAGICK_BINARY"] = r"C:\Program Files\ImageMagick-7.1.1-Q16-HDRI\magick.exe"
except Exception:
    # If moviepy.config cannot be imported (very old/new installs), at least export env var
    os.environ["IMAGEMAGICK_BINARY"] = r"C:\Program Files\ImageMagick-7.1.1-Q16-HDRI\magick.exe"


import re
import shutil
import subprocess
import io
import math
import time
import random
import requests
import logging
from pathlib import Path
import gc
from textblob import TextBlob
from gtts import gTTS
import pyttsx3  # offline fallback
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import asyncio
import datetime
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
try:
    import edge_tts
except Exception:
    edge_tts = None  # narration falls back to ElevenLabs / gTTS / pyttsx3

# HTTP retry utilities
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Prepare vfx fallback var for import variations
vfx_loop = None
vfx = None

# Adapted MoviePy imports for v2:
try:
    # MoviePy v2 common imports (attempt first)
    from moviepy import ImageClip, AudioFileClip, concatenate_videoclips, CompositeVideoClip, CompositeAudioClip, TextClip, VideoFileClip, vfx
except Exception:
    # Fallback to explicit submodules 
    try:
        from moviepy.video.VideoClip import ImageClip
        from moviepy.audio.io.AudioFileClip import AudioFileClip
        from moviepy.video.compositing.concatenate import concatenate_videoclips
        from moviepy.video.compositing.CompositeVideoClip import CompositeVideoClip
        from moviepy.audio.CompositeAudioClip import CompositeAudioClip
        from moviepy.video.VideoClip import TextClip, VideoFileClip
        # fallback loop fx
        from moviepy.video.fx.all import loop as vfx_loop
    except Exception:
        # final fallback: try importing common editor namespace
        try:
            import moviepy.editor as mpe
            ImageClip = mpe.ImageClip
            AudioFileClip = mpe.AudioFileClip
            concatenate_videoclips = mpe.concatenate_videoclips
            CompositeVideoClip = mpe.CompositeVideoClip
            CompositeAudioClip = mpe.CompositeAudioClip
            TextClip = mpe.TextClip
            VideoFileClip = mpe.VideoFileClip
            vfx = mpe.vfx if hasattr(mpe, "vfx") else None
        except Exception as e:
            raise RuntimeError("MoviePy import failed. Install or fix MoviePy.") from e


# ----------------- CONFIG ----------------- #
VIDEO_W, VIDEO_H = 1080, 1920      # 9:16 TikTok
FPS = 24
OUT_VIDEO = "poem_tiktok_vertical.mp4"
TMP_DIR = Path("tmp_px")
TMP_DIR.mkdir(exist_ok=True)

# Helper for loading and stripping API Keys cleanly
def clean_api_key(key_str):
    if not key_str:
        return ""
    # Strip spaces, quotes, newlines, zero-width spaces, and control characters
    cleaned = re.sub(r'[\s\'"\u200b-\u200d\ufeff]', '', key_str)
    return cleaned.strip()

# ENV keys
PIXABAY_KEY = clean_api_key(os.getenv("PIXABAY_API_KEY", ""))
ELEVEN_KEY = clean_api_key(os.getenv("ELEVEN_LAB_API_KEY", "")) or clean_api_key(os.getenv("ELEVENLABS_API_KEY", ""))
# print(f"Key found: {ELEVEN_KEY}.")
ELEVEN_VOICE_ID = os.getenv("ELEVEN_VOICE_ID") # optional; if set, used directly

# ---- Enhancement config (everything below can be overridden with environment variables) ---- #
SCRIPT_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = Path(os.getenv("POEM_OUTPUT_DIR", r"C:\Users\Jeremy\Desktop\Yt_Outputs"))

# Gemini (caption + hashtags). Key is read from the GOOGLE_API_KEY environment variable.
GEMINI_KEY = clean_api_key(os.getenv("GOOGLE_API_KEY", ""))
# Model IDs change often; set GEMINI_MODEL to pin one. Otherwise these are tried in order.
GEMINI_MODELS = [m for m in [os.getenv("GEMINI_MODEL", "").strip(),
                             "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.5-flash"] if m]

# Poem length window (estimated narration seconds, including pauses between stanzas)
MIN_POEM_SECS = float(os.getenv("POEM_MIN_SECS", "45"))
MAX_POEM_SECS = float(os.getenv("POEM_MAX_SECS", "240"))   # 4 minutes
POEM_KEYWORD = os.getenv("POEM_KEYWORD", "").strip()        # force one keyword (e.g. "love"); overrides themes
POEM_THEME = os.getenv("POEM_THEME", "").strip().lower()    # force a theme key: longing, romance, grief, night, hope
RANDOM_THEMES = os.getenv("POEM_RANDOM_THEME", "1") != "0"  # default: each run picks a random theme (set 0 to disable)

# Weekly rhythm: a long-form poem (185-240s, i.e. what POEM_MIN_SECS=185 gives) at least once every 7 days;
# every other run makes a Short that stays safely under YouTube's 3:00 Shorts limit.
POEM_FORMAT = os.getenv("POEM_FORMAT", "auto").strip().lower()     # auto | long | short
LONG_MIN_SECS = float(os.getenv("POEM_LONG_MIN_SECS", "185"))
LONG_EVERY_DAYS = int(os.getenv("POEM_LONG_EVERY_DAYS", "7"))
SHORT_MAX_SECS = float(os.getenv("POEM_SHORT_MAX_SECS", "165"))
# If you set POEM_MIN_SECS / POEM_MAX_SECS yourself for a run, that exact window is used instead of the weekly rhythm.
MANUAL_WINDOW = ("POEM_MIN_SECS" in os.environ) or ("POEM_MAX_SECS" in os.environ)
VIDEO_OVERHEAD_SECS = 4.0   # title card (1.5s) + author card (2.5s) around the narration

# Background music + render speed
MUSIC_VOLUME = float(os.getenv("POEM_MUSIC_VOLUME", "0.10"))
RENDER_PRESET = os.getenv("POEM_RENDER_PRESET", "veryfast")  # was "veryslow"
RENDER_CRF = os.getenv("POEM_RENDER_CRF", "23")
RENDER_THREADS = max(2, os.cpu_count() or 4)

# Narration pacing
STANZA_GAP_SECS = 0.9
MAX_STANZA_LINES = 6

# Safety checks
if not PIXABAY_KEY:
    raise RuntimeError("Set PIXABAY_API_KEY in env.")
if not ELEVEN_KEY:
    print("Warning: ELEVEN_LAB_API_KEY not set — script will try ElevenLabs and then fallback to offline TTS (pyttsx3) and gTTS.")

# Helper to automatically resolve output folder and counter filename
def get_next_output_path(base_dir=None, start_counter=50):
    dest_dir = Path(base_dir) if base_dir else OUTPUT_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    # .poem_counter keeps numbering going on a fresh runner, where earlier poems are not on disk
    counter_file = dest_dir / ".poem_counter"
    try:
        counter = max(start_counter, int(counter_file.read_text().strip()) + 1)
    except Exception:
        counter = start_counter
    while True:
        target_path = dest_dir / f"poem_tiktok_vertical_{counter}.mp4"
        if not target_path.exists():
            counter_file.write_text(str(counter))
            return target_path
        counter += 1

# ----------------- Logging ----------------- #
logger = logging.getLogger("poem_tiktok")
if not logger.handlers:
    h = logging.StreamHandler()
    fmt = logging.Formatter("%(asctime)s %(levelname)s - %(message)s", "%H:%M:%S")
    h.setFormatter(fmt)
    logger.addHandler(h)
logger.setLevel(logging.INFO)

# ----------------- Utilities (robust HTTP) ----------------- #
def make_session_with_retries(total_retries=4, backoff_factor=0.6, status_forcelist=(429, 500, 502, 503, 504)):
    s = requests.Session()
    retries = Retry(
        total=total_retries,
        read=total_retries,
        connect=total_retries,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
        allowed_methods=frozenset(['GET','POST'])
    )
    adapter = HTTPAdapter(max_retries=retries)
    s.mount('https://', adapter)
    s.mount('http://', adapter)
    return s

_session = make_session_with_retries()

def safe_get(url, params=None, headers=None, stream=False, timeout=20):
    """Robust GET with retries, returns Response or raises requests.HTTPError"""
    try:
        logger.debug("HTTP GET %s params=%s", url, params)
        r = _session.get(url, params=params, headers=headers, stream=stream, timeout=timeout)
        r.raise_for_status()
        return r
    except requests.HTTPError as e:
        logger.error("HTTP error while GET %s : %s", url, e)
        raise
    except requests.exceptions.SSLError as e:
        # TLS/SSL problems: give the user a hint
        raise RuntimeError("SSL/TLS error when connecting. Try updating certifi / PyOpenSSL or check your network/firewall.") from e
    except requests.exceptions.ConnectionError as e:
        # Connection reset or blocked by firewall
        raise RuntimeError("Connection error (possible firewall/proxy or network issue). Try a different network or check firewall settings.") from e

# Replace your current download_binary(...) with this one
def download_binary(url, out_path, max_retries=4, timeout=(10, 120), chunk_size=8192):
    """
    Robust download with retries, backoff and .part temporary file.
    - timeout: (connect_timeout, read_timeout) tuple
    - chunk_size: bytes per iter_content
    """
    out_path = Path(out_path)
    part_path = out_path.with_suffix(out_path.suffix + ".part")

    # avoid overwriting an already-complete file
    if out_path.exists():
        logger.info("File already exists, skipping download: %s", out_path)
        return out_path

    last_exc = None
    for attempt in range(1, max_retries + 1):
        try:
            logger.info("Downloading: %s -> %s (attempt %d/%d)", url, out_path, attempt, max_retries)
            # stream with a longer per-read timeout (read_timeout)
            r = _session.get(url, stream=True, timeout=timeout)
            r.raise_for_status()

            # Write to a .part file so partial files are ignored on failure
            with open(part_path, "wb") as f:
                for chunk in r.iter_content(chunk_size):
                    if chunk:
                        f.write(chunk)

            # Success: atomically move to final filename
            try:
                part_path.replace(out_path)
            except Exception:
                # fallback if replace fails on some platforms
                os.rename(part_path, out_path)
            logger.info("Downloaded successfully: %s", out_path)
            return out_path

        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as e:
            last_exc = e
            logger.warning("Download attempt %d failed for %s: %s", attempt, url, e)
            # clean up partial file if exists
            try:
                if part_path.exists():
                    part_path.unlink()
            except Exception:
                pass

            if attempt < max_retries:
                wait = 2 ** attempt
                logger.info("Retrying in %.1fs...", wait)
                time.sleep(wait)
                continue
            else:
                logger.error("Exceeded download retries for %s", url)
                raise

        except requests.HTTPError as e:
            # Non-retryable HTTP error (e.g. 404)
            logger.error("HTTP error downloading %s: %s", url, e)
            try:
                if part_path.exists():
                    part_path.unlink()
            except Exception:
                pass
            raise

        except Exception as e:
            logger.exception("Unexpected error downloading %s: %s", url, e)
            try:
                if part_path.exists():
                    part_path.unlink()
            except Exception:
                pass
            raise

    # if we exit loop unexpectedly
    raise last_exc or RuntimeError("Download failed for unknown reason")

# ----------------- Duration guard helpers ----------------- #
MAX_NARRATION_SECS = int(MAX_POEM_SECS)  # maximum acceptable narration length (configurable)
DEFAULT_WPM = 135         # slower, poetic pacing used for duration estimation

def estimate_duration_seconds_from_text(text, wpm=DEFAULT_WPM):
    words = len(text.split())
    return words * 60.0 / float(wpm)

def clean_poem_line(line: str) -> str:
    """
    Remove markdown-like formatting characters and extra whitespace so the narrator
    does not read underscores, asterisks, backticks, or similar noise.
    """
    if line is None:
        return ""
    line = str(line)
    line = re.sub(r"[_`*~]+", "", line)
    line = re.sub(r"\s+", " ", line)
    return line.strip()

def normalize_poem_lines(lines):
    """
    Clean lines for both display and narration.
    Keeps blank lines as stanza separators.
    """
    cleaned = []
    for ln in lines or []:
        if str(ln).strip() == "":
            cleaned.append("")
        else:
            cleaned.append(clean_poem_line(ln))
    return cleaned

def roman_numeral(n: int) -> str:
    """
    Convert 1 -> I, 2 -> II, etc.
    """
    vals = [
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
        (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
        (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ]
    out = []
    for value, sym in vals:
        while n >= value:
            out.append(sym)
            n -= value
    return "".join(out)

def split_poem_into_parts(lines, max_seconds=MAX_NARRATION_SECS, wpm=DEFAULT_WPM):
    """
    Break the poem into parts so each part stays within the estimated max narration duration.
    Returns a list of parts, where each part is a list of lines.
    """
    cleaned_lines = normalize_poem_lines(lines)
    max_words = max(1, int(max_seconds * wpm / 60.0))

    parts = []
    current = []

    def current_text(chunk):
        return " ".join([x for x in chunk if x.strip()])

    def current_duration(chunk):
        return estimate_duration_seconds_from_text(current_text(chunk), wpm=wpm)

    for line in cleaned_lines:
        # blank lines are allowed; they do not add duration
        candidate = current + [line]
        if current_duration(candidate) <= max_seconds:
            current = candidate
            continue

        # If adding this line pushes us too far, close current part first
        if current:
            parts.append(current)
            current = []

        # If the single line itself is too long, split it by words
        if line.strip():
            words = line.split()
            while words:
                piece = " ".join(words[:max_words])
                parts.append([piece])
                words = words[max_words:]
        else:
            # ignore leading blank lines between parts
            current = []

    if current:
        parts.append(current)

    # remove empty parts
    return [p for p in parts if any(x.strip() for x in p)]

def limit_poem_lines_to_duration(lines, max_seconds=MAX_NARRATION_SECS, wpm=DEFAULT_WPM):
    """
    Trim poem lines so estimated narration duration <= max_seconds.
    Returns possibly-truncated lines and a boolean flag whether we truncated.
    """
    full_text = " ".join(lines)
    est = estimate_duration_seconds_from_text(full_text, wpm=wpm)
    if est <= max_seconds:
        logger.info("Estimated narration duration %.1fs <= %.1fs (no truncation needed)", est, max_seconds)
        return lines, False

    logger.warning("Estimated narration duration %.1fs exceeds max %.1fs — truncating poem to fit", est, max_seconds)
    # Greedy keep lines until estimate fits
    kept = []
    for line in lines:
        kept.append(line)
        est2 = estimate_duration_seconds_from_text(" ".join(kept), wpm=wpm)
        if est2 > max_seconds:
            # remove last line and stop
            kept.pop()
            break
    if not kept:
        # ensure at least one line kept (truncate words instead)
        words = full_text.split()
        max_words = max(1, int(max_seconds * wpm / 60.0))
        kept = [" ".join(words[:max_words])]
    logger.info("Truncated to %d lines (estimated %.1fs)", len(kept), estimate_duration_seconds_from_text(" ".join(kept), wpm=wpm))
    return kept, True

# ----------------- Step 1: Fetch a poem ----------------- #
def fetch_poem_from_poetrydb(random=True, topic=None):
    # PoetryDB random endpoint: https://poetrydb.org/random
    if random:
        url = "https://poetrydb.org/random"
    elif topic:
        url = f"https://poetrydb.org/title/{requests.utils.quote(topic)}"
    else:
        url = "https://poetrydb.org/random"
    r = safe_get(url, timeout=15)
    items = r.json()
    poem = items[0]
    title = poem.get("title", "Untitled")
    author = poem.get("author", "Unknown")
    lines = poem.get("lines", [])
    return {"title": title, "author": author, "lines": lines}

# ----------------- Step 2: Mood analysis ----------------- #
def analyze_mood(poem_text):
    tb = TextBlob(poem_text)
    polarity = tb.sentiment.polarity
    # coarse mapping
    if polarity >= 0.3:
        return "inspiring"
    if polarity <= -0.25:
        return "melancholic"
    return "serene"

# ----------------- SSML builder (simple mood adjustments) ----------------- #
def build_ssml(poem_lines, mood):
    # Basic SSML; adjust prosody rates/pitch by mood
    if mood == "inspiring":
        rate = "medium"
        pitch = "+2%"
        emphasis = "moderate"
    elif mood == "melancholic":
        rate = "slow"
        pitch = "-2%"
        emphasis = "reduced"
    else:
        rate = "medium"
        pitch = "0%"
        emphasis = "moderate"

    ssml = ['<speak>']
    for i, line in enumerate(poem_lines):
        safe_line = clean_poem_line(line)
        if not safe_line:
            ssml.append('<break time="600ms"/>')
            continue
        ssml.append(f'<p><s><prosody rate="{rate}" pitch="{pitch}">{escape_xml(safe_line)}</prosody></s></p>')
        ssml.append('<break time="300ms"/>')
    ssml.append('</speak>')
    return "\n".join(ssml)

def escape_xml(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))

# ----------------- Step 3: Pixabay video search & improved download ----------------- #
def search_pixabay_videos(query, per_page=12, max_pages=8, attempts=3):
    """
    Search Pixabay videos but vary results across runs:
    - requests a random page (1..max_pages)
    - requests 'latest' order to favor newer media
    - increases per_page to allow more random sampling
    - shuffles results and returns list of hits (possibly empty)
    """
    import time, uuid
    pages_tried = set()
    all_hits = []
    # Try a few pages (random) in case one returns few/no hits
    for attempt in range(1, attempts + 1):
        page = random.randint(1, max_pages)
        # avoid repeating same page in this invocation
        if page in pages_tried and len(pages_tried) < max_pages:
            continue
        pages_tried.add(page)

        url = "https://pixabay.com/api/videos/"
        params = {
            "key": PIXABAY_KEY,
            "q": query,
            "per_page": per_page,
            "page": page,
            # request newest first when available
            "order": "latest",
            "safesearch": "true"
        }
        try:
            r = safe_get(url, params=params, timeout=20)
            data = r.json()
            hits = data.get("hits", []) or []
            if hits:
                # annotate hits with a stable id if missing
                for h in hits:
                    if "id" not in h:
                        h["_uuid"] = uuid.uuid4().hex
                all_hits.extend(hits)
        except Exception as e:
            logger.debug("Pixabay page %s failed: %s", page, e)
            # try another page
            time.sleep(0.2 * attempt)
            continue

        # if we already gathered enough hits, break early
        if len(all_hits) >= max(6, per_page):
            break

    # If nothing found, return empty list
    if not all_hits:
        return []

    # Shuffle and deduplicate by id/_uuid
    random.shuffle(all_hits)
    seen = set()
    unique_hits = []
    for h in all_hits:
        hid = h.get("id") or h.get("_uuid") or str(h)
        if hid in seen:
            continue
        seen.add(hid)
        unique_hits.append(h)

    return unique_hits


def choose_and_download_videos(hits, max_clips=3):
    """
    Download up to max_clips videos from hits.
    - randomizes selection of hits
    - for each hit tries sizes in order (large/medium/small)
    - writes to unique filenames (timestamp + short uuid) to avoid re-using previous files
    - returns list of downloaded paths (strings)
    """
    import time, uuid
    paths = []
    if not hits:
        logger.warning("choose_and_download_videos: no hits provided")
        return paths

    # sample more hits than needed (to allow skipping failing items) and shuffle
    candidates = list(hits)
    random.shuffle(candidates)

    # we'll try until we have max_clips or exhausted candidates
    for idx, h in enumerate(candidates):
        if len(paths) >= max_clips:
            break

        vids = h.get("videos", {}) or {}
        # ordered sizes to attempt (prefer large)
        ordered = []
        if vids.get("large"):
            ordered.append(("large", vids.get("large")))
        if vids.get("medium"):
            ordered.append(("medium", vids.get("medium")))
        if vids.get("small"):
            ordered.append(("small", vids.get("small")))

        if not ordered:
            logger.debug("Hit %d has no video sizes, skipping", idx)
            continue

        downloaded = False
        # try sizes in order; if one fails try next
        for size_name, candidate in ordered:
            url = candidate.get("url")
            if not url:
                continue
            # make unique output filename to avoid reusing same file across runs
            suffix = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"
            out = TMP_DIR / f"px_video_{idx}_{size_name}_{suffix}.mp4"

            try:
                # ensure previous partial files with same name (unlikely) are removed
                if out.exists():
                    try:
                        out.unlink()
                    except Exception:
                        pass

                download_binary(url, out, max_retries=3, timeout=(10, 160))
                # quick sanity check: file size > small threshold
                try:
                    if out.exists() and out.stat().st_size > 1024 * 16:
                        paths.append(str(out))
                        downloaded = True
                        logger.info("Downloaded and accepted: %s", out)
                        break
                    else:
                        logger.warning("Downloaded file too small or missing, discarding: %s", out)
                        try:
                            out.unlink()
                        except Exception:
                            pass
                        continue
                except Exception:
                    # still accept if download reported success
                    paths.append(str(out))
                    downloaded = True
                    break

            except Exception as e:
                logger.warning("Failed to download %s size for candidate %d: %s", size_name, idx, e)
                # remove partial file if present
                try:
                    if out.exists():
                        out.unlink()
                except Exception:
                    pass
                # try next size
                continue

        if not downloaded:
            logger.debug("All sizes failed for candidate %d — skipping this clip", idx)
            continue

    # If we still didn't get enough clips, return whatever we have (caller handles)
    if not paths:
        logger.error("choose_and_download_videos: no videos downloaded from hits")
    else:
        logger.info("choose_and_download_videos: downloaded %d clip(s)", len(paths))

    return paths


# ----------------- Step 4: (optional) Pixabay music ----------------- #
def search_pixabay_music(query):
    # Pixabay Music is less standardized in public API docs; try the /music endpoint
    url = "https://pixabay.com/api/music/"
    params = {"key": PIXABAY_KEY, "q": query, "per_page": 10}
    try:
        r = safe_get(url, params=params)
        data = r.json()
        hits = data.get("hits", [])
        if not hits:
            return None
        # Choose a track's "audio" field if available
        pick = random.choice(hits)
        audio_url = pick.get("audio") or pick.get("mp3") or pick.get("file")
        return audio_url
    except requests.HTTPError as e:
        # 404 — treat as non-critical
        logger.warning("Pixabay music search failed (not critical): %s", str(e))
        return None
    except Exception as e:
        logger.warning("Pixabay music search error (non-critical): %s", e)
        return None

# ----------------- Step 5: ElevenLabs TTS with mood gating ----------------- #
def eleven_list_voices():
    """Return list of voices or [] on auth failure (prints instructions)."""
    if not ELEVEN_KEY:
        logger.info("No ELEVEN_LAB_API_KEY set — skipping ElevenLabs voice list.")
        return []
    url = "https://api.elevenlabs.io/v1/voices"
    headers = {"xi-api-key": ELEVEN_KEY}
    try:
        r = safe_get(url, headers=headers)
        return r.json().get("voices", [])
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 401:
            logger.error("ElevenLabs returned 401 Unauthorized. Check your ELEVEN_LAB_API_KEY value.")
            logger.info('Run in PowerShell: setx ELEVEN_LAB_API_KEY "your_key_here"  (then reopen terminal)')
            return []
        else:
            logger.error("Error listing ElevenLabs voices: %s", e)
            return []

def pick_voice_for_mood(mood):
    # Prefer explicit env voice id if provided
    if ELEVEN_VOICE_ID:
        logger.info("Using ELEVEN_VOICE_ID from env.")
        return ELEVEN_VOICE_ID

    voices = eleven_list_voices()
    if not voices:
        logger.info("No voices returned from ElevenLabs; will fall back to offline/gTTS.")
        return None

    # Heuristic: try to find a voice name that matches mood
    name_candidates = {
        "inspiring": ["expressive", "alloy", "bright", "emma", "alloy_m"],
        "melancholic": ["deep", "warm", "male", "pensive"],
        "serene": ["calm", "soft", "gentle"]
    }
    names = name_candidates.get(mood, [])
    for n in names:
        for v in voices:
            if n.lower() in v.get("name", "").lower():
                return v.get("id")
    # fallback: return first available
    return voices[0].get("id")

def eleven_generate_tts(ssml_text, out_path="narration_eleven.mp3", mood="serene", max_attempts=3, backoff=1.6):
    """
    Uses the correct ElevenLabs create-speech endpoint (no /convert).
    Retries with exponential backoff for retryable errors.
    """
    if not ELEVEN_KEY:
        raise RuntimeError("No ElevenLabs API key set (ELEVEN_LAB_API_KEY).")

    voice_id = pick_voice_for_mood(mood)
    if not voice_id:
        raise RuntimeError("No ElevenLabs voice available to use.")

    # voice gating: map mood to settings (stability 0-1, similarity_boost 0-1)
    mood_settings = {
        "inspiring": {"stability": 0.45, "similarity_boost": 0.6, "model_id": "eleven_v3"},
        "melancholic": {"stability": 0.3, "similarity_boost": 0.55, "model_id": "eleven_multilingual_v2"},
        "serene": {"stability": 0.6, "similarity_boost": 0.5, "model_id": "eleven_multilingual_v2"}
    }
    settings = mood_settings.get(mood, mood_settings["serene"])

    base_url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {"xi-api-key": ELEVEN_KEY, "Content-Type": "application/json"}
    payload = {
        "text": ssml_text,
        "model_id": settings.get("model_id"),
        "voice_settings": {
            "stability": settings["stability"],
            "similarity_boost": settings["similarity_boost"]
        }
    }

    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        try:
            logger.info("Calling ElevenLabs TTS (attempt %d) voice_id=%s", attempt, voice_id)
            r = _session.post(base_url, headers=headers, json=payload, timeout=90, stream=True)
            if r.status_code == 401:
                raise RuntimeError("ElevenLabs returned 401 Unauthorized. Check your ELEVEN_LAB_API_KEY.")
            r.raise_for_status()

            # save binary stream to file
            with open(out_path, "wb") as f:
                for chunk in r.iter_content(8192):
                    if chunk:
                        f.write(chunk)
            logger.info("ElevenLabs TTS saved to: %s", out_path)
            return out_path

        except requests.HTTPError as he:
            code = None
            try:
                code = he.response.status_code
            except Exception:
                pass
            # For client errors (not auth), don't retry much
            if code and 400 <= code < 500 and code != 429:
                logger.error("ElevenLabs HTTP %s: %s", code, he.response.text[:500] if he.response is not None else he)
                raise
            wait = backoff ** attempt
            logger.warning("ElevenLabs HTTP error (retryable). Waiting %.1fs then retrying (%d/%d). Error: %s", wait, attempt, max_attempts, he)
            time.sleep(wait)
            continue
        except Exception as e:
            wait = backoff ** attempt
            logger.warning("ElevenLabs request error (attempt %d/%d): %s — retrying in %.1fs", attempt, max_attempts, e, wait)
            time.sleep(wait)
            continue

    raise RuntimeError("ElevenLabs TTS failed after retries. Check network / API key / rate limits.")

# ----------------- Fallbacks: pyttsx3 (offline) and gTTS ----------------- #
def pyttsx3_generate(text, out_path="narration_pyttsx3.wav", start_rate=180, step_rate=40, max_attempts=3, target_max_secs=MAX_NARRATION_SECS):
    """
    Offline TTS using pyttsx3, but with automatic rate escalation if produced audio is too long.
    - start_rate: initial speech rate (SAPI units)
    - step_rate: increment if duration too long
    - max_attempts: how many times to regenerate with higher rate
    - target_max_secs: target maximum allowed duration for narration
    Returns path to generated wav or None on failure.
    """
    try:
        attempt = 0
        rate = start_rate
        last_out = None
        while attempt < max_attempts:
            attempt += 1
            try:
                logger.info("pyttsx3 save attempt %d with rate %d", attempt, rate)
                engine = pyttsx3.init()
                # set voice rate
                try:
                    engine.setProperty('rate', rate)
                except Exception:
                    logger.debug("Failed to set pyttsx3 rate property")
                engine.save_to_file(text, out_path)
                engine.runAndWait()
            except Exception as e:
                logger.error("pyttsx3 save attempt %d failed: %s", attempt, e)
                return None

            # measure duration using MoviePy's AudioFileClip (fast)
            try:
                clip = AudioFileClip(out_path)
                dur = clip.duration
                clip.close()
            except Exception:
                # if measuring fails, accept the file
                logger.warning("Could not measure pyttsx3 output duration, returning produced file")
                return out_path

            logger.info("pyttsx3 produced duration %.2fs with rate %d (attempt %d)", dur, rate, attempt)
            last_out = out_path
            if dur <= target_max_secs:
                return out_path
            # else increase rate and retry
            rate += step_rate
        # If we get here, attempts exhausted but still long: warn and return last_out
        logger.warning("Narration still long (%.1fs) after %d attempts. Using the last generated file.", dur, max_attempts)
        return last_out
    except Exception as e:
        logger.error("pyttsx3 offline TTS failed entirely: %s", e)
        return None

def gtts_generate(text, out_path="narration_gtts.mp3", lang="en", retries=3):
    """Network-based gTTS with retries. Returns path or raises."""
    last_exc = None
    for attempt in range(1, retries+1):
        try:
            logger.info("gTTS attempt %d/%d", attempt, retries)
            tts = gTTS(text, lang=lang)
            tts.save(out_path)
            logger.info("gTTS saved to: %s", out_path)
            return out_path
        except Exception as e:
            logger.warning("gTTS attempt %d failed: %s", attempt, e)
            last_exc = e
            time.sleep(1.5 * attempt)
    logger.error("gTTS failed after %d attempts", retries)
    raise RuntimeError("gTTS failed after retries") from last_exc

# ----------------- Video processing helpers ----------------- #
def crop_resize_center_to_vertical(clip, target_w=VIDEO_W, target_h=VIDEO_H):
    # Ensure clip fills target area, crop center
    # Scale up so both dimensions >= target
    scale_w = target_w / clip.w
    scale_h = target_h / clip.h
    scale = max(scale_w, scale_h)
    new_w, new_h = int(clip.w * scale), int(clip.h * scale)
    clip_resized = clip.resize(newsize=(new_w, new_h))
    # center crop
    x1 = (new_w - target_w) // 2
    y1 = (new_h - target_h) // 2
    try:
        return clip_resized.crop(x1=x1, y1=y1, width=target_w, height=target_h)
    except Exception:
        return clip_resized.resize((target_w, target_h))

# ----------------- Helper: multi-method trim ----------------- #
def _trim_clip_to_duration(clip, duration):
    """
    Trim or set duration using many possible method names to handle MoviePy API differences.
    Returns a clip of the requested duration (or best-effort).
    """
    # Try common trimming methods in order of preference
    try:
        if hasattr(clip, "subclip"):
            return clip.subclip(0, duration)
    except Exception:
        pass
    try:
        if hasattr(clip, "subclipped"):
            return clip.subclipped(0, duration)
    except Exception:
        pass
    try:
        if hasattr(clip, "with_duration"):
            return clip.with_duration(duration)
    except Exception:
        pass
    try:
        if hasattr(clip, "set_duration"):
            return clip.set_duration(duration)
    except Exception:
        pass
    # last resort: return clip (caller must handle)
    return clip

# ---------- MoviePy Stream-group monkey-patch ---------- #
def _patch_moviepy_for_stream_groups():
    """
    Monkey-patch MoviePy's ffmpeg_parse_infos to handle newer FFmpeg output that
    wraps streams inside 'Stream group' blocks (e.g. tmcd timecode tracks).

    Newer FFmpeg may output:
        Stream group #0:0[0x2]: Track Reference:
            Stream #0:0[0x1](und): Video: h264 ...
    MoviePy's regex expects plain:
        Stream #0:0(und): Video: h264 ...

    The patch flattens those blocks and strips [0xN] tokens before MoviePy parses.
    """
    import re as _re
    try:
        import moviepy.video.io.ffmpeg_reader as _ffr
        if getattr(_ffr, "_stream_group_patch_applied", False):
            return  # already patched

        _orig_fn = _ffr.ffmpeg_parse_infos

        def _fixed_parse_infos(filename, *args, **kwargs):
            probe = subprocess.run(
                ["ffmpeg", "-i", filename],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
            )
            infos = probe.stderr.decode("utf8", errors="ignore")

            if "Stream group" in infos:
                lines = infos.splitlines()
                out_lines = []
                in_group = False
                for line in lines:
                    if _re.match(r"[ 	]*Stream group #", line):
                        in_group = True   # drop the group-header line
                        continue
                    if in_group:
                        stripped = line.lstrip()
                        if stripped.startswith("Stream #"):
                            # De-indent and strip the [0xN] group-index token
                            flat = _re.sub(
                                r"(Stream #\d+:\d+)\[0x[0-9a-fA-F]+\]",
                                r"",
                                stripped,
                            )
                            out_lines.append("  " + flat)
                            continue
                        # Exit group when indentation drops back to top level
                        if line and not line.startswith("    "):
                            in_group = False
                            out_lines.append(line)
                        # else: metadata lines inside group — skip
                    else:
                        out_lines.append(line)
                infos = "".join(out_lines)

            # Feed cleaned infos to MoviePy's own parser class
            try:
                parser_cls = getattr(_ffr, "FFmpegInfosParser", None)
                if parser_cls is not None:
                    return parser_cls(
                        infos, filename,
                        fps_source=kwargs.get("fps_source", "tbr"),
                        check_duration=kwargs.get("check_duration", True),
                        decode_file=kwargs.get("decode_file", False),
                    ).parse()
            except Exception:
                pass  # fall through to original as last resort

            return _orig_fn(filename, *args, **kwargs)

        _ffr.ffmpeg_parse_infos = _fixed_parse_infos
        _ffr._stream_group_patch_applied = True
        logger.info("MoviePy ffmpeg_parse_infos patched for Stream group compatibility.")
    except Exception as exc:
        logger.warning("Could not patch MoviePy ffmpeg_parse_infos: %s", exc)


# Apply the patch immediately (function defined above, so this is safe)
_patch_moviepy_for_stream_groups()


# ----------------- Video sanitiser (strips tmcd/timecode tracks that break MoviePy) ----------------- #
def _has_stream_group(filepath: str) -> bool:
    """Return True if 'ffmpeg -i <filepath>' stderr contains a Stream group block."""
    try:
        r = subprocess.run(["ffmpeg", "-i", filepath], capture_output=True)
        return b"Stream group" in r.stderr
    except Exception:
        return False


def sanitize_video(path: str) -> str:
    """
    Re-mux with FFmpeg to strip the tmcd timecode track / Stream group that
    confuses MoviePy's ffmpeg_parse_infos regex.

    Uses -write_tmcd 0 to suppress the timecode track reference at the muxer
    level. The MoviePy patch above is a belt-and-suspenders fallback for any
    file the remux still can't fully clean.

    Returns path to the sanitised file, or the original if remuxing fails.
    """
    out = path.replace(".mp4", "_clean.mp4")

    # Reuse cached file only if it is actually clean
    if os.path.exists(out):
        if not _has_stream_group(out):
            return out
        try:                      # stale/broken cache — delete and redo
            os.remove(out)
        except OSError:
            pass

    cmd = [
        "ffmpeg", "-y",
        "-i", path,
        "-map", "0:v:0",      # video stream only
        "-map", "0:a?",       # audio if present, silent skip otherwise
        "-c", "copy",
        "-write_tmcd", "0",   # suppress timecode track + its track-reference group
        out,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True)
        if result.returncode == 0 and os.path.exists(out):
            if not _has_stream_group(out):
                logger.info("sanitize_video: clean remux OK — %s", out)
            else:
                logger.warning(
                    "sanitize_video: Stream group still present in %s after remux — "
                    "MoviePy patch will handle it at parse time.", out
                )
            return out
        else:
            logger.warning(
                "sanitize_video: FFmpeg remux failed for %s. stderr: %s",
                path, result.stderr.decode(errors="replace")[:300]
            )
    except Exception as exc:
        logger.warning("sanitize_video: could not run FFmpeg for %s: %s", path, exc)
    return path


# ----------------- Robust clip preparation (fixes subclip/loop issues) ----------------- #
def prepare_clips_for_duration(video_paths, target_w=VIDEO_W, target_h=VIDEO_H, per_clip=5.0, fps=FPS):
    """
    Robustly prepare a list of video clips for concatenation:
    - ensures each clip is >= per_clip (loops short clips)
    - trims clips longer than per_clip using many fallback names
    - crops & resizes to fill target_w x target_h (center crop)
    Returns list of prepared clips.
    """
    prepared = []
    for p in video_paths:
        clean_p = sanitize_video(p)
        v = VideoFileClip(clean_p)

        # Skip tiny/broken clips
        try:
            if getattr(v, "duration", 0) < 0.1 or getattr(v, "h", 0) < 8:
                logger.warning("Skipping tiny/broken clip %s (dur=%s h=%s)", p, getattr(v, "duration", None), getattr(v, "h", None))
                try:
                    v.close()
                except Exception:
                    pass
                continue
        except Exception:
            pass

        # ---------- LOOP / extend clip to per_clip ----------
        if v.duration < per_clip:
            looped = None
            # Try v.loop(duration=...) if available
            try:
                if hasattr(v, "loop"):
                    looped = v.loop(duration=per_clip)
            except Exception:
                looped = None

            # Try vfx.loop (if vfx imported)
            if looped is None:
                try:
                    if vfx is not None and hasattr(vfx, "loop"):
                        looped = vfx.loop(v, duration=per_clip)
                except Exception:
                    looped = None

            # Try vfx_loop fallback variable
            if looped is None and 'vfx_loop' in globals() and callable(globals()['vfx_loop']):
                try:
                    looped = globals()['vfx_loop'](v, duration=per_clip)
                except Exception:
                    looped = None

            # If no looping method works, repeat clip by concatenation and then trim
            if looped is None:
                nloops = max(1, math.ceil(per_clip / max(v.duration, 0.1)))
                pieces = [v] * nloops
                try:
                    concat = concatenate_videoclips(pieces, method="compose")
                    looped = _trim_clip_to_duration(concat, per_clip)
                except Exception:
                    # final fallback: set_duration (if available)
                    try:
                        looped = v.set_duration(per_clip)
                    except Exception:
                        looped = v  # give up, still may be shorter
            v = looped
        else:
            # Clip long enough: trim using whatever method exists
            v = _trim_clip_to_duration(v, per_clip)

        # ---------- RESIZE & CENTER-CROP (skipped when ffmpeg already pre-scaled the clip) ----------
        try:
            if int(v.w) == int(target_w) and int(v.h) == int(target_h):
                v_cropped = v
            else:
                scale_w = target_w / v.w
                scale_h = target_h / v.h
                scale = max(scale_w, scale_h)
                new_w, new_h = int(v.w * scale), int(v.h * scale)
                v_resized = v.resize(newsize=(new_w, new_h))
                x1 = max(0, (new_w - target_w) // 2)
                y1 = max(0, (new_h - target_h) // 2)
                try:
                    v_cropped = v_resized.crop(x1=x1, y1=y1, width=target_w, height=target_h)
                except Exception:
                    v_cropped = v_resized.resize((target_w, target_h))
        except Exception:
            try:
                v_cropped = v.resize((target_w, target_h))
            except Exception:
                v_cropped = v  # give up

        # ---------- ENSURE FPS & DURATION setters (fallbacks) ----------
        try:
            if hasattr(v_cropped, "set_fps"):
                v_cropped = v_cropped.set_fps(fps)
            elif hasattr(v_cropped, "with_fps"):
                v_cropped = v_cropped.with_fps(fps)
        except Exception:
            pass

        try:
            # Ensure duration is exactly per_clip if possible
            if hasattr(v_cropped, "set_duration"):
                v_cropped = v_cropped.set_duration(per_clip)
            elif hasattr(v_cropped, "with_duration"):
                v_cropped = v_cropped.with_duration(per_clip)
            else:
                v_cropped = _trim_clip_to_duration(v_cropped, per_clip)
        except Exception:
            pass

        # --- ensure clip has no problematic mask and exact size (defensive) ---
        try:
            # force exact expected size (defensive)
            if hasattr(v_cropped, "resize"):
                try:
                    v_cropped = v_cropped.resize((target_w, target_h))
                except Exception:
                    pass
        except Exception:
            pass

        # remove any existing mask to avoid broken implicit masks
        try:
            if hasattr(v_cropped, "without_mask"):
                v_cropped = v_cropped.without_mask()
            else:
                v_cropped.mask = None
        except Exception:
            # ignore if not possible
            pass

        # ensure positional anchor is center to avoid negative slicing later
        try:
            if hasattr(v_cropped, "set_position"):
                v_cropped = v_cropped.set_position(("center", "center"))
            elif hasattr(v_cropped, "with_position"):
                v_cropped = v_cropped.with_position(("center", "center"))
        except Exception:
            pass

        prepared.append(v_cropped)

    return prepared

# ----------------- Helper: render text to transparent PNG using Pillow ----------------- #
def make_text_image(text, out_path, width, fontsize=54, font_path=None, color="white", padding=40, bg=(0,0,0,0), max_height=None, min_fontsize=18):
    """
    Render multiline `text` into a transparent PNG at given `width` using Pillow.
    - out_path: path to save PNG
    - width: pixel width (we use 90% of VIDEO_W later)
    - font_path: optional path to .ttf font (defaults to Arial on Windows if available, else Pillow default)
    - padding: inner padding in px
    - bg: RGBA background tuple (default transparent)
    - max_height: if set, reduce fontsize until the image height <= max_height
    - min_fontsize: smallest allowed font size when shrinking to fit
    Returns out_path.
    """
    # choose font loader
    def _load_font(sz):
        try:
            if font_path and os.path.exists(font_path):
                return ImageFont.truetype(font_path, sz)
            arial = r"C:\Windows\Fonts\arial.ttf"
            if os.path.exists(arial):
                return ImageFont.truetype(arial, sz)
            return ImageFont.load_default()
        except Exception:
            return ImageFont.load_default()

    # Helper to measure text width/height for a given font
    def _measure_text(draw_obj, text_line, font_obj):
        # prefer textbbox if available
        if hasattr(draw_obj, "textbbox"):
            bbox = draw_obj.textbbox((0,0), text_line, font=font_obj)
            w = bbox[2] - bbox[0]
            h = bbox[3] - bbox[1]
            return w, h
        # fallback to font.getsize
        if hasattr(font_obj, "getsize"):
            return font_obj.getsize(text_line)
        # ultimate fallback to textsize (older Pillow)
        return draw_obj.textsize(text_line, font=font_obj)

    current_fontsize = fontsize
    while True:
        font = _load_font(current_fontsize)
        dummy_img = Image.new("RGBA", (10,10))
        draw_dummy = ImageDraw.Draw(dummy_img)

        # Basic greedy wrap
        words = text.split()
        lines = []
        cur = ""
        for w in words:
            test = cur + (" " if cur else "") + w
            tw, th = _measure_text(draw_dummy, test, font)
            if tw + 2*padding > width and cur:
                lines.append(cur)
                cur = w
            else:
                cur = test
        if cur:
            lines.append(cur)

        # compute height
        _, line_height = _measure_text(draw_dummy, "Ay", font)
        height = line_height * len(lines) + padding * 2

        # If a max_height is set and the rendered image is too tall, reduce fontsize and retry
        if max_height and height > max_height and current_fontsize > min_fontsize:
            current_fontsize = max(min_fontsize, current_fontsize - 4)
            continue

        # Build the image
        img = Image.new("RGBA", (width, max(height, 1)), color=bg)
        draw = ImageDraw.Draw(img)
        y = padding
        for line in lines:
            w, h = _measure_text(draw, line, font)
            x = (width - w) // 2
            draw.text((x, y), line, font=font, fill=color)
            y += line_height

        img.save(out_path)
        return out_path

# ----------------- Compatibility helper: ensure clip duration ----------------- #
def ensure_clip_duration(clip, duration):
    """
    Set a clip's duration in a cross-version-safe way.
    Tries: set_duration -> with_duration -> subclip(0,duration) -> type(clip).with_duration -> return clip unchanged.
    """
    try:
        if hasattr(clip, "set_duration"):
            return clip.set_duration(duration)
    except Exception:
        pass
    try:
        if hasattr(clip, "with_duration"):
            return clip.with_duration(duration)
    except Exception:
        pass
    try:
        if hasattr(clip, "subclip"):
            return clip.subclip(0, duration)
    except Exception:
        pass
    try:
        if hasattr(type(clip), "with_duration"):
            return type(clip).with_duration(clip, duration)
    except Exception:
        pass
    return clip

# ----------------- Compatibility helper: ensure clip position ----------------- #
def ensure_clip_start(clip, start):
    """
    Cross-version-safe: try set_start -> with_start -> type(clip).with_start -> fallback set attribute.
    Returns the clip (possibly a wrapped/modified clip).
    """
    try:
        if hasattr(clip, "set_start"):
            return clip.set_start(start)
    except Exception:
        pass
    try:
        if hasattr(clip, "with_start"):
            return clip.with_start(start)
    except Exception:
        pass
    try:
        # Some MoviePy variants implement with_start as a classmethod
        if hasattr(type(clip), "with_start"):
            return type(clip).with_start(clip, start)
    except Exception:
        pass
    try:
        # Last resort: set attribute (some internals read clip.start)
        clip.start = start
    except Exception:
        pass
    return clip


def ensure_clip_position(clip, pos):
    """
    Set a clip's position in a cross-version-safe way.
    Tries: set_position -> set_pos -> with_position -> with_pos -> type(clip).with_position -> return clip unchanged.
    """
    try:
        if hasattr(clip, "set_position"):
            return clip.set_position(pos)
    except Exception:
        pass
    try:
        if hasattr(clip, "set_pos"):
            return clip.set_pos(pos)
    except Exception:
        pass
    try:
        if hasattr(clip, "with_position"):
            return clip.with_position(pos)
    except Exception:
        pass
    try:
        if hasattr(clip, "with_pos"):
            return clip.with_pos(pos)
    except Exception:
        pass
    try:
        if hasattr(type(clip), "with_position"):
            return type(clip).with_position(clip, pos)
    except Exception:
        pass
    return clip

def ensure_clip_audio(clip, audio):
    """
    Attach audio to a clip in a cross-version-safe way.
    Tries: set_audio -> with_audio -> type(clip).with_audio -> return clip unchanged.
    """
    try:
        if hasattr(clip, "set_audio"):
            return clip.set_audio(audio)
    except Exception:
        pass
    try:
        if hasattr(clip, "with_audio"):
            return clip.with_audio(audio)
    except Exception:
        pass
    try:
        if hasattr(type(clip), "with_audio"):
            return type(clip).with_audio(clip, audio)
    except Exception:
        pass
    return clip

def split_into_stanzas(lines):
    """
    Split poem lines into stanzas on blank-line separators.
    Returns list of stanza text (each stanza is a single string).
    """
    stanzas = []
    cur = []
    for ln in lines:
        if ln.strip() == "":
            if cur:
                stanzas.append("\n".join(cur).strip())
                cur = []
        else:
            cur.append(ln)
    if cur:
        stanzas.append("\n".join(cur).strip())
    # remove empty stanzas
    return [s for s in stanzas if s.strip()]

# --- Defensive helpers to avoid zero-size mask slices in CompositeVideoClip ---
import numpy as _np
from PIL import Image as _PILImage

def remove_mask_defensive(clip):
    """
    Ensure clip.mask exists and matches clip size & duration (best-effort).
    If mask already exists, return clip unchanged.
    """
    try:
        if clip is None:
            return clip
        # If clip already has mask, return
        if getattr(clip, "mask", None) is not None:
            return clip

        # Determine size and duration
        w = getattr(clip, "w", None)
        h = getattr(clip, "h", None)
        if w is None or h is None:
            if hasattr(clip, "size"):
                w, h = clip.size
        if w is None or h is None:
            return clip

        dur = getattr(clip, "duration", None) or getattr(clip, "end", None) or None
        if dur is None:
            try:
                dur = float(clip.duration)
            except Exception:
                dur = None

        # Build white mask image (L mode) and convert to ImageClip with ismask=True
        try:
            mask_img = _PILImage.new("L", (max(1,int(w)), max(1,int(h))), color=255)
            mask_arr = _np.asarray(mask_img)
            mask_clip = ImageClip(mask_arr, ismask=True)
            if dur:
                try:
                    mask_clip = ensure_clip_duration(mask_clip, dur)
                except Exception:
                    try:
                        mask_clip = mask_clip.set_duration(dur)
                    except Exception:
                        pass
            clip.mask = mask_clip
        except Exception:
            # if anything goes wrong, don't block; return clip as-is
            return clip
        return clip
    except Exception:
        return clip


def clamp_y_for_clip(y, clip_h):
    """Clamp a numeric y to allowable range so the clip is never entirely outside vertically."""
    min_top = -max(0, int(clip_h) - 1)
    max_top = max(0, VIDEO_H - 1)
    try:
        yv = int(y)
    except Exception:
        return max(min_top, min(max_top, 0))
    return max(min_top, min(yv, max_top))

def clamp_position_callable(pos_fn, clip_h):
    """
    Wraps a position callable so the y returned is clamped to avoid fully-outside (zero-height) mask slices.
    Expects pos_fn(t) -> ("center", int(y)).
    """
    def wrapped(t):
        try:
            x, y = pos_fn(t)
            min_top = -max(0, int(clip_h) - 1)
            max_top = max(0, VIDEO_H - 1)
            y = int(max(min_top, min(y, max_top)))
            return (x, y)
        except Exception:
            # fallback safe position
            return ("center", int(VIDEO_H * 0.65))
    return wrapped

def load_logo_clip(logo_name: str, duration: float, max_w:int = 220, margin: int = 12):
    """
    Load your logo file, resize to reasonable width, return ImageClip positioned bottom-left with provided duration.
    Returns None if file not present.
    """
    try:
        logo_path = Path(logo_name)
        if not logo_path.exists():
            logger.warning("Logo file not found: %s", logo_name)
            return None
        clip = ImageClip(str(logo_path))
        # scale to max_w
        try:
            w = getattr(clip, "w", clip.size[0])
            if w > max_w:
                clip = clip.resize(width=max_w)
        except Exception:
            pass
        # duration and position
        clip = ensure_clip_duration(clip, duration)
        # bottom-left with small margin (some MoviePy accept ("left","bottom") with offsets)
        try:
            clip = ensure_clip_position(clip, (margin, VIDEO_H - getattr(clip, "h", clip.size[1]) - margin))
        except Exception:
            # fallback position callable
            clip = ensure_clip_position(clip, ("left", "bottom"))
        try:
            # set subtle transparency if available
            if hasattr(clip, "set_opacity"):
                clip = clip.set_opacity(0.72)
        except Exception:
            pass
        # remove mask if any
        try:
            clip = remove_mask_defensive(clip)
        except Exception:
            pass
        return clip
    except Exception as e:
        logger.warning("Failed to load logo clip: %s", e)
        return None

def load_center_background_logo_clip(
    logo_name: str,
    duration: float,
    opacity: float = 0.12,
    target_w_pct: float = 0.98,
    target_h_pct: float = 0.42,
    blur_radius: int = 2
):
    """
    Logo style that sits in the middle/background layer.
    It is resized with aspect ratio preserved, softened, and made semi-transparent.
    """
    try:
        logo_path = Path(logo_name)
        if not logo_path.exists():
            logger.warning("Logo file not found: %s", logo_name)
            return None

        src = TMP_DIR / "logo_center_src.png"
        processed = TMP_DIR / "logo_center_processed.png"
        blurred = TMP_DIR / "logo_center_blurred.png"

        # Remove near-white background first
        _strip_white_background(str(logo_path), str(src), fuzz=18)

        im = Image.open(str(src)).convert("RGBA")
        alpha = im.split()[-1]
        bbox = alpha.getbbox()
        if bbox:
            im = im.crop(bbox)

        # Resize while keeping aspect ratio
        target_w = int(VIDEO_W * target_w_pct)
        target_h = int(VIDEO_H * target_h_pct)
        cur_w, cur_h = im.size
        if cur_w <= 0 or cur_h <= 0:
            return None

        scale = min(target_w / float(cur_w), target_h / float(cur_h))
        new_w = max(1, int(round(cur_w * scale)))
        new_h = max(1, int(round(cur_h * scale)))
        im = im.resize((new_w, new_h), resample=Image.LANCZOS)

        # soften it so it does not block text
        try:
            im = im.filter(ImageFilter.GaussianBlur(radius=blur_radius))
        except Exception:
            pass

        # reduce alpha a bit more
        try:
            a = im.getchannel("A")
            a = a.point(lambda p: int(p * 0.55))
            im.putalpha(a)
        except Exception:
            pass

        im.save(str(blurred))

        clip = ImageClip(str(blurred))
        clip = ensure_clip_duration(clip, duration)
        clip = ensure_clip_position(clip, ("center", "center"))

        try:
            if hasattr(clip, "set_opacity"):
                clip = clip.set_opacity(opacity)
        except Exception:
            pass

        # keep alpha intact; do not remove mask here
        return clip

    except Exception as e:
        logger.warning("Failed to create center background logo clip: %s", e)
        return None
    
# --- Helpers for title/author/transparent logo ---
from PIL import Image, ImageDraw, ImageFont

def _make_title_image(title_text: str, out_path: str, width:int, fontsize:int=72, padding:int=30, color=(255,255,255)):
    """
    Render TITLE centered and underlined into a transparent PNG.
    """
    try:
        # choose font (fall back to default)
        try:
            font = ImageFont.truetype("arial.ttf", fontsize)
        except Exception:
            font = ImageFont.load_default()

        # simple wrap by words to fit width
        words = title_text.split()
        lines = []
        cur = ""
        dummy = ImageDraw.Draw(Image.new("RGBA", (10,10)))
        for w in words:
            test = (cur + " " + w).strip() if cur else w
            tw, th = dummy.textsize(test, font=font)
            if tw + padding*2 > width and cur:
                lines.append(cur)
                cur = w
            else:
                cur = test
        if cur:
            lines.append(cur)

        # compute text block size
        line_heights = [dummy.textsize(l, font=font)[1] for l in lines]
        line_h = max(1, int(sum(line_heights)/len(line_heights)))
        text_h = line_h * len(lines)
        img_h = text_h + padding*2 + 10
        img_w = width

        img = Image.new("RGBA", (img_w, img_h), (0,0,0,0))
        draw = ImageDraw.Draw(img)
        y = padding
        for ln in lines:
            tw, th = draw.textsize(ln, font=font)
            x = (img_w - tw) // 2
            draw.text((x, y), ln, font=font, fill=color)
            y += line_h

        # draw underline under the whole block (just below last line)
        underline_y = y + 6
        underline_margin = 20
        ux0 = underline_margin
        ux1 = img_w - underline_margin
        u_thickness = max(2, int(fontsize * 0.06))
        draw.line((ux0, underline_y, ux1, underline_y), fill=color, width=u_thickness)

        # trim transparent edges
        if img.mode in ("RGBA", "LA"):
            alpha = img.split()[-1]
            bbox = alpha.getbbox()
            if bbox:
                img = img.crop(bbox)

        img.save(out_path)
        return out_path
    except Exception:
        # fallback blank transparent
        Image.new("RGBA", (width, max(80, padding*2+10)), (0,0,0,0)).save(out_path)
        return out_path


def _strip_white_background(src_path: str, dst_path: str, fuzz: int = 12):
    """
    Make near-white pixels transparent. Saves a new PNG. fuzz 0..255 controls tolerance.
    """
    try:
        img = Image.open(src_path).convert("RGBA")
        datas = img.getdata()
        newdata = []
        for item in datas:
            r,g,b,a = item
            # if near-white, make transparent
            if r >= 255 - fuzz and g >= 255 - fuzz and b >= 255 - fuzz:
                newdata.append((255,255,255,0))
            else:
                newdata.append((r,g,b,a))
        img.putdata(newdata)
        img.save(dst_path)
        return dst_path
    except Exception:
        # fallback: copy file
        try:
            Image.open(src_path).convert("RGBA").save(dst_path)
            return dst_path
        except Exception:
            return src_path


def safe_close_clip(clip):
    """
    Best-effort close for MoviePy clips/readers to avoid dangling ffmpeg processes.
    Accepts None silently.
    """
    if clip is None:
        return
    try:
        # preferred API
        clip.close()
    except Exception:
        # best-effort lower-level closes (some MoviePy versions)
        try:
            if hasattr(clip, "reader") and clip.reader is not None:
                try:
                    clip.reader.close()
                except Exception:
                    pass
            if hasattr(clip, "audio") and clip.audio is not None:
                try:
                    if hasattr(clip.audio, "close"):
                        clip.audio.close()
                    elif hasattr(clip.audio, "reader"):
                        clip.audio.reader.close_proc()
                except Exception:
                    pass
        except Exception:
            pass
    # last resort: try to kill proc attributes if present (very defensive)
    try:
        proc = getattr(getattr(clip, "reader", None), "proc", None)
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
    except Exception:
        pass

def assemble_video(video_paths, narration_path, music_path=None, poem_lines=None, out_path=OUT_VIDEO, *, poem_title=None, poem_author=None, stanza_timings=None):
    """
    Assemble background video clips, overlay stanza clips that scroll up while the narrator reads,
    attach audio, and write final file.

    This replacement includes explicit cleanup/close of MoviePy resources on completion
    to avoid Windows handle/ffmpeg reader destructor errors.
    """
    narr_audio = None
    prepared_clips = []
    background = None
    final = None

    # config for title/author/logo
    TITLE_DUR = 1.5        # seconds to show title before narration
    AUTHOR_DUR = 2.5       # seconds to show author after narration
    LOGO_FILENAME = "versecanvas.png"
    TITLE_FONT_SIZE = 92
    AUTHOR_FONT_SIZE = 48
    # how large the logo should be as fraction of video width (tweak to taste)
    LOGO_DIAM_PCT = 0.12  # increased from 0.07 for better visibility

    # --- small nested helpers (kept local so we don't modify other modules) ---
    def _make_underlined_title_image(title_text: str, out_path: str, width: int, fontsize: int = 72, padding: int = 30, color=(255, 255, 255)):
        """Render TITLE centered and underlined into a transparent PNG (returns out_path)."""
        try:
            try:
                font = ImageFont.truetype("arial.ttf", fontsize)
            except Exception:
                font = ImageFont.load_default()

            # naive word-wrap
            words = title_text.split()
            lines = []
            cur = ""
            dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))

            def _measure(text):
                try:
                    bbox = dummy.textbbox((0, 0), text, font=font)
                    return bbox[2] - bbox[0], bbox[3] - bbox[1]
                except Exception:
                    return dummy.textsize(text, font=font)

            for w in words:
                test = (cur + " " + w).strip() if cur else w
                tw, th = _measure(test)
                if tw + padding * 2 > width and cur:
                    lines.append(cur)
                    cur = w
                else:
                    cur = test
            if cur:
                lines.append(cur)

            # compute block size
            _, h_single = _measure("Ay")
            line_h = max(1, int(h_single * 1.05))
            text_h = line_h * len(lines)
            img_h = text_h + padding * 2 + 14
            img_w = width

            # build shadowed title on transparent canvas
            img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
            shadow_layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
            shadow_draw = ImageDraw.Draw(shadow_layer)
            draw = ImageDraw.Draw(img)

            y = padding
            for ln in lines:
                tw, th = _measure(ln)
                x = (img_w - tw) // 2

                # deep shadow: draw several offsets, then blur slightly
                shadow_color = (0, 0, 0, 220)
                for dx, dy in [(6, 6), (4, 4), (2, 2)]:
                    shadow_draw.text((x + dx, y + dy), ln, font=font, fill=shadow_color)

                draw.text((x, y), ln, font=font, fill=color)
                y += line_h

            try:
                shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=3))
                img = Image.alpha_composite(shadow_layer, img)
            except Exception:
                # if blur fails, keep the hard shadow layer as-is
                img = Image.alpha_composite(shadow_layer, img)

            underline_y = y + 6
            u_thickness = max(2, int(fontsize * 0.06))
            draw = ImageDraw.Draw(img)
            draw.line((20, underline_y, img_w - 20, underline_y), fill=color, width=u_thickness)

            # trim transparent edges
            if img.mode in ("RGBA", "LA"):
                alpha = img.split()[-1]
                bbox = alpha.getbbox()
                if bbox:
                    img = img.crop(bbox)

            img.save(out_path)
            return out_path
        except Exception:
            # fallback transparent
            Image.new("RGBA", (width, max(80, padding * 2 + 10)), (0, 0, 0, 0)).save(out_path)
            return out_path

    def _make_transparent_logo(src: str, dst: str, fuzz: int = 18):
        """
        Convert near-white background to transparent and save to dst.
        Very fast tolerant method: any pixel with r,g,b >= 255-fuzz becomes fully transparent.
        """
        try:
            im = Image.open(src).convert("RGBA")
            datas = im.getdata()
            newdata = []
            for (r, g, b, a) in datas:
                if r >= 255 - fuzz and g >= 255 - fuzz and b >= 255 - fuzz:
                    newdata.append((255, 255, 255, 0))
                else:
                    newdata.append((r, g, b, a))
            im.putdata(newdata)
            im.save(dst)
            return dst
        except Exception:
            # fallback: copy as RGBA
            try:
                Image.open(src).convert("RGBA").save(dst)
                return dst
            except Exception:
                return src

    def _make_center_background_logo_clip(logo_name: str, duration: float, opacity: float = 0.12, target_w_pct: float = 0.98, target_h_pct: float = 0.42, blur_radius: int = 2):
        """
        Logo style that sits in the middle/background layer.
        It is resized with aspect ratio preserved, softened, and made semi-transparent.
        """
        try:
            from PIL import ImageFilter

            logo_path = Path(logo_name)
            if not logo_path.exists():
                logger.warning("Logo file not found: %s", logo_name)
                return None

            src = TMP_DIR / "logo_center_src.png"
            blurred = TMP_DIR / "logo_center_blurred.png"

            # Remove near-white background first
            _make_transparent_logo(str(logo_path), str(src), fuzz=18)

            im = Image.open(str(src)).convert("RGBA")
            alpha = im.split()[-1]
            bbox = alpha.getbbox()
            if bbox:
                im = im.crop(bbox)

            # Resize while keeping aspect ratio
            target_w = int(VIDEO_W * target_w_pct)
            target_h = int(VIDEO_H * target_h_pct)
            cur_w, cur_h = im.size
            if cur_w <= 0 or cur_h <= 0:
                return None

            scale = min(target_w / float(cur_w), target_h / float(cur_h))
            new_w = max(1, int(round(cur_w * scale)))
            new_h = max(1, int(round(cur_h * scale)))
            im = im.resize((new_w, new_h), resample=Image.LANCZOS)

            # soften it so it does not block text
            try:
                im = im.filter(ImageFilter.GaussianBlur(radius=blur_radius))
            except Exception:
                pass

            # reduce alpha a bit more
            try:
                a = im.getchannel("A")
                a = a.point(lambda p: int(p * 0.55))
                im.putalpha(a)
            except Exception:
                pass

            im.save(str(blurred))

            clip = ImageClip(str(blurred))
            clip = ensure_clip_duration(clip, duration)
            clip = ensure_clip_position(clip, ("center", "center"))

            try:
                if hasattr(clip, "set_opacity"):
                    clip = clip.set_opacity(opacity)
            except Exception:
                pass

            # keep alpha intact; do not remove mask here
            return clip

        except Exception as e:
            logger.warning("Failed to create center background logo clip: %s", e)
            return None

    # small reusable scrolling pos factory that sets speed attribute on factory for callers
    def _make_scroll_pos_fn(initial_y, dur, travel=None):
        if travel is None:
            # caller should compute travel externally and pass it in; default falls back to reasonable travel
            final_y = -300
            travel = max(1, initial_y - final_y)
        speed = travel / max(0.01, dur)

        def pos(t):
            tt = max(0.0, min(float(t), float(max(0.001, dur))))
            return ("center", int(initial_y - speed * tt))

        return pos

    try:
        # load narration audio (we will set it to start after TITLE_DUR)
        narr_audio = AudioFileClip(narration_path)
        narration_duration = narr_audio.duration
        logger.info("Raw narration duration: %.2f", narration_duration)

        # overall timings: narration will start at TITLE_DUR, and we will append AUTHOR_DUR to end
        total_dur_base = narration_duration
        title_dur = float(TITLE_DUR)
        author_dur = float(AUTHOR_DUR)
        # final video length = title + narration + author
        total_dur = title_dur + total_dur_base + author_dur

        # shift narration audio to start after the title
        try:
            narr_audio = ensure_clip_start(narr_audio, title_dur)
        except Exception:
            try:
                narr_audio.start = title_dur
            except Exception:
                pass

        logger.info("Narration will start at %.2fs; final video length will be %.2fs", title_dur, total_dur)

        # background clips - randomize order so every run can look different
        if not video_paths:
            raise RuntimeError("No video clips provided.")
        random.shuffle(video_paths)

        per_bg_clip = (total_dur) / len(video_paths)  # spread background across extended timeline

        prepared_clips = prepare_clips_for_duration(video_paths, target_w=VIDEO_W, target_h=VIDEO_H, per_clip=per_bg_clip, fps=FPS)

        # defensive: ensure durations & remove masks
        for idx, pc in enumerate(prepared_clips):
            try:
                pc = ensure_clip_duration(pc, per_bg_clip)
            except Exception:
                pass
            try:
                pc = ensure_clip_position(pc, ("center", "center"))
            except Exception:
                pass
            try:
                prepared_clips[idx] = remove_mask_defensive(pc)
            except Exception:
                prepared_clips[idx] = pc

        # build background (concatenated to exactly fill 'total_dur')
        background = concatenate_videoclips(
            prepared_clips,
            method="chain" if len({tuple(pc.size) for pc in prepared_clips}) == 1 else "compose")
        background = ensure_clip_duration(background, total_dur)
        background = remove_mask_defensive(background)

        # music + narration audio (narr_audio already set to start at title_dur)
        audio_clips = [narr_audio]
        if music_path:
            try:
                music_clip = build_music_clip(music_path, total_dur)
                audio_clips.insert(0, music_clip)
            except Exception as e:
                logger.warning("Could not load bg music: %s", e)

        final_audio = CompositeAudioClip(audio_clips)

        # Title clip (UPPERCASE) shown for title_dur starting at t=0
        title_text = ""
        resolved_poem_title = poem_title
        resolved_poem_author = poem_author
        try:
            if not resolved_poem_title:
                resolved_poem_title = globals().get("title") or globals().get("poem_title") or resolved_poem_title
            if not resolved_poem_author:
                resolved_poem_author = globals().get("author") or globals().get("poem_author") or resolved_poem_author
        except Exception:
            pass

        if not resolved_poem_title:
            logger.debug("No poem title found; title will show fallback 'POEM'.")
            resolved_poem_title = "POEM"

        title_text = str(resolved_poem_title).strip().upper()
        if len(title_text) > 40:   # keep the on-video title card to 2-3 lines (the full title stays in the YouTube title)
            title_text = title_text[:40].rsplit(" ", 1)[0].rstrip(" ,;:.-") + "..."

        title_img_path = TMP_DIR / "poem_title.png"
        # use the underlined title renderer
        _make_underlined_title_image(
            title_text,
            str(title_img_path),
            width=int(VIDEO_W * 0.92),
            fontsize=TITLE_FONT_SIZE,
            padding=36,
            color=(255, 255, 255)
        )
        title_clip = ImageClip(str(title_img_path))
        title_clip = ensure_clip_duration(title_clip, title_dur)
        title_clip = ensure_clip_start(title_clip, 0.0)

        # Keep the title fixed in the upper third so it reads clearly at the beginning
        try:
            title_clip = ensure_clip_position(title_clip, ("center", int(VIDEO_H * 0.12)))
        except Exception:
            try:
                title_clip = ensure_clip_position(title_clip, ("center", "top"))
            except Exception:
                pass

        # soft entrance/exit for a more polished look
        try:
            if hasattr(title_clip, "fadein"):
                title_clip = title_clip.fadein(min(0.35, title_dur * 0.2))
            if hasattr(title_clip, "fadeout"):
                title_clip = title_clip.fadeout(min(0.35, title_dur * 0.2))
        except Exception:
            pass

        # IMPORTANT: keep alpha handling intact for the title PNG
        # title_clip = remove_mask_defensive(title_clip)  <-- intentionally omitted

        # 5) stanzas: split and compute proportional durations (relative to narration_duration)
        stanzas = split_into_stanzas(poem_lines or [])
        stanza_clips = []
        if stanzas:
            if stanza_timings and len(stanza_timings) == len(stanzas):
                # measured per-stanza timings from the TTS step -> captions follow the actual voice
                start_times = [float(s_) for s_, _d in stanza_timings]
                stanza_durations = [max(0.5, float(d_)) for _s, d_ in stanza_timings]
                logger.info("Using measured stanza timings for caption sync.")
            else:
                stanza_word_counts = [len(s.split()) for s in stanzas]
                total_words = sum(stanza_word_counts) or 1
                stanza_durations = [max(0.5, narration_duration * (wc / total_words)) for wc in stanza_word_counts]

                # compute starts relative to narration start; then offset by title_dur
                start_times = []
                tt = 0.0
                for d in stanza_durations:
                    start_times.append(tt)
                    tt += d

            for i, stanza in enumerate(stanzas):
                dur = stanza_durations[i]
                stanza_start = title_dur + start_times[i]
                img_path = TMP_DIR / f"stanza_{i}.png"
                make_text_image(
                    stanza,
                    str(img_path),
                    width=int(VIDEO_W * 0.9),
                    fontsize=54,
                    font_path=None,
                    color="white",
                    padding=24,
                    max_height=int(VIDEO_H * 0.35)
                )
                clip = ImageClip(str(img_path))
                clip = ensure_clip_duration(clip, dur)
                clip = ensure_clip_start(clip, stanza_start)

                # compute clip height and animate upward
                try:
                    stanza_h = int(getattr(clip, "h", clip.size[1]))
                except Exception:
                    stanza_h = 0
                initial_y_s = int(VIDEO_H * 0.65)
                final_y_s = - (stanza_h + 20)
                travel_s = max(1, initial_y_s - final_y_s)
                pos_fn = _make_scroll_pos_fn(initial_y_s, dur, travel=travel_s)
                try:
                    pos_fn = clamp_position_callable(pos_fn, stanza_h)
                except Exception:
                    pass
                clip = ensure_clip_position(clip, pos_fn)
                clip = remove_mask_defensive(clip)
                try:
                    if hasattr(clip, "fadein"):
                        clip = clip.fadein(min(0.25, dur * 0.18))
                    if hasattr(clip, "fadeout"):
                        clip = clip.fadeout(min(0.25, dur * 0.18))
                except Exception:
                    pass
                stanza_clips.append(clip)

        # 6) author: display after narration: start at title_dur + narration_duration, duration = author_dur, scroll same as stanza
        author_clip = None
        if resolved_poem_author:
            author_text = "— " + str(resolved_poem_author)
            author_img_path = TMP_DIR / "poem_author.png"
            make_text_image(
                author_text,
                str(author_img_path),
                width=int(VIDEO_W * 0.9),
                fontsize=AUTHOR_FONT_SIZE,
                font_path=None,
                color="white",
                padding=20,
                max_height=int(VIDEO_H * 0.35)
            )
            author_clip = ImageClip(str(author_img_path))
            author_clip = ensure_clip_duration(author_clip, author_dur)
            author_start = title_dur + narration_duration
            author_clip = ensure_clip_start(author_clip, author_start)

            try:
                a_h = int(getattr(author_clip, "h", author_clip.size[1]))
            except Exception:
                a_h = 0
            initial_y_a = int(VIDEO_H * 0.65)
            final_y_a = - (a_h + 20)
            travel_a = max(1, initial_y_a - final_y_a)
            author_pos_fn = _make_scroll_pos_fn(initial_y_a, author_dur, travel=travel_a)
            try:
                author_pos_fn = clamp_position_callable(author_pos_fn, a_h)
            except Exception:
                pass
            author_clip = ensure_clip_position(author_clip, author_pos_fn)
            try:
                if hasattr(author_clip, "fadein"):
                    author_clip = author_clip.fadein(0.15).fadeout(0.15)
            except Exception:
                pass
            author_clip = remove_mask_defensive(author_clip)

        # 7) watermark logo => extreme bottom-left, slightly larger, keep aspect ratio and preserve transparency
        logo_clip = None
        logo_style = random.choice(["corner", "center_bg"])
        try:
            logo_path = Path(LOGO_FILENAME)
            if logo_path.exists():
                if logo_style == "center_bg":
                    logo_clip = _make_center_background_logo_clip(
                        LOGO_FILENAME,
                        total_dur,
                        opacity=0.12,
                        target_w_pct=0.98,
                        target_h_pct=0.42,
                        blur_radius=2
                    )
                else:
                    # current corner watermark style
                    logo_tmp = TMP_DIR / "jeremy_logo_processed.png"
                    _make_transparent_logo(str(logo_path), str(logo_tmp), fuzz=18)

                    # 2) open processed PNG, crop tight to alpha bbox, resize so largest side == desired_diam
                    try:
                        im = Image.open(str(logo_tmp)).convert("RGBA")
                        alpha = im.split()[-1]
                        bbox = alpha.getbbox()
                        if bbox:
                            im = im.crop(bbox)  # tight crop so circle/bounding box is tight

                        # choose target diameter (largest side)
                        desired_diam = max(24, int(VIDEO_W * LOGO_DIAM_PCT))
                        cur_w, cur_h = im.size
                        scale = desired_diam / float(max(cur_w, cur_h)) if max(cur_w, cur_h) > 0 else 1.0
                        new_w = max(1, int(round(cur_w * scale)))
                        new_h = max(1, int(round(cur_h * scale)))
                        im = im.resize((new_w, new_h), resample=Image.LANCZOS)

                        logo_tmp_resized = TMP_DIR / "jeremy_logo_processed_resized.png"
                        im.save(logo_tmp_resized)

                        # create ImageClip from the resized PNG (keeps alpha)
                        logo_clip = ImageClip(str(logo_tmp_resized))
                        logo_clip = ensure_clip_duration(logo_clip, total_dur)

                        # position flush to extreme bottom-left: top-left corner at x=0, y = VIDEO_H - logo_h
                        try:
                            lh = int(getattr(logo_clip, "h", logo_clip.size[1]))
                            logo_x = 0
                            logo_y = max(0, VIDEO_H - lh)
                            logo_clip = ensure_clip_position(logo_clip, (int(logo_x), int(logo_y)))
                        except Exception:
                            # fallback to left/bottom
                            logo_clip = ensure_clip_position(logo_clip, ("left", "bottom"))

                        # small opacity tweak (optional)
                        try:
                            if hasattr(logo_clip, "set_opacity"):
                                logo_clip = logo_clip.set_opacity(0.99)
                        except Exception:
                            pass

                        # IMPORTANT: DO NOT remove masks for the logo_clip — keep its alpha to avoid black band
                        # logo_clip = remove_mask_defensive(logo_clip)  <-- intentionally omitted

                    except Exception as e:
                        # fallback: simple resize & place flush left-bottom (still try to preserve alpha)
                        logger.warning("Logo crop/resize failed (%s). Falling back to safe resize/position.", e)
                        try:
                            logo_clip = ImageClip(str(logo_tmp))
                            logo_clip = logo_clip.resize(width=min(int(VIDEO_W * 0.14), 320))
                            logo_clip = ensure_clip_duration(logo_clip, total_dur)
                            try:
                                lh = int(getattr(logo_clip, "h", logo_clip.size[1]))
                                logo_clip = ensure_clip_position(logo_clip, (0, max(0, VIDEO_H - lh)))
                            except Exception:
                                logo_clip = ensure_clip_position(logo_clip, ("left", "bottom"))
                            # do not call remove_mask_defensive here either
                        except Exception:
                            logo_clip = None
            else:
                logger.info("Logo file not found (skipping): %s", LOGO_FILENAME)
        except Exception as e:
            logger.warning("Logo processing failed: %s", e)
            logo_clip = None

        # Compose list: background (fills total_dur), title at t=0, stanzas at their starts, author at end, and watermark last
        # Randomize between a corner watermark and a center background watermark.
        elements = [background]
        if logo_clip is not None and logo_style == "center_bg":
            elements.append(logo_clip)

        elements.append(title_clip)
        elements += stanza_clips

        if author_clip is not None:
            elements.append(author_clip)

        if logo_clip is not None and logo_style == "corner":
            elements.append(logo_clip)

        # Remove masks defensively and ensure durations
        safe_elements = []
        for el in elements:
            try:
                el = ensure_clip_duration(el, total_dur)
            except Exception:
                pass
            # IMPORTANT: skip remove_mask_defensive for the logo_clip so alpha stays intact
            try:
                if el is not logo_clip:
                    el = remove_mask_defensive(el)
            except Exception:
                pass
            safe_elements.append(el)

        final = CompositeVideoClip(safe_elements, size=(VIDEO_W, VIDEO_H), bg_color=(0, 0, 0), use_bgclip=True)
        final = ensure_clip_audio(final, final_audio)
        final = ensure_clip_duration(final, total_dur)

        # Write output
        logger.info("Starting write_videofile for %s", out_path)
        final.write_videofile(
            out_path,
            codec="libx264",
            audio_codec="aac",
            fps=FPS,
            threads=RENDER_THREADS,
            preset=RENDER_PRESET,
            ffmpeg_params=["-crf", RENDER_CRF, "-movflags", "+faststart", "-pix_fmt", "yuv420p"]
        )
        logger.info("Wrote final video to: %s", out_path)

    finally:
        # cleanup to avoid dangling ffmpeg handles on Windows
        try:
            safe_close_clip(final)
        except Exception:
            pass
        try:
            safe_close_clip(background)
        except Exception:
            pass
        for pc in prepared_clips:
            try:
                safe_close_clip(pc)
            except Exception:
                pass
        try:
            safe_close_clip(narr_audio)
        except Exception:
            pass
        try:
            if 'audio_clips' in locals():
                for ac in audio_clips:
                    try:
                        safe_close_clip(ac)
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            gc.collect()
        except Exception:
            pass
            
def render_poem_in_parts(poem, video_paths, music_path=None, out_path=OUT_VIDEO):
    """
    Render a long poem as Part I, Part II, ... until complete.
    Each part is narrated and rendered separately, then concatenated.
    """
    title = clean_poem_line(poem.get("title", "Untitled")) or "Untitled"
    author = clean_poem_line(poem.get("author", "Unknown")) or "Unknown"
    lines = normalize_poem_lines(poem.get("lines", []))

    # Break poem into parts instead of truncating
    parts = split_poem_into_parts(lines, max_seconds=MAX_NARRATION_SECS, wpm=DEFAULT_WPM)

    if not parts:
        raise RuntimeError("No usable poem lines were found after cleaning.")

    rendered_part_videos = []

    for idx, part_lines in enumerate(parts, start=1):
        part_label = f"PART {roman_numeral(idx)}"
        part_title = f"{title.upper()} — {part_label}"

        part_text = "\n".join(part_lines)
        mood = analyze_mood(part_text)
        ssml = build_ssml(part_lines, mood)

        narration_path = TMP_DIR / f"narration_part_{idx}.mp3"
        part_video_path = TMP_DIR / f"poem_part_{idx}.mp4"

        # Generate narration for this part
        if ELEVEN_KEY:
            try:
                eleven_generate_tts(ssml, out_path=str(narration_path), mood=mood)
            except Exception as e:
                logger.warning("ElevenLabs failed for part %s: %s", part_label, e)
                fallback = pyttsx3_generate(clean_poem_line(part_text), out_path=str(narration_path).replace(".mp3", ".wav"))
                if not fallback:
                    fallback = gtts_generate(clean_poem_line(part_text), out_path=str(narration_path))
                narration_path = Path(fallback)
        else:
            fallback = pyttsx3_generate(clean_poem_line(part_text), out_path=str(narration_path).replace(".mp3", ".wav"))
            if not fallback:
                fallback = gtts_generate(clean_poem_line(part_text), out_path=str(narration_path))
            narration_path = Path(fallback)

        # Render the part using your existing video pipeline
        assemble_video(
            video_paths=list(video_paths),   # copy so shuffle inside assemble_video does not affect later parts
            narration_path=str(narration_path),
            music_path=music_path,
            poem_lines=part_lines,
            out_path=str(part_video_path),
            poem_title=part_title,
            poem_author=author
        )

        rendered_part_videos.append(str(part_video_path))

    # If there is only one part, keep it as final output
    if len(rendered_part_videos) == 1:
        final_src = rendered_part_videos[0]
        if str(final_src) != str(out_path):
            shutil.copyfile(final_src, out_path)
        return out_path

    # Stitch all part videos together
    clips = []
    try:
        for vp in rendered_part_videos:
            clips.append(VideoFileClip(vp))

        final = concatenate_videoclips(clips, method="compose")
        final.write_videofile(
            out_path,
            codec="libx264",
            audio_codec="aac",
            fps=FPS,
            threads=RENDER_THREADS,
            preset=RENDER_PRESET,
            ffmpeg_params=["-crf", RENDER_CRF, "-movflags", "+faststart", "-pix_fmt", "yuv420p"]
        )
        return out_path
    finally:
        for c in clips:
            try:
                safe_close_clip(c)
            except Exception:
                pass
        try:
            safe_close_clip(final)
        except Exception:
            pass
        try:
            gc.collect()
        except Exception:
            pass

def to_roman(n: int) -> str:
    vals = [
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
        (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
        (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ]
    out = []
    for value, sym in vals:
        while n >= value:
            out.append(sym)
            n -= value
    return "".join(out)


def should_render_in_parts(lines, max_seconds=MAX_NARRATION_SECS, wpm=DEFAULT_WPM):
    clean_lines = normalize_poem_lines(lines)
    full_text = " ".join([ln for ln in clean_lines if ln.strip()])
    est = estimate_duration_seconds_from_text(full_text, wpm=wpm)

    if est <= max_seconds:
        return False, []

    parts = split_poem_into_parts(clean_lines, max_seconds=max_seconds, wpm=wpm)
    return len(parts) > 1, parts
            
# ======================================================================= #
#  ENHANCEMENTS: short-poem fetch, edge-tts narration, local music,
#  fast background prep, Gemini caption/hashtags, post package export
# ======================================================================= #

# ----------------- ffmpeg helpers ----------------- #
def _ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"

def _run_ffmpeg(args, timeout=180):
    cmd = [_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error"] + [str(a) for a in args]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "ffmpeg failed")[-500:])

# ----------------- Poem layout + short-poem fetching ----------------- #
def rechunk_poem_lines(lines, max_lines=MAX_STANZA_LINES):
    """Split long stanzas into chunks of <= max_lines so the on-screen text and the
    narration use exactly the same stanza structure (this is what keeps captions in sync)."""
    stanzas = split_into_stanzas(lines)
    out = []
    for s in stanzas:
        ls = s.split("\n")
        if len(ls) <= max_lines:
            chunks = [ls]
        else:
            n = math.ceil(len(ls) / max_lines)
            size = math.ceil(len(ls) / n)
            chunks = [ls[i:i + size] for i in range(0, len(ls), size)]
        for c in chunks:
            if out:
                out.append("")
            out.extend(c)
    return out

def _used_poems_path():
    return OUTPUT_DIR / "used_poems.json"

def _load_used_poems():
    try:
        return set(json.loads(_used_poems_path().read_text(encoding="utf-8")))
    except Exception:
        return set()

def _remember_poem(title, author):
    try:
        used = _load_used_poems()
        used.add(f"{title}|{author}")
        _used_poems_path().write_text(json.dumps(sorted(used), ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logger.debug("Could not update used_poems.json: %s", e)

def _format_state_path():
    return OUTPUT_DIR / ".format_state.json"

def _load_format_state():
    try:
        return json.loads(_format_state_path().read_text(encoding="utf-8"))
    except Exception:
        return {}

def _save_format_state(state):
    try:
        _format_state_path().write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as e:
        logger.debug("Could not save format state: %s", e)

def _cal_ratio():
    """How long real narration runs compared with the word-count estimate (learned from earlier runs)."""
    try:
        return min(1.35, max(0.75, float(_load_format_state().get("est_ratio", 1.0))))
    except Exception:
        return 1.0

def _estimate_poem_secs(lines):
    """Estimated length of the finished VIDEO in seconds."""
    clean = normalize_poem_lines(lines)
    text = " ".join(l for l in clean if l)
    n_stanzas = len(split_into_stanzas(rechunk_poem_lines(clean)))
    narration = estimate_duration_seconds_from_text(text) * _cal_ratio() + n_stanzas * STANZA_GAP_SECS
    return narration + VIDEO_OVERHEAD_SECS

def pick_format():
    """Returns (label, min_secs, max_secs) for this run.
    auto: a long-form poem when none has been made for LONG_EVERY_DAYS days, otherwise a Short."""
    if MANUAL_WINDOW and POEM_FORMAT == "auto":
        return "custom", MIN_POEM_SECS, MAX_POEM_SECS
    fmt = POEM_FORMAT
    if fmt not in ("long", "short"):
        due = True
        last = _load_format_state().get("last_long_date")
        if last:
            try:
                due = (datetime.date.today() - datetime.date.fromisoformat(last)).days >= LONG_EVERY_DAYS
            except ValueError:
                due = True
        fmt = "long" if due else "short"
    if fmt == "long":
        # Until the script has learned how long real narration runs, aim a little above the minimum.
        margin = 0.0 if "est_ratio" in _load_format_state() else 12.0
        return "long", LONG_MIN_SECS + margin, MAX_POEM_SECS
    return "short", MIN_POEM_SECS, SHORT_MAX_SECS

def record_run_result(video_path, est_secs, timings, fmt=None):
    """After a successful render: remember when the last long-form poem was made, and learn the
    narration-speed calibration so the next estimates are closer to reality."""
    state = _load_format_state()
    dur = _video_duration_secs(video_path)
    if dur > 180.5:
        state["last_long_date"] = datetime.date.today().isoformat()
        logger.info("Long-form poem made (%.0fs): next one due in %d days.", dur, LONG_EVERY_DAYS)
    elif fmt == "long":
        logger.warning("This was meant to be long-form but came out at %.0fs (Short); long-form stays due.", dur)
    if timings and est_secs:
        old = _cal_ratio()
        raw_est = max(1.0, (est_secs - VIDEO_OVERHEAD_SECS) / old)
        actual = timings[-1][0] + timings[-1][1]
        obs = actual / raw_est
        state["est_ratio"] = round(min(1.35, max(0.75, 0.5 * old + 0.5 * obs)), 3)
        logger.info("Narration-length calibration: %.2f -> %.2f", old, state["est_ratio"])
    _save_format_state(state)

# ----------------- Themes (a random one is picked per run) ----------------- #
# key -> (label, PoetryDB keywords, Pixabay visual search, fallback hashtags)
POEM_THEMES = {
    "longing": ("Longing & Heartbreak", ["heart", "tears", "sorrow"], "rain window",
                ["#heartbreak", "#longing", "#sadpoetry"]),
    "romance": ("Devotion & Romance", ["love", "kiss", "beloved"], "sunset flowers",
                ["#lovepoetry", "#romance", "#lovepoem"]),
    "grief":   ("Grief & Memory", ["death", "grave", "remember"], "misty forest",
                ["#grief", "#memory", "#healing"]),
    "night":   ("Night & Moon", ["night", "moon", "stars"], "moon night sky",
                ["#nightthoughts", "#moon", "#midnight"]),
    "hope":    ("Hope & Resilience", ["hope", "dawn", "courage"], "sunrise mountains",
                ["#hope", "#resilience", "#inspiration"]),
}

def pick_theme():
    """Returns (theme_key, keywords). Priority: POEM_KEYWORD > POEM_THEME > random theme > none.
    The random pick avoids repeating the previous run's theme."""
    if POEM_KEYWORD:
        return "custom", [POEM_KEYWORD]
    if POEM_THEME in POEM_THEMES:
        return POEM_THEME, list(POEM_THEMES[POEM_THEME][1])
    if RANDOM_THEMES:
        last_file = OUTPUT_DIR / ".last_theme"
        try:
            last = last_file.read_text(encoding="utf-8").strip()
        except Exception:
            last = ""
        options = [k for k in POEM_THEMES if k != last] or list(POEM_THEMES)
        key = random.choice(options)
        try:
            last_file.write_text(key, encoding="utf-8")
        except Exception:
            pass
        return key, list(POEM_THEMES[key][1])
    return None, []

def theme_label(theme):
    return POEM_THEMES[theme][0] if theme in POEM_THEMES else ("Custom keyword" if theme == "custom" else "")

def fetch_short_poem(keywords=None, theme=None, max_rounds=6, min_secs=None, max_secs=None,
                     strict=False, long_mode=False):
    """Fetch a poem whose estimated VIDEO length is between min_secs and max_secs.
    Tries each theme keyword first, then (long mode) poems with 44-70 lines, then generic random poems.
    Skips poems already used (used_poems.json in the output folder).
    strict=True returns None instead of falling back when nothing fits."""
    lo = MIN_POEM_SECS if min_secs is None else min_secs
    hi = MAX_POEM_SECS if max_secs is None else max_secs
    used = _load_used_poems()
    closest = None  # (overshoot_secs, poem) if nothing fits the window
    kws = list(keywords or [])
    random.shuffle(kws)
    sources = [(kw, f"https://poetrydb.org/lines/{requests.utils.quote(kw)}") for kw in kws]
    if long_mode:
        counts = random.sample(range(44, 71), 8)      # ~44-70 lines is roughly 3-4 minutes read aloud
        sources += [(None, f"https://poetrydb.org/linecount/{n}") for n in counts]
        max_rounds = max(max_rounds, 12)
    sources += [(None, "https://poetrydb.org/random/30")] * max_rounds

    for n, (kw, url) in enumerate(sources, start=1):
        try:
            data = safe_get(url, timeout=25).json()
        except Exception as e:
            logger.warning("Poem fetch %d/%d failed: %s", n, len(sources), e)
            time.sleep(1.0)
            continue
        if not isinstance(data, list):
            continue
        random.shuffle(data)
        fits = []
        for item in data:
            title = item.get("title", "Untitled")
            author = item.get("author", "Unknown")
            lines = item.get("lines") or []
            if sum(1 for l in lines if str(l).strip()) < 4:
                continue
            if f"{title}|{author}" in used:
                continue
            est = _estimate_poem_secs(lines)
            poem = {"title": title, "author": author, "lines": lines, "est_secs": est,
                    "theme": theme if kw else None, "keyword": kw}
            if lo <= est <= hi:
                fits.append(poem)
            elif est > hi and (closest is None or est - hi < closest[0]):
                closest = (est - hi, poem)
        if fits:
            pick = random.choice(fits)
            logger.info("Picked poem (est. video %.0fs, window %.0f-%.0fs, keyword=%s): %s",
                        pick["est_secs"], lo, hi, kw or "none", pick["title"])
            return pick
    if strict:
        return None
    if closest:
        logger.warning("No poem fit the %.0f-%.0fs window; using the closest one (it will be split into parts).", lo, hi)
        return closest[1]
    logger.warning("Falling back to a plain random poem.")
    p = fetch_poem_from_poetrydb()
    p["est_secs"] = _estimate_poem_secs(p["lines"])
    p["theme"], p["keyword"] = None, None
    return p

# ----------------- edge-tts narration (per-stanza, concurrent, with measured timings) ----------------- #
# (voice, rate %, pitch Hz). Slower rate + slightly lower pitch reads as more poetic.
EDGE_VOICE_PROFILES = {
    "melancholic": [("en-GB-RyanNeural", -14, -3), ("en-US-GuyNeural", -14, -3), ("en-GB-SoniaNeural", -13, -2)],
    "serene":      [("en-GB-SoniaNeural", -12, -1), ("en-US-AvaNeural", -11, -1), ("en-IE-EmilyNeural", -11, -1)],
    "inspiring":   [("en-US-AndrewNeural", -7, 0), ("en-US-EmmaNeural", -8, 0), ("en-GB-LibbyNeural", -8, 0)],
}

def _prep_stanza_for_speech(stanza_text):
    """Turn line breaks into soft pauses (commas) and end the stanza with a full stop."""
    lines = [l.strip() for l in stanza_text.split("\n") if l.strip()]
    out = []
    for i, l in enumerate(lines):
        last = (i == len(lines) - 1)
        if last:
            if not re.search(r"[.!?…]$", l):
                l = re.sub(r"[,;:\-—]+$", "", l) + "."
        elif not re.search(r"[.,;:!?…—\-]$", l):
            l += ","
        out.append(l)
    return " ".join(out)

async def _edge_synth_one(text, voice, rate, pitch, out_path, attempts=3):
    last = None
    for a in range(attempts):
        try:
            comm = edge_tts.Communicate(text, voice, rate=f"{rate:+d}%", pitch=f"{pitch:+d}Hz")
            await comm.save(str(out_path))
            if Path(out_path).exists() and Path(out_path).stat().st_size > 1000:
                return
            raise RuntimeError("edge-tts returned empty audio")
        except Exception as e:
            last = e
            if "403" in str(e):   # blocked / outdated edge-tts: retrying will not help
                raise
            await asyncio.sleep(1.2 * (a + 1))
    raise last

async def _edge_synth_all(texts, voice, rate, pitch, paths, concurrency=4):
    sem = asyncio.Semaphore(concurrency)

    async def run(t, p):
        async with sem:
            await _edge_synth_one(t, voice, rate, pitch, p)

    await asyncio.gather(*(run(t, p) for t, p in zip(texts, paths)))

def _concat_wavs_with_gaps(wav_paths, out_wav, gap, tail=0.6):
    """Join wavs with silence. Returns ([(start, display_dur), ...], total_secs)."""
    import wave
    with wave.open(str(wav_paths[0]), "rb") as w0:
        rate, sw, ch = w0.getframerate(), w0.getsampwidth(), w0.getnchannels()

    def silence(sec):
        return b"\x00" * (int(rate * sec) * sw * ch)

    timings, t = [], 0.0
    with wave.open(str(out_wav), "wb") as out:
        out.setnchannels(ch)
        out.setsampwidth(sw)
        out.setframerate(rate)
        for i, p in enumerate(wav_paths):
            with wave.open(str(p), "rb") as w:
                frames = w.readframes(w.getnframes())
                dur = w.getnframes() / float(w.getframerate())
            out.writeframes(frames)
            pause = gap if i < len(wav_paths) - 1 else tail
            out.writeframes(silence(pause))
            timings.append((t, dur + pause))
            t += dur + pause
    return timings, t

def _master_narration(in_wav, out_mp3):
    """Light mastering so the voice sounds less raw: high-pass, gentle compression,
    a very subtle room echo and loudness normalisation. Falls back to a plain encode."""
    chain = ("highpass=f=70,"
             "acompressor=threshold=-18dB:ratio=2.5:attack=20:release=250,"
             "aecho=0.8:0.85:55:0.15,"
             "loudnorm=I=-16:TP=-1.5:LRA=11")
    try:
        _run_ffmpeg(["-i", in_wav, "-af", chain, "-ar", "44100", "-ac", "2", "-b:a", "192k", out_mp3])
    except Exception as e:
        logger.warning("Mastering chain failed (%s); encoding without filters.", e)
        _run_ffmpeg(["-i", in_wav, "-ar", "44100", "-ac", "2", "-b:a", "192k", out_mp3])

def edge_generate_narration(lines, mood, out_path):
    """Per-stanza edge-tts synthesis (concurrent) -> stitched with pauses -> mastered mp3.
    Returns (out_path, stanza_timings)."""
    if edge_tts is None:
        raise RuntimeError("edge-tts is not installed (pip install -U edge-tts)")
    stanzas = split_into_stanzas(normalize_poem_lines(lines))
    if not stanzas:
        raise RuntimeError("No stanzas to narrate")
    texts = [_prep_stanza_for_speech(s) for s in stanzas]

    profiles = list(EDGE_VOICE_PROFILES.get(mood, EDGE_VOICE_PROFILES["serene"]))
    override = os.getenv("POEM_EDGE_VOICE", "").strip()
    if override:
        profiles.insert(0, (override, -10, 0))

    work = TMP_DIR / f"edge_{int(time.time() * 1000)}"
    work.mkdir(parents=True, exist_ok=True)
    mp3s = [work / f"s{i}.mp3" for i in range(len(texts))]

    last_exc = None
    for voice, rate, pitch in profiles:
        # tiny per-run variation so every upload does not share an identical voice signature
        rate += random.randint(-2, 2)
        pitch += random.choice([-1, 0, 1])
        try:
            logger.info("edge-tts: voice=%s rate=%+d%% pitch=%+dHz, %d stanzas", voice, rate, pitch, len(texts))
            asyncio.run(_edge_synth_all(texts, voice, rate, pitch, mp3s))
            last_exc = None
            break
        except Exception as e:
            last_exc = e
            logger.warning("edge-tts voice %s failed: %s", voice, e)
            if "403" in str(e):
                break
    if last_exc:
        raise RuntimeError(f"edge-tts failed for all voices. Try: pip install -U edge-tts. Last error: {last_exc}")

    wavs = []
    for i, m in enumerate(mp3s):
        w = work / f"s{i}.wav"
        _run_ffmpeg(["-i", m, "-ar", "24000", "-ac", "1", "-sample_fmt", "s16", w])
        wavs.append(w)
    master_wav = work / "narration_raw.wav"
    gap = random.uniform(0.75, 1.1)
    timings, total = _concat_wavs_with_gaps(wavs, master_wav, gap=gap)
    _master_narration(str(master_wav), str(out_path))
    logger.info("edge-tts narration ready: %.1fs -> %s", total, out_path)
    return str(out_path), timings

def generate_narration(lines, mood, tag="full"):
    """edge-tts first; then ElevenLabs, gTTS, pyttsx3 (original fallbacks kept).
    Returns (audio_path, stanza_timings_or_None)."""
    clean = normalize_poem_lines(lines)
    poem_text = " ".join(l for l in clean if l)

    try:
        return edge_generate_narration(clean, mood, str(TMP_DIR / f"narration_edge_{tag}.mp3"))
    except Exception as e:
        logger.warning("edge-tts unavailable (%s) - trying fallbacks.", e)

    if ELEVEN_KEY:
        try:
            plain = "\n\n".join(_prep_stanza_for_speech(s) for s in split_into_stanzas(clean))
            out = eleven_generate_tts(plain, out_path=str(TMP_DIR / f"narration_eleven_{tag}.mp3"), mood=mood)
            return str(out), None
        except Exception as e:
            logger.warning("ElevenLabs failed: %s", e)

    try:
        out = gtts_generate(poem_text, out_path=str(TMP_DIR / f"narration_gtts_{tag}.mp3"))
        return str(out), None
    except Exception as e:
        logger.warning("gTTS failed: %s", e)

    out = pyttsx3_generate(poem_text, out_path=str(TMP_DIR / f"narration_pyttsx3_{tag}.wav"))
    if out:
        return str(out), None
    raise RuntimeError("No TTS engine produced audio. Update edge-tts or check your network.")

# ----------------- Background music (local poetry_music folder first) ----------------- #
MUSIC_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}

def _find_poetry_music_dirs():
    """poetry_music folder candidates: POETRY_MUSIC_DIR, the remembered folder, next to the script and its parents,
    the Desktop and, if still not found, a search (4 levels deep) under Desktop/PROJECTS, Desktop and the script's parent."""
    found = []
    env_dir = os.getenv("POETRY_MUSIC_DIR", "").strip()
    if env_dir:
        found.append(Path(env_dir))
    try:
        remembered = (OUTPUT_DIR / ".music_dir").read_text(encoding="utf-8").strip()
        if remembered:
            found.append(Path(remembered))
    except Exception:
        pass
    home = Path.home()
    found += [SCRIPT_DIR / "poetry_music", Path.cwd() / "poetry_music", SCRIPT_DIR.parent / "poetry_music",
              OUTPUT_DIR / "poetry_music", home / "Desktop" / "poetry_music", home / "Music" / "poetry_music"]
    if not any(d.is_dir() for d in found):
        skip = {".git", "node_modules", "site-packages", "__pycache__", "venv", ".venv", "lib", "scripts", "$recycle.bin"}
        for root in (home / "Desktop" / "PROJECTS", home / "Desktop", SCRIPT_DIR.parent):
            if not root.is_dir():
                continue
            base_depth = len(root.parts)
            try:
                for dirpath, dirnames, _files in os.walk(root):
                    depth = len(Path(dirpath).parts) - base_depth
                    dirnames[:] = [d for d in dirnames if d.lower() not in skip and depth < 4]
                    for d in dirnames:
                        if d.lower() == "poetry_music":
                            found.append(Path(dirpath) / d)
            except Exception:
                continue
            if any(d.is_dir() for d in found):
                break
    return found

# ----------------- Background music: fetched from Jamendo to match the poem (falls back to the local folder) ----------------- #
# JAMENDO_CLIENT_ID (free, devportal.jamendo.com) is a Windows environment variable, set like PIXABAY_API_KEY
# (this script does not read a .env file). Without it, or when Jamendo cannot
# be reached, the old behaviour is unchanged: a random track from poetry_music. Only CC0 and plain CC BY tracks are
# used (no NC / ND / SA). Downloads are saved INTO poetry_music with a .json credit file, so the folder grows and
# each track is downloaded once. CC BY credit is added to the YouTube description and the TikTok caption.
POEM_MUSIC_ONLINE = os.getenv("POEM_MUSIC_ONLINE", "1").strip() != "0"
JAMENDO_API = "https://api.jamendo.com/v3.0/tracks/"
_JAMENDO_OK_LICENSE = re.compile(r"creativecommons\.org/(licenses/by/|publicdomain/zero/)", re.IGNORECASE)
_LAST_MUSIC_CREDIT = ""      # credit line of the track picked for THIS run ("" = none needed)

THEME_MUSIC_TAGS = {
    "longing": ["sad", "piano", "melancholic"],
    "romance": ["romantic", "piano", "calm"],
    "grief":   ["sad", "ambient", "piano"],
    "night":   ["ambient", "calm", "relaxing"],
    "hope":    ["uplifting", "piano", "inspiring"],
}
MOOD_MUSIC_TAGS = {
    "melancholic": ["sad", "piano", "melancholic"],
    "serene":      ["calm", "piano", "ambient"],
    "inspiring":   ["uplifting", "piano", "inspiring"],
}
_DARK_WORDS = re.compile(r"\b(poison\w*|murder\w*|revenge|vengeance|betray\w*|ghost\w*|grave|horror|doom\w*|wrath|blood|dread\w*|curse\w*)\b", re.IGNORECASE)

def choose_music_tags(poem_text, mood, theme):
    """Jamendo tags for the poem: clearly dark wording first, else the theme, else the detected mood."""
    if len(_DARK_WORDS.findall(poem_text or "")) >= 2:
        return ["dark", "ambient", "cinematic"]
    if theme in THEME_MUSIC_TAGS:
        return list(THEME_MUSIC_TAGS[theme])
    return list(MOOD_MUSIC_TAGS.get(mood, ["piano", "ambient", "relaxing"]))

def _default_music_tags():
    return ["piano", "ambient", "relaxing"]

def _music_credit_for(track_path):
    """Credit line saved next to a downloaded track (empty for your own files and CC0 tracks)."""
    try:
        data = json.loads(Path(track_path).with_suffix(".json").read_text(encoding="utf-8"))
        credit = (data.get("credit") or "").strip()
        url = (data.get("url") or "").strip()
        if credit and url and url not in credit:
            credit = f"{credit} {url}"            # Jamendo's terms ask for a direct link to the track page
        return credit
    except Exception:
        return ""

def _music_download_dir():
    for d in _find_poetry_music_dirs():
        try:
            if d.is_dir():
                return d
        except Exception:
            continue
    d = SCRIPT_DIR / "poetry_music"
    d.mkdir(parents=True, exist_ok=True)
    return d

def _jamendo_fetch_track(tags, min_seconds=40.0):
    """Find an instrumental CC0 / CC BY track on Jamendo matching `tags`, save it in poetry_music, return its path."""
    client_id = os.getenv("JAMENDO_CLIENT_ID", "").strip()
    if not client_id:
        raise RuntimeError("JAMENDO_CLIENT_ID is not set")
    folder = _music_download_dir()

    def _search(tag_list, strict):
        params = {"client_id": client_id, "format": "json", "limit": 200, "fuzzytags": "+".join(tag_list),
                  "vocalinstrumental": "instrumental", "boost": "popularity_month"}
        if strict:      # ask Jamendo itself to leave out NC / ND / SA licences (the check below stays as a safeguard)
            params.update({"ccnc": "false", "ccnd": "false", "ccsa": "false"})
        r = requests.get(JAMENDO_API, params=params, timeout=30)
        r.raise_for_status()
        d = r.json()
        if d.get("headers", {}).get("status") not in (None, "success"):
            raise RuntimeError("Jamendo error: %s" % d.get("headers", {}).get("error_message"))
        found, why = [], {"no download": 0, "licence": 0, "too short": 0}
        for t in d.get("results", []):
            if not t.get("audiodownload_allowed", True) or not t.get("audiodownload"):
                why["no download"] += 1
            elif not _JAMENDO_OK_LICENSE.search(t.get("license_ccurl", "") or ""):
                why["licence"] += 1
            elif float(t.get("duration") or 0) < min_seconds:
                why["too short"] += 1
            else:
                found.append(t)
        logger.info("Jamendo %s [%s]: %d result(s), %d usable (rejected: %s)", "+".join(tag_list),
                    "licence filter" if strict else "no filter", len(d.get("results", [])), len(found),
                    ", ".join("%s %d" % kv for kv in why.items() if kv[1]) or "none")
        return found

    attempts, seen = [], set()
    for tl in (tags, tags[:1], tags[1:2], _default_music_tags()):
        for strict in (True, False):
            key = ("+".join(tl), strict)
            if tl and key not in seen:
                seen.add(key)
                attempts.append((tl, strict))
    usable = []
    for tl, strict in attempts:
        try:
            usable = _search(tl, strict)
        except Exception as e:
            logger.info("Jamendo search %s failed: %s", "+".join(tl), str(e)[:120])
            continue
        if usable:
            break
    if not usable:
        raise RuntimeError("no usable CC BY / CC0 instrumental tracks for tags %s (see the lines above)" % tags)
    try:
        last = Path(str(OUTPUT_DIR / ".last_music")).read_text(encoding="utf-8").strip()
    except Exception:
        last = ""
    pool = [t for t in usable[:15] if folder.joinpath("jamendo_%s.mp3" % t["id"]).as_posix() != Path(last).as_posix()] or usable[:15]
    t = random.choice(pool)
    dest = folder / ("jamendo_%s.mp3" % t["id"])
    if not (dest.exists() and dest.stat().st_size > 50_000):
        logger.info("Downloading '%s' by %s from Jamendo...", t.get("name"), t.get("artist_name"))
        tmp = dest.with_suffix(".mp3.part")
        with requests.get(t["audiodownload"], stream=True, timeout=60, allow_redirects=True) as dl:
            dl.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in dl.iter_content(chunk_size=1 << 16):
                    fh.write(chunk)
        if tmp.stat().st_size < 50_000:
            tmp.unlink()
            raise RuntimeError("Jamendo download was too small to be a track")
        tmp.replace(dest)
        is_cc0 = "publicdomain/zero" in (t.get("license_ccurl") or "")
        credit = "" if is_cc0 else "Music: %s by %s (Jamendo, CC BY) %s" % (t.get("name"), t.get("artist_name"), t.get("shareurl") or t.get("shorturl") or "")
        credit = credit.strip()
        dest.with_suffix(".json").write_text(json.dumps(
            {"id": t.get("id"), "name": t.get("name"), "artist": t.get("artist_name"), "license": t.get("license_ccurl"),
             "url": (t.get("shareurl") or t.get("shorturl")), "credit": credit, "tags": tags}, ensure_ascii=False, indent=1), encoding="utf-8")
    return str(dest)

def pick_local_music(poem_text="", mood="", theme=None):
    global _LAST_MUSIC_CREDIT
    _LAST_MUSIC_CREDIT = ""
    last_file = OUTPUT_DIR / ".last_music"
    if POEM_MUSIC_ONLINE and os.getenv("JAMENDO_CLIENT_ID", "").strip():
        try:
            tags = choose_music_tags(poem_text, mood, theme)
            logger.info("Music: searching Jamendo for a poem that is %s / %s -> tags: %s", mood or "?", theme or "no theme", ", ".join(tags))
            track = _jamendo_fetch_track(tags)
            _LAST_MUSIC_CREDIT = _music_credit_for(track)
            try:
                last_file.write_text(track, encoding="utf-8")
                (OUTPUT_DIR / ".music_dir").write_text(str(Path(track).parent), encoding="utf-8")
            except Exception:
                pass
            logger.info("Background music from Jamendo: %s", Path(track).name)
            return track
        except Exception as e:
            logger.warning("Jamendo music not available (%s); using the local poetry_music folder.", str(e)[:200])
    try:
        last = last_file.read_text(encoding="utf-8").strip()
    except Exception:
        last = ""
    empty_dirs = []
    for d in _find_poetry_music_dirs():
        try:
            if not d.is_dir():
                continue
            tracks = [p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in MUSIC_EXTS]
            if not tracks:
                empty_dirs.append(d)
                continue
            fresh = [p for p in tracks if str(p) != last] or tracks
            pick = random.choice(fresh)
            try:
                last_file.write_text(str(pick), encoding="utf-8")
                (OUTPUT_DIR / ".music_dir").write_text(str(d), encoding="utf-8")
            except Exception:
                pass
            logger.info("Background music from %s: %s", d, pick.name)
            _LAST_MUSIC_CREDIT = _music_credit_for(pick)
            return str(pick)
        except Exception as e:
            logger.debug("Music dir %s skipped: %s", d, e)
    if empty_dirs:
        logger.warning("poetry_music folder found (%s) but it has no audio files (mp3, wav, m4a, aac, ogg, flac). "
                       "Rendering without music.", empty_dirs[0])
    else:
        logger.warning("poetry_music folder not found. Put it next to poetry_love.py or set POETRY_MUSIC_DIR to its full path. "
                       "Rendering without music.")
    return None

def build_music_clip(path, total_dur, volume=MUSIC_VOLUME):
    """Loop/trim, set volume and fade in/out. Works on MoviePy v1 and v2."""
    from moviepy.audio.AudioClip import concatenate_audioclips
    clip = AudioFileClip(path)
    dur = float(clip.duration or 0)
    if dur <= 0:
        raise RuntimeError("empty music file")
    if dur > total_dur + 5:
        start = random.uniform(0, dur - total_dur - 1)
        sub = getattr(clip, "subclipped", None) or getattr(clip, "subclip")
        clip = sub(start, start + total_dur)
    elif dur < total_dur:
        reps = int(math.ceil(total_dur / dur))
        clip = concatenate_audioclips([AudioFileClip(path) for _ in range(reps)])
    if hasattr(clip, "with_volume_scaled"):
        clip = clip.with_volume_scaled(volume)
    elif hasattr(clip, "volumex"):
        clip = clip.volumex(volume)
    fade = min(3.0, total_dur / 6.0)
    try:
        from moviepy import afx
        clip = clip.with_effects([afx.AudioFadeIn(fade), afx.AudioFadeOut(fade)])
    except Exception:
        try:
            clip = clip.audio_fadein(fade).audio_fadeout(fade)
        except Exception:
            pass
    return ensure_clip_duration(clip, total_dur)

# ----------------- Fast background prep ----------------- #
def preprocess_backgrounds(video_paths, max_secs=25):
    """Scale + center-crop each Pixabay clip to 1080x1920 @ FPS once, natively in ffmpeg.
    MoviePy then skips its slow per-frame resize/crop. Clips are capped to max_secs and looped."""
    def one(p):
        p = Path(p)
        if p.stem.endswith(f"_v{VIDEO_W}x{VIDEO_H}"):
            return str(p)
        out = TMP_DIR / f"{p.stem}_v{VIDEO_W}x{VIDEO_H}.mp4"
        if out.exists() and out.stat().st_size > 10000:
            return str(out)
        vf = (f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=increase,"
              f"crop={VIDEO_W}:{VIDEO_H},fps={FPS},setsar=1")
        try:
            _run_ffmpeg(["-i", p, "-t", max_secs, "-vf", vf, "-an", "-c:v", "libx264",
                         "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p", out], timeout=300)
            return str(out)
        except Exception as e:
            logger.warning("Background pre-scale failed for %s (%s); using the original.", p.name, e)
            return str(p)

    if not video_paths:
        return []
    with ThreadPoolExecutor(max_workers=min(4, len(video_paths))) as ex:
        return list(ex.map(one, video_paths))

# ----------------- Keep API keys out of the logs ----------------- #
_SECRET_PATTERNS = [re.compile(r"([?&]key=)[^&\s'\"]+", re.I), re.compile(r"AIza[0-9A-Za-z_\-]{20,}")]

class _RedactSecrets(logging.Filter):
    def filter(self, record):
        try:
            msg = record.getMessage()
            for pat in _SECRET_PATTERNS:
                msg = pat.sub(lambda m: (m.group(1) + "***") if m.groups() else "***", msg)
            record.msg, record.args = msg, ()
        except Exception:
            pass
        return True

logger.addFilter(_RedactSecrets())
for _h in logging.getLogger().handlers:
    _h.addFilter(_RedactSecrets())

# ----------------- Pixabay video search (replaces the earlier version above) ----------------- #
PIXABAY_VIDEO_URL = "https://pixabay.com/api/videos/"

def _pixabay_call(params):
    """One Pixabay video API call. Responses with hits are cached for 24h (Pixabay asks for caching).
    Raises RuntimeError with Pixabay's own error text so the reason is visible."""
    ck = hashlib.md5(json.dumps({k: v for k, v in params.items() if k != "key"}, sort_keys=True).encode()).hexdigest()
    cache_file = TMP_DIR / f"pixabay_{ck}.json"
    try:
        if cache_file.exists() and time.time() - cache_file.stat().st_mtime < 24 * 3600:
            return json.loads(cache_file.read_text(encoding="utf-8"))
    except Exception:
        pass
    for attempt in (1, 2):
        try:
            r = _session.get(PIXABAY_VIDEO_URL, params=params, timeout=20)
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"network error ({e.__class__.__name__}): {e}")
        if r.status_code == 429 and attempt == 1:
            wait = 10
            try:
                wait = min(35, int(r.headers.get("X-RateLimit-Reset", "10")) + 1)
            except ValueError:
                pass
            logger.warning("Pixabay rate limit reached (100 requests/minute per key); waiting %ss.", wait)
            time.sleep(wait)
            continue
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {(r.text or '').strip()[:200]}")
        data = r.json()
        if data.get("hits"):
            try:
                cache_file.write_text(json.dumps(data), encoding="utf-8")
            except Exception:
                pass
        return data
    raise RuntimeError("rate limit still active")

def search_pixabay_videos(query, per_page=12, max_pages=8, attempts=3):
    """Always asks page 1 first (a valid page), learns how many results exist, then adds one random valid page
    for variety. If safe-search returns nothing it retries once without it. Returns a shuffled list of hits."""
    per_page = max(3, min(int(per_page), 200))
    hits = []
    total = 0
    for extra in ({"safesearch": "true"}, {}):
        base = {"key": PIXABAY_KEY, "q": query, "per_page": per_page, **extra}
        try:
            data = _pixabay_call({**base, "page": 1})
        except Exception as e:
            logger.warning("Pixabay video search for %r failed: %s", query, e)
            return []
        hits = list(data.get("hits") or [])
        total = int(data.get("totalHits") or data.get("total") or len(hits))
        logger.info("Pixabay %r: %d results%s", query, total, "" if extra else " (safe-search off)")
        if hits:
            break
    if not hits:
        return []
    pages = max(1, min(max_pages, math.ceil(min(total, 500) / per_page)))
    if pages > 1:
        try:
            more = _pixabay_call({**base, "page": random.randint(2, pages)})
            hits += list(more.get("hits") or [])
        except Exception as e:
            logger.debug("Extra Pixabay page failed: %s", e)
    random.shuffle(hits)
    seen, unique = set(), []
    for h in hits:
        hid = h.get("id") or str(h)
        if hid not in seen:
            seen.add(hid)
            unique.append(h)
    return unique

def local_background_fallback(n):
    """If Pixabay is unreachable, reuse clips downloaded on earlier runs (they live in tmp_px)."""
    pre = sorted(TMP_DIR.glob(f"*_v{VIDEO_W}x{VIDEO_H}.mp4"))
    raw = sorted(TMP_DIR.glob("px_video_*.mp4"))
    pool = pre or raw
    random.shuffle(pool)
    return [str(p) for p in pool[:n]]

# ----------------- Gemini caption + hashtags ----------------- #
BASE_HASHTAGS = ["#poetry", "#poem", "#poetrytok", "#poetrycommunity", "#spokenword"]
MOOD_HASHTAGS = {
    "melancholic": ["#sadpoetry", "#heartbreak", "#melancholy"],
    "serene": ["#calm", "#peacefulvibes", "#mindfulness"],
    "inspiring": ["#inspiration", "#hope", "#motivation"],
}

def _clean_hashtags(tags, limit=10):
    out, seen = [], set()
    for t in tags or []:
        t = re.sub(r"[^\w#]", "", str(t).strip().lower().replace(" ", ""))
        t = "#" + t.lstrip("#")
        if len(t) < 3 or t in seen:
            continue
        seen.add(t)
        out.append(t)
        if len(out) >= limit:
            break
    return out

# YouTube playlists on the VerseCanvas channel. These titles MUST match POETRY_PLAYLISTS in verse_canvas_updated.py.
THEME_PLAYLISTS = {
    "longing": "Longing & Heartbreak Poems",
    "romance": "Love Poems & Devotion",
    "grief":   "Poems of Grief & Memory",
    "night":   "Night, Moon & Stars Poetry",
    "hope":    "Poems of Hope & Resilience",
}
ALL_POEMS_PLAYLIST = "Every Poem | VerseCanvas"
SHORTS_MAX_SECS = 180   # YouTube classes vertical videos up to 3:00 as Shorts
DEFAULT_COMMENT = "Which line stayed with you? Tell me below."

def default_youtube_title(title, author, theme=None):
    label = theme_label(theme) if theme in POEM_THEMES else ""
    t = f"{title} by {author} | {label} Poem" if label else f"{title} by {author} | Poem"
    return t[:100].strip()

def _fallback_post_copy(title, author, mood, theme=None):
    mood_word = {"melancholic": "wistful", "serene": "quiet", "inspiring": "uplifting"}.get(mood, "reflective")
    author_tag = "#" + re.sub(r"[^a-z0-9]", "", str(author).lower())
    if theme in POEM_THEMES:
        tags = _clean_hashtags(BASE_HASHTAGS[:4] + POEM_THEMES[theme][3] + MOOD_HASHTAGS.get(mood, [])[:2] + [author_tag])
    else:
        tags = _clean_hashtags(BASE_HASHTAGS + MOOD_HASHTAGS.get(mood, []) + [author_tag])
    return {"caption": f"\"{title}\" by {author} - a {mood_word} poem to sit with tonight.",
            "hashtags": tags, "theme": mood, "source": "fallback",
            "title": default_youtube_title(title, author, theme), "comment": DEFAULT_COMMENT}

def generate_post_copy(title, author, poem_text, mood, theme=None):
    """Ask Gemini for a precise caption + relevant hashtags. Never raises; falls back to a template."""
    fallback = _fallback_post_copy(title, author, mood, theme)
    if not GEMINI_KEY:
        logger.warning("GOOGLE_API_KEY not set - using template caption/hashtags.")
        return fallback

    prompt = (
        "You write captions for short poetry videos on TikTok/YouTube Shorts.\n"
        f"Poem title: {title}\nPoet: {author}\nDetected mood: {mood}\n"
        f"{('Series theme: ' + theme_label(theme) + chr(10)) if theme in POEM_THEMES else ''}"
        f"\nPOEM:\n{poem_text[:3500]}\n\n"
        "Return ONLY JSON with keys: caption, hashtags, theme, title, comment.\n"
        "- caption: 1-2 sentences, max 180 characters, specific to this poem's central image, feeling or idea. "
        "No generic filler, no emojis, do not quote more than 5 consecutive words from the poem, and credit the poet by name.\n"
        "- hashtags: array of 8-10 lowercase hashtags (with #): 3 broad poetry tags, 4-5 tags for this poem's real themes "
        "(e.g. love, grief, nature, time), and one tag for the poet if the poet is well known.\n"
        "- theme: 2-4 word summary of the poem's theme.\n"
        "- title: the YouTube video title, max 80 characters, unique to this poem. Name the poem and the poet when it fits, "
        "plus the feeling or theme, e.g. 'Remember by Christina Rossetti | A Poem About Letting Go'. "
        "Normal title case, no emojis, no ALL CAPS, no clickbait.\n"
        "- comment: one short question (max 110 characters) inviting viewers to say which line or feeling stayed with them."
    )
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.7, "maxOutputTokens": 2048, "responseMimeType": "application/json"}}
    headers = {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}

    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = _session.post(url, headers=headers, json=body, timeout=45)
            if r.status_code in (401, 403):
                logger.warning("Gemini rejected GOOGLE_API_KEY (HTTP %s). Using template caption.", r.status_code)
                break
            if r.status_code in (400, 404):
                logger.warning("Gemini model %s unavailable (HTTP %s); trying next.", model, r.status_code)
                continue
            r.raise_for_status()
            parts = r.json()["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
            data = json.loads(text)
            caption = re.sub(r"\s+", " ", str(data.get("caption", ""))).strip()
            tags = _clean_hashtags(data.get("hashtags"))
            if not caption or len(tags) < 3:
                raise ValueError("Gemini response missing caption/hashtags")
            logger.info("Gemini caption generated with %s", model)
            yt_title = re.sub(r"\s+", " ", str(data.get("title", ""))).strip().strip('"')
            if yt_title.isupper():
                yt_title = yt_title.title()
            if not yt_title or len(yt_title) > 100:
                yt_title = fallback["title"]
            comment = re.sub(r"\s+", " ", str(data.get("comment", ""))).strip()
            if not comment or len(comment) > 200:
                comment = DEFAULT_COMMENT
            return {"caption": caption, "hashtags": tags, "theme": str(data.get("theme", "")).strip(),
                    "title": yt_title, "comment": comment, "source": model}
        except Exception as e:
            logger.warning("Gemini copy failed with %s: %s", model, e)
    return fallback

def _video_duration_secs(path):
    try:
        r = subprocess.run([_ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=60)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception as e:
        logger.debug("Could not read duration: %s", e)
    return 0.0

def _youtube_description(copy, title, author, theme, poem_block, is_short):
    label = theme_label(theme) if theme in POEM_THEMES else ""
    tags = list(copy["hashtags"])[:8]
    if is_short and "#shorts" not in tags:
        tags.append("#shorts")
    poem = poem_block
    if len(poem) > 3000:
        poem = poem[:3000].rsplit("\n", 1)[0] + "\n..."
    parts = [copy["caption"], "",
             f'"{title}" by {author}' + (f" | {label}" if label else ""), "",
             "Subscribe to VerseCanvas for more poems like this.", "",
             poem, "", " ".join(tags)]
    return "\n".join(parts).replace("<", "").replace(">", "")

def write_post_package(video_path, title, author, lines, copy, theme=None, keyword=None, fmt=None):
    """Write everything needed at upload time next to the video:
       <video>.json       uploader metadata (title, description, tags, kind, playlists, thumbnail text, first comment)
       <video>.txt        YouTube description (the uploader moves .json/.txt together with the video)
       <video>_post.txt   TikTok paste-ready caption + poem for manual use"""
    vp = Path(video_path)
    poem_block = "\n".join(normalize_poem_lines(lines)).strip()
    tag_line = " ".join(copy["hashtags"])
    label = theme_label(theme)

    dur = _video_duration_secs(vp)
    kind = ("short" if dur <= SHORTS_MAX_SECS else "long") if dur > 0 else ""
    desc = _youtube_description(copy, title, author, theme, poem_block, kind == "short")
    music_credit = _LAST_MUSIC_CREDIT
    if music_credit and music_credit not in desc:
        desc = f"{desc}\n\n{music_credit}"        # CC BY needs credit

    playlists = []
    if theme in THEME_PLAYLISTS:
        playlists.append(THEME_PLAYLISTS[theme])
    playlists.append(ALL_POEMS_PLAYLIST)

    api_tags = []
    for t in copy["hashtags"] + [str(author), title, "poetry", "poem", "VerseCanvas"]:
        t = str(t).lstrip("#").strip()
        if t and t.lower() not in [x.lower() for x in api_tags]:
            api_tags.append(t[:30])
    meta = {
        "channel": "poetry",
        "title": copy.get("title") or default_youtube_title(title, author, theme),
        "description": desc,
        "tags": api_tags[:15],
        "kind": kind,
        "playlists": playlists,
        "thumbnail_text": title,
        "poet": str(author),
        "theme": label if theme in POEM_THEMES else "",
        "theme_key": theme,
        "keyword": keyword,
        "first_comment": copy.get("comment") or DEFAULT_COMMENT,
        "duration_secs": round(dur, 1),
        "format": fmt,
        "caption_source": copy.get("source", ""),
    }
    vp.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    vp.with_suffix(".txt").write_text(desc, encoding="utf-8")

    tiktok = (
        f"TITLE: {meta['title']}\n"
        f"THEME: {label or 'none'}" + (f" (keyword: {keyword})" if keyword else "") + f"\nFORMAT: {kind or 'unknown'}\n\n"
        f"CAPTION:\n{copy['caption']}\n\n"
        f"HASHTAGS:\n{tag_line}\n\n"
        f"PASTE-READY (caption + hashtags):\n{copy['caption']}\n" + (f"{music_credit}\n" if music_credit else "") + f"{tag_line}\n\n"
        f"{'-' * 40}\nPOEM\n{'-' * 40}\n{title}\nby {author}\n\n{poem_block}\n"
    )
    txt_path = vp.with_name(vp.stem + "_post.txt")
    txt_path.write_text(tiktok, encoding="utf-8")
    logger.info("Upload package saved: %s (+ .json/.txt sidecars, kind=%s, playlists=%s)", txt_path.name, kind or "?", playlists)
    return txt_path

# ----------------- Video joining for multi-part poems ----------------- #
def concat_videos(paths, out_path):
    """Join part videos without re-encoding (all parts share identical settings)."""
    lst = TMP_DIR / "concat_list.txt"
    lines = []
    for p in paths:
        safe = Path(p).resolve().as_posix().replace("'", r"'\''")
        lines.append(f"file '{safe}'")
    lst.write_text("\n".join(lines), encoding="utf-8")
    try:
        _run_ffmpeg(["-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", "-movflags", "+faststart", out_path],
                    timeout=900)
        return
    except Exception as e:
        logger.warning("Stream-copy join failed (%s); re-encoding with MoviePy.", e)
    clips, final = [], None
    try:
        for vp in paths:
            clips.append(VideoFileClip(vp))
        final = concatenate_videoclips(clips, method="compose")
        final.write_videofile(str(out_path), codec="libx264", audio_codec="aac", fps=FPS, threads=RENDER_THREADS,
                              preset=RENDER_PRESET,
                              ffmpeg_params=["-crf", RENDER_CRF, "-movflags", "+faststart", "-pix_fmt", "yuv420p"])
    finally:
        for c in clips:
            try:
                safe_close_clip(c)
            except Exception:
                pass
        try:
            safe_close_clip(final)
        except Exception:
            pass

# ----------------- Main pipeline ----------------- #
def main():
    t0 = time.time()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    final_destination_path = get_next_output_path()
    logger.info("Target output file: %s", final_destination_path)

    # 1) short poem (3-4 min or less)
    theme, keywords = pick_theme()
    if theme:
        logger.info("Theme this run: %s (keywords: %s)", theme_label(theme), ", ".join(keywords))
    fmt, min_secs, max_secs = pick_format()
    logger.info("Format this run: %s (video %.0f-%.0fs)", fmt, min_secs, max_secs)
    poem = fetch_short_poem(keywords, theme, min_secs=min_secs, max_secs=max_secs,
                            strict=(fmt == "long"), long_mode=(fmt == "long"))
    if poem is None:
        logger.warning("No poem fits the long-form window today; making a normal Short and trying long-form again next run.")
        fmt, min_secs, max_secs = "short", MIN_POEM_SECS, SHORT_MAX_SECS
        poem = fetch_short_poem(keywords, theme, min_secs=min_secs, max_secs=max_secs)
    theme, keyword = poem.get("theme"), poem.get("keyword")   # None if it came from the generic fallback
    title, author = poem["title"], poem["author"]
    lines = rechunk_poem_lines(normalize_poem_lines(poem["lines"]))   # same stanzas for audio + captions
    poem_text = " ".join(l for l in lines if l)
    logger.info("Poem: %s - %s (est. %.0fs)", title, author, poem.get("est_secs", 0))

    # 2) mood
    mood = analyze_mood(poem_text)
    logger.info("Detected mood: %s", mood)

    render_parts, parts = should_render_in_parts(lines, max_seconds=MAX_NARRATION_SECS, wpm=DEFAULT_WPM)
    est = estimate_duration_seconds_from_text(poem_text)
    n_clips = max(3, min(8, math.ceil(est / 25.0)))

    # 3) run slow, independent jobs side by side: backgrounds, music, Gemini copy, narration
    def bg_job():
        per_page = max(8, n_clips * 2)
        mood_visual = {"melancholic": "rain", "serene": "calm water", "inspiring": "sunrise"}.get(mood, "nature")
        queries = []
        if theme in POEM_THEMES:
            tv = POEM_THEMES[theme][2]
            queries += [tv, tv.split()[0]]               # e.g. "rain window", then "rain"
        queries += [mood_visual, "nature", "landscape"]
        paths = []
        for q in dict.fromkeys(queries):
            logger.info("Searching Pixabay videos: %s", q)
            hits = search_pixabay_videos(q, per_page=per_page)
            if not hits:
                continue
            paths = choose_and_download_videos(hits, max_clips=n_clips)
            if paths:
                break
        if not paths:
            paths = local_background_fallback(n_clips)
            if paths:
                logger.warning("Pixabay gave no usable videos - reusing %d clip(s) downloaded on earlier runs.", len(paths))
        if not paths:
            raise RuntimeError(f"No background videos: Pixabay returned nothing (see the Pixabay warnings above) and there are "
                               f"no earlier clips in {TMP_DIR} to reuse. Check PIXABAY_API_KEY and your connection.")
        return preprocess_backgrounds(paths)

    def music_job():
        return pick_local_music(poem_text, mood, theme)   # Jamendo match first, then the local poetry_music folder

    def copy_job():
        return generate_post_copy(title, author, poem_text, mood, theme)

    narrations = []   # list of (part_lines, part_title, audio_path, timings)
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_bg, f_music, f_copy = ex.submit(bg_job), ex.submit(music_job), ex.submit(copy_job)

        if render_parts:
            logger.info("Poem exceeds %ds - splitting into %d parts.", MAX_NARRATION_SECS, len(parts))
            for idx, part_lines in enumerate(parts, start=1):
                part_mood = analyze_mood(" ".join(normalize_poem_lines(part_lines)))
                audio, timings = generate_narration(part_lines, part_mood, tag=f"part{idx}")
                narrations.append((part_lines, f"{title} - Part {to_roman(idx)}", audio, timings))
        else:
            audio, timings = generate_narration(lines, mood, tag="full")
            narrations.append((lines, title, audio, timings))

        video_paths = f_bg.result()
        music_path = f_music.result()
        try:
            copy = f_copy.result()
        except Exception as e:
            logger.warning("Caption job failed: %s", e)
            copy = _fallback_post_copy(title, author, mood, theme)

    logger.info("Prep finished in %.0fs - rendering.", time.time() - t0)

    # 4) render
    if len(narrations) == 1:
        part_lines, part_title, audio, timings = narrations[0]
        assemble_video(
            video_paths=list(video_paths), narration_path=audio, music_path=music_path,
            poem_lines=part_lines, out_path=str(final_destination_path),
            poem_title=part_title, poem_author=author, stanza_timings=timings)
    else:
        rendered = []
        for idx, (part_lines, part_title, audio, timings) in enumerate(narrations, start=1):
            out_part = TMP_DIR / f"poem_part_{idx}.mp4"
            assemble_video(
                video_paths=list(video_paths), narration_path=audio, music_path=music_path,
                poem_lines=part_lines, out_path=str(out_part),
                poem_title=part_title, poem_author=author, stanza_timings=timings)
            rendered.append(str(out_part))
        concat_videos(rendered, str(final_destination_path))

    # 5) export caption + hashtags + poem for upload, and remember the poem
    write_post_package(final_destination_path, title, author, lines, copy, theme, keyword, fmt)
    try:
        record_run_result(final_destination_path, poem.get("est_secs"), narrations[0][3] if len(narrations) == 1 else None, fmt)
    except Exception as e:
        logger.warning("Could not record run result: %s", e)
    _remember_poem(title, author)
    logger.info("Done in %.0fs. Output: %s", time.time() - t0, final_destination_path)

if __name__ == "__main__":
    main()
