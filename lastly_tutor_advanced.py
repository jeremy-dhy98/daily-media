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

import sys
import json
import re
from typing import List, Tuple, Optional
import base64
import time
from datetime import datetime, timezone
from pathlib import Path
import math
import random
import tempfile
import shutil
from google import genai
from gtts import gTTS, gTTSError
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import numpy as np
import requests
import io
import tokenize as py_tokenize
import keyword as py_keyword
import numpy as np
from functools import lru_cache
import logging

# PDF + caption helpers
try:
    from tutorial_pdf import (
        generate_pdf_for_tutorial,
        export_pdf_pages_to_pngs,
        generate_share_caption_gemini,
        save_caption_record,
    )
except Exception as _pdf_import_err:
    generate_pdf_for_tutorial = None
    export_pdf_pages_to_pngs = None
    generate_share_caption_gemini = None
    save_caption_record = None
    logging.getLogger(__name__).warning(
        "tutorial_pdf could not be imported – PDF and caption features disabled: %s",
        _pdf_import_err,
    )

# Adapted MoviePy imports for v2:
try:
    # MoviePy v2 common imports
    from moviepy import ImageClip, AudioFileClip, concatenate_videoclips, CompositeVideoClip, TextClip, VideoFileClip, vfx, ColorClip
except ImportError:
    # Fallback to explicit submodules 
    from moviepy.video.VideoClip import ImageClip
    from moviepy.audio.io.AudioFileClip import AudioFileClip
    from moviepy.video.compositing.concatenate import concatenate_videoclips
    from moviepy.video.compositing.CompositeVideoClip import CompositeVideoClip
    from moviepy.video.VideoClip import TextClip, VideoFileClip
    from moviepy.video.fx.all import loop as vfx_loop
    vfx = None

# ── Patch MoviePy's ffmpeg parser to tolerate 'Stream group' lines ───────────
# Must be called here, before any VideoFileClip is constructed, so the patch
# is active for every video load in this process.  See _patch_moviepy_ffmpeg_parser
# for the full explanation.
def _install_safe_ffmpeg_parse_wrapper():
    """
    Install a thin pass-through wrapper around MoviePy's ffmpeg_parse_infos.

    BUG FIXED: the previous wrapper always forwarded a `logger=` keyword.  MoviePy v2's
    ffmpeg_parse_infos(filename, check_duration, fps_source, decode_file, print_infos)
    has NO `logger` parameter, so every VideoFileClip(...) raised
    "TypeError: ffmpeg_parse_infos() got an unexpected keyword argument 'logger'".
    All three background-video load attempts then failed and the pipeline silently
    fell back to the solid (20, 20, 30) colour -> the downloaded Pexels/Pixabay media
    was never shown.

    This wrapper only forwards the keyword arguments the installed MoviePy accepts, so it
    works on v1 and v2.  (Stream-group / tref files are pre-sanitised with ffmpeg at fetch
    time and again right before loading - see _sanitize_video_for_moviepy.)
    """
    import inspect as _inspect
    try:
        import moviepy.video.io.ffmpeg_reader as _ffr
    except Exception:
        return
    _orig = getattr(_ffr, "ffmpeg_parse_infos", None)
    if _orig is None or getattr(_orig, "_tutor_safe_wrapper", False):
        return
    try:
        _accepted = set(_inspect.signature(_orig).parameters)
    except Exception:
        _accepted = None

    def _safe_parse(*args, **kwargs):
        if _accepted is not None:
            kwargs = {k: v for k, v in kwargs.items() if k in _accepted}
        return _orig(*args, **kwargs)

    _safe_parse._tutor_safe_wrapper = True
    _ffr.ffmpeg_parse_infos = _safe_parse


def _patch_moviepy_ffmpeg_parser():
    """Backwards-compatible entry point (see _install_safe_ffmpeg_parse_wrapper)."""
    _install_safe_ffmpeg_parse_wrapper()


_patch_moviepy_ffmpeg_parser()


# --- MoviePy v1/v2 compatibility helpers ---
def set_duration_compat(clip, duration):
    """
    Use clip.with_duration(duration) if available (MoviePy v2),
    otherwise fallback to clip.set_duration(duration) (MoviePy v1).
    """
    if hasattr(clip, "with_duration"):
        return clip.with_duration(duration)
    else:
        return clip.set_duration(duration)

def set_audio_compat(clip, audio_clip):
    """
    Use clip.with_audio(audio_clip) if available, else clip.set_audio(audio_clip).
    Automatically pads the audio with silence if the video clip is longer than the audio 
    to prevent MoviePy OSError crashes during rendering.
    """
    video_dur = getattr(clip, "duration", None)
    audio_dur = getattr(audio_clip, "duration", None)

    # If the video is longer than the audio, pad the audio with silence
    if video_dur is not None and audio_dur is not None and video_dur > audio_dur:
        try:
            # MoviePy v1 import
            from moviepy.editor import CompositeAudioClip
        except ImportError:
            # MoviePy v2 fallback import
            from moviepy.audio.AudioClip import CompositeAudioClip
            
        # Wrap the audio clip to allow padding
        safe_audio = CompositeAudioClip([audio_clip])
        
        # Use your own duration helper to extend the audio to match the video
        audio_clip = set_duration_compat(safe_audio, video_dur)

    # Apply the audio to the video clip based on the MoviePy version
    if hasattr(clip, "with_audio"):
        return clip.with_audio(audio_clip)
    else:
        return clip.set_audio(audio_clip)
        
def resize_compat(clip, **kwargs):
    """
    Use clip.resized(**kwargs) if available, else clip.resize(**kwargs).
    """
    if hasattr(clip, "resized"):
        return clip.resized(**kwargs)
    else:
        return clip.resize(**kwargs)

def subclip_compat(clip, start=0, end=None):
    """
    MoviePy v2 uses subclipped(start, end)
    MoviePy v1 uses subclip(start, end)
    """
    if hasattr(clip, "subclipped"):
        return clip.subclipped(start, end)
    else:
        return clip.subclip(start, end)

def loop_video_compat(clip, duration):
    """
    Loop a video to a target duration (v1 + v2 compatible)
    """
    # MoviePy v2: Loop is an Effect class (the old moviepy.video.fx.loop module is gone)
    try:
        from moviepy.video.fx import Loop as _Loop
        return clip.with_effects([_Loop(duration=duration)])
    except Exception:
        pass
    # MoviePy v1
    try:
        from moviepy.video.fx.loop import loop
        return loop(clip, duration=duration)
    except Exception:
        pass
    reps = int(duration // clip.duration) + 1
    return subclip_compat(concatenate_videoclips([clip] * reps), 0, duration)

def set_fps_compat(clip, fps):
    """
    MoviePy v1 uses set_fps
    MoviePy v2 uses with_fps
    """
    if hasattr(clip, "with_fps"):
        return clip.with_fps(fps)
    else:
        return clip.set_fps(fps)

def safe_resize_width(clip, width=1080):
    """
    FIX 1 – safe_resize_width was called at two places but was never defined,
    causing a NameError that silently broke clip normalization in the final
    assembly loop (swallowed by the surrounding try/except).

    Safely resize a clip to the target width while preserving aspect ratio.
    Compatible with MoviePy v1 (.resize) and v2 (.resized). Never raises.
    """
    try:
        if int(getattr(clip, "w", 0) or 0) == int(width):
            return clip          # already the target width: avoid a per-frame resize filter
        if hasattr(clip, "resized"):
            return clip.resized(width=width)
        return clip.resize(width=width)
    except Exception:
        try:
            cw = getattr(clip, "w", None) or clip.size[0]
            ch = getattr(clip, "h", None) or clip.size[1]
            if cw > 0 and ch > 0:
                scale = width / cw
                new_h = max(1, int(ch * scale))
                if hasattr(clip, "resized"):
                    return clip.resized(height=new_h)
                return clip.resize(height=new_h)
        except Exception:
            pass
    return clip

# Optional: Google Cloud TTS
USE_GOOGLE_CLOUD_TTS = False
try:
    from google.cloud import texttospeech
except Exception:
    texttospeech = None

# -------------------------
# API keys (expect in env)
# -------------------------
GOOGLE_KEY  = (os.getenv("GOOGLE_API_KEY")  or "").strip()
PEXELS_KEY  = (os.getenv("PEXELS_API_KEY")  or "").strip()
PIXABAY_KEY = (os.getenv("PIXABAY_API_KEY") or "").strip()


# --- Client Initialization ---
# Require Gemini key (no fallback script)
if not GOOGLE_KEY:
    sys.exit("ERROR: GOOGLE_API_KEY is required for script generation (Gemini). Set GOOGLE_API_KEY in your environment and retry.")
else:
    try:
        # Initialize the global client using the new SDK standard
        client = genai.Client(api_key=GOOGLE_KEY)
    except Exception as e:
        sys.exit(f"ERROR: Failed to initialize google-genai client with GOOGLE_API_KEY: {e!r}")

# Require at least one image/video provider key
if not (PEXELS_KEY or PIXABAY_KEY):
    sys.exit("ERROR: At least one of PEXELS_API_KEY or PIXABAY_API_KEY must be set in environment to fetch media.")

# ---------- Current Google GenAI SDK helpers ----------
text_model = None
_selected_gemini_model_id: Optional[str] = None


def _model_name_from_obj(model_obj) -> Optional[str]:
    """Return a model name from a model object or dict-like object."""
    try:
        name = getattr(model_obj, "name", None)
        if name:
            return str(name)
    except Exception:
        pass
    try:
        if isinstance(model_obj, dict):
            name = model_obj.get("name")
            if name:
                return str(name)
    except Exception:
        pass
    return None


def _is_rate_or_quota_error(exc: Exception) -> bool:
    """Detect Gemini quota / rate-limit style failures."""
    try:
        s = str(exc).lower()
        return any(tok in s for tok in ("quota", "rate", "429", "resource_exhausted", "limit", "exceeded"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Gemini model selection + resilient requests (checked against Google's deprecation
# page on 6 Dec 2026).  Every text request in this script goes through
# _gemini_generate_text(), which walks a fallback chain so a retired, renamed,
# rate-limited or overloaded model never stops the pipeline.
#
# Override the order without editing code:  set GEMINI_MODELS=model-a,model-b,...
# Needs a recent SDK:  pip install -U google-genai
# ---------------------------------------------------------------------------
GEMINI_PREFERRED_MODELS = (
    "gemini-4-hydrogen",       # fast, generally available, has a free API tier
    "gemini-3.8-flash",
    "gemini-4-neon",           # stronger reasoning, paid tier only
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",   # shutdown no earlier than 7 May 2027
    "gemini-4-carbon",         # deepest and slowest, paid tier only: last resort
)
# Retired, deprecated or auto-rerouted IDs: never picked from the API's model list.
_GEMINI_RETIRED = {
    "gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.5-flash-lite",
    "gemini-3.5-flash", "gemini-3.7-flash", "gemini-4-argon",
    "gemini-3-pro-preview", "gemini-3.1-flash-lite-preview",
}
_GEMINI_NOT_TEXT = ("tts", "live", "image", "embed", "transcribe", "omni", "robotics", "decision",
                    "genie", "lyria", "veo", "imagen", "banana", "computer-use", "audio", "translate",
                    "aqa", "preview", "exp", "thinking")
_gemini_dead_models: set = set()
_gemini_listed_cache: Optional[list] = None


def _gemini_api_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_APIKEY")
            or os.environ.get("GOOGLE_API_KEY") or "").strip()


_gemini_client_cache = None


def _gemini_client():
    """One shared client for the whole run (a temporary client gets closed when garbage-collected)."""
    global _gemini_client_cache
    if _gemini_client_cache is not None:
        return _gemini_client_cache
    key = _gemini_api_key()
    if key:
        try:
            _gemini_client_cache = genai.Client(api_key=key)
            return _gemini_client_cache
        except Exception:
            pass
    return client


def _gemini_version_key(name: str):
    m = re.match(r"gemini-(\d+)(?:\.(\d+))?", name)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)


def _gemini_listed_models(refresh: bool = False) -> list:
    """Text-capable gemini-* models the key can see, newest first (cached; [] if listing fails)."""
    global _gemini_listed_cache
    if _gemini_listed_cache is not None and not refresh:
        return _gemini_listed_cache
    found = []
    try:
        cli = _gemini_client()
        for m in cli.models.list():
            name = (_model_name_from_obj(m) or "").split("/")[-1].strip()
            low = name.lower()
            if not re.match(r"^gemini-\d", low) or low in _GEMINI_RETIRED:
                continue
            if any(tok in low for tok in _GEMINI_NOT_TEXT):
                continue
            found.append(low)
    except Exception as exc:
        print(f"[MODELS] Could not list models ({exc!r}); using the built-in preference list.")
    found = sorted(set(found), key=_gemini_version_key, reverse=True)
    _gemini_listed_cache = found
    return found


def _gemini_candidate_models(refresh: bool = False) -> list:
    """Ordered fallback chain: preferred models first, then anything else the key can use."""
    env = [x.strip() for x in (os.environ.get("GEMINI_MODELS") or "").split(",") if x.strip()]
    preferred = env or list(GEMINI_PREFERRED_MODELS)
    listed = _gemini_listed_models(refresh=refresh)
    chain = []
    for name in preferred:                       # preferred ones the key can see
        if (not listed or name in listed) and name not in chain:
            chain.append(name)
    for name in listed:                          # other usable models, newest first
        if name not in chain:
            chain.append(name)
    for name in preferred:                       # unlisted preferred ones: cheap to try last
        if name not in chain:
            chain.append(name)
    chain = [m for m in chain if m not in _gemini_dead_models]
    return chain or list(preferred)


def _classify_gemini_error(exc: Exception) -> str:
    s = str(exc).lower()
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = None
    if code == 401 or "api key not valid" in s or "api_key_invalid" in s or "api key expired" in s:
        return "auth"
    if (code == 404 or "not found" in s or "no longer available" in s or "is not supported" in s
            or "has been shut down" in s or "deprecated" in s or "not available to new users" in s):
        return "dead"
    if code == 403 or "permission_denied" in s or "billing" in s or "free tier" in s and "not" in s:
        return "dead"                            # this key cannot use this model
    if code == 429 or "resource_exhausted" in s or "quota" in s or "rate limit" in s:
        return "rate"
    if code in (500, 502, 503, 504) or any(t in s for t in ("overloaded", "unavailable", "deadline", "timed out", "timeout", "connection")):
        return "transient"
    return "other"


def _gemini_response_text(resp) -> str:
    try:
        text = (resp.text or "").strip()
        if text:
            return text
    except Exception:
        pass
    try:
        parts = []
        for cand in (getattr(resp, "candidates", None) or []):
            for part in (getattr(getattr(cand, "content", None), "parts", None) or []):
                if getattr(part, "text", None) and not getattr(part, "thought", False):
                    parts.append(part.text)
        return "".join(parts).strip()
    except Exception:
        return ""


def _gemini_generate_text(prompt: str, label: str = "GEMINI", prefer: Optional[str] = None,
                          max_rounds: int = 3):
    """
    Send a text prompt to Gemini and return (text, model_used).
    Walks the fallback chain: a missing/retired model is skipped at once, rate-limited
    and overloaded models fall through to the next one, and only when every model failed
    does it wait (with backoff) and go round again.
    """
    global text_model, _selected_gemini_model_id
    cli = _gemini_client()
    last_exc, tried = None, []
    for rnd in range(max_rounds):
        models = _gemini_candidate_models(refresh=(rnd > 0))
        first = prefer or _selected_gemini_model_id
        if first and first in models:
            models = [first] + [m for m in models if m != first]
        saw_rate = False
        for model in models:
            if model in _gemini_dead_models:
                continue
            tried.append(model)
            try:
                resp = cli.models.generate_content(model=model, contents=prompt)
                text = _gemini_response_text(resp)
                if not text:
                    raise ValueError("Empty Gemini response")
                text_model = model
                _selected_gemini_model_id = model
                return text, model
            except Exception as exc:
                last_exc = exc
                kind = _classify_gemini_error(exc)
                print(f"[{label}] {model} failed ({kind}): {str(exc)[:160]!r}")
                if kind == "auth":
                    raise RuntimeError(f"Gemini API key rejected: {exc!r}") from exc
                if kind == "dead":
                    _gemini_dead_models.add(model)
                elif kind == "rate":
                    saw_rate = True
                elif kind == "transient":
                    time.sleep(1.5)
        wait = min((20 if saw_rate else 4) * (2 ** rnd) + random.random(), 90)
        if rnd < max_rounds - 1:
            print(f"[{label}] Every model failed this round; waiting {wait:.0f}s before round {rnd + 2}/{max_rounds}.")
            time.sleep(wait)
            if len(_gemini_dead_models) >= len(_gemini_candidate_models()):
                _gemini_dead_models.clear()      # last resort: forget "dead" marks and retry
    raise RuntimeError(f"Gemini request failed on every model ({', '.join(dict.fromkeys(tried))}): {last_exc!r}")


def _discover_gemini_text_model(api_key: Optional[str] = None) -> str:
    """Best model to start with (kept for older call sites)."""
    return _gemini_candidate_models()[0]



# ---------------------------------------------------------------------------
# Channel growth helpers (set by daily_workflow.py through environment variables)
#   TUTORIAL_HOOK             one-sentence problem-first opening
#   TUTORIAL_CHALLENGE        closing mini-challenge spoken in the last section
#   TUTORIAL_SERIES           "Project name|part|total" for beginner-project parts
#   TUTORIAL_FIXED_CODE_FILE  exact, tested code for a project part (skips code generation)
#   TUTORIAL_DISPLAY_TITLE    on-video title override (project parts)
# When none of these are set the script behaves exactly as before.
# ---------------------------------------------------------------------------
def _env_text(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _read_fixed_project_code() -> str:
    path = _env_text("TUTORIAL_FIXED_CODE_FILE")
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as _fh:
            return _fh.read().strip("\n") + "\n"
    except Exception as _e:
        print(f"[PROJECT] Could not read fixed code file {path!r}: {_e!r}; falling back to generated code.")
        return ""


def _series_info():
    raw = _env_text("TUTORIAL_SERIES")
    if not raw:
        return None
    try:
        name, part, total = raw.split("|")
        return name.strip(), int(part), int(total)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Example variety across cycles.  daily_workflow.py sets:
#   TUTORIAL_ORDER / TUTORIAL_CYCLE / TUTORIAL_EXAMPLE_HISTORY_FILE
# A short "fingerprint" of each generated example is saved per lesson and cycle, and the
# next cycle's prompt asks Gemini for a clearly different scenario.
# ---------------------------------------------------------------------------
def _example_history_file():
    path = _env_text("TUTORIAL_EXAMPLE_HISTORY_FILE")
    order = _env_text("TUTORIAL_ORDER")
    cycle = _env_text("TUTORIAL_CYCLE") or "1"
    return (path, order, cycle) if path and order else (None, None, None)


def _load_example_history(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _example_fingerprint(code: str) -> str:
    """Names and short strings that identify the scenario an example used."""
    names, strings = [], []
    try:
        import ast as _ast
        tree = _ast.parse(code)
        for node in _ast.walk(tree):
            if isinstance(node, (_ast.FunctionDef, _ast.ClassDef)):
                names.append(node.name)
            elif isinstance(node, _ast.Name) and isinstance(node.ctx, _ast.Store):
                names.append(node.id)
            elif isinstance(node, _ast.Constant) and isinstance(node.value, str):
                v = node.value.strip()
                if 2 <= len(v) <= 24 and "\n" not in v:
                    strings.append(v)
    except Exception:
        names = re.findall(r"^([A-Za-z_]\w*)\s*=", code, flags=re.M)
    names = [n for n in dict.fromkeys(names) if len(n) > 1][:10]
    strings = list(dict.fromkeys(strings))[:8]
    return f"variables/functions: {', '.join(names) or '-'}; sample values: {', '.join(repr(x) for x in strings) or '-'}"


def _variety_addendum() -> str:
    path, order, cycle = _example_history_file()
    if not path:
        return ""
    previous = {c: t for c, t in (_load_example_history(path).get(order) or {}).items() if c != cycle}
    if not previous:
        return ""
    lines = [f"  - cycle {c}: {t}" for c, t in list(previous.items())[-4:]]
    return (
        "\nVariety rule: this lesson has been published before. Earlier examples used:\n"
        + "\n".join(lines)
        + "\nThis time build the example around a clearly DIFFERENT scenario, with different variable names "
          "and different sample values. Teach exactly the same concept.\n"
    )


def _record_example(code: str) -> None:
    path, order, cycle = _example_history_file()
    if not path:
        return
    try:
        data = _load_example_history(path)
        entry = data.setdefault(order, {})
        entry[cycle] = _example_fingerprint(code)
        for old in list(entry.keys())[:-6]:          # keep the last 6 cycles only
            del entry[old]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as exc:
        print(f"[VARIETY] Could not save the example history: {exc!r}")


def _script_style_addendum() -> str:
    """Extra rules for the spoken opening: problem first, no greeting, series recap."""
    lines = []
    hook = _env_text("TUTORIAL_HOOK")
    series = _series_info()
    if hook:
        lines.append(
            f"- Start with this hook as the very first sentence (you may lightly rephrase it, but keep the idea): {hook}"
        )
    lines.append("- Do NOT start with a greeting or the words 'In this video'. Open with the problem or the mistake this solves.")
    lines.append("- Mention one realistic situation where a beginner would need this.")
    if series:
        name, part, total = series
        if part == 1:
            lines.append(f"- This is part 1 of {total} of a beginner project called '{name}'. Say what we will build by the end.")
        else:
            lines.append(f"- This is part {part} of {total} of the project '{name}'. Recap what the earlier parts built in one sentence, then say what today adds.")
    return "\nExtra rules:\n" + "\n".join(lines) + "\n"


def _practical_style_addendum() -> str:
    """Teaching-style rules for generated practical examples (concept lessons)."""
    return (
        "\nTeaching style rules:\n"
        "- Frame the example around a realistic mini-scenario (for example a shopping cart, a to-do list or a score board), not abstract foo/bar names.\n"
        "- Where it fits the topic, first show the COMMON MISTAKE or error a beginner hits (inside try/except so the program keeps running and prints the error name), then show the fix.\n"
        "- NEVER call input() because the code is run automatically and would hang. Simulate what the user would type with variables and add a short comment saying so.\n"
    )


def _narration_style_addendum() -> str:
    """Rules for the per-section narration: recap handling for project parts and the closing challenge."""
    lines = []
    series = _series_info()
    if series:
        name, part, total = series
        lines.append(
            "- Code under a '# ===== RECAP' comment was built in an earlier part of the project. "
            "Summarise each recap section in ONE short sentence (at most 20 words). "
            "Spend your words on code under '# ===== NEW IN PART' - that is today's code - and explain it step by step."
        )
        lines.append(
            "- If the code is under '# ===== UPDATED IN PART', only the lines ending with '# NEW' are today's additions: "
            "explain those step by step and describe everything else in one short sentence per section. "
            "If no line carries '# NEW', all of the code is new, so explain all of it."
        )
        lines.append(f"- In the first section, name the project ('{name}') and say this is part {part} of {total} in one short sentence.")
    challenge = _env_text("TUTORIAL_CHALLENGE")
    if challenge:
        lines.append(
            "- End the narration of the LAST [SECTION] (before any [VISUAL] block) with this closing, spoken naturally "
            f"and keeping its meaning: \"{challenge} Subscribe for a new Python lesson every day.\""
        )
    if not lines:
        return ""
    return "\nAdditional narration rules:\n" + "\n".join(lines) + "\n"


def generate_script(topic: str, length_seconds: int = 45, code_context: str = "") -> str:
    """
    Generate script text with robust retry/backoff and model switching when rate/quota issues are hit.
    Compatible with the current Google GenAI SDK.
    """
    global text_model, _selected_gemini_model_id

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_APIKEY") or ""

    # Ensure model ready
    if text_model is None:
        text_model = _discover_gemini_text_model(api_key=api_key)

    if code_context.strip():
        prompt = (
            f"You are narrating a coding tutorial video about: '{topic}'.\n"
            f"The practical code walkthrough will be shown later with each code section on screen.\n"
            f"Write a brief topic-level opening that explains the concept and why it is useful, "
            f"without referring to specific functions, variable names, or code lines.\n"
            f"Rules:\n"
            f"- Do NOT explain the code line by line; that narration is generated against each displayed section separately.\n"
            f"- Use plain conversational English; no markdown, no bullet points, no headers.\n"
            f"- Target spoken length: {length_seconds} seconds.\n"
            f"Return ONLY the narration text."
        )
    else:
        prompt = (
            f"Write a concise, clear narration script about '{topic}'. "
            f"Target spoken length: {length_seconds} seconds. "
            "Return ONLY narration text."
        )

    prompt += _script_style_addendum()

    raw, _used_model = _gemini_generate_text(prompt, label="SCRIPT")
    return raw

# Clean text and preserve code formatting for syntax check
import re
from typing import List, Tuple

try:
    import black  # Optional: pip install black
except ImportError:
    black = None

# Script cleaning
_CODE_TOKEN = "__CODE_SEGMENT_{}__"
_INLINE_CODE_TOKEN = "__INLINE_CODE_{}__"


def _protect_inline_code(text: str) -> Tuple[str, List[str]]:
    """
    Temporarily replace inline backtick code so prose cleanup does not damage it.
    """
    protected: List[str] = []

    def _store(match: re.Match) -> str:
        protected.append(match.group(0))
        return _INLINE_CODE_TOKEN.format(len(protected) - 1)

    text = re.sub(r"`[^`]+`", _store, text)
    return text, protected


def _restore_inline_code(text: str, protected: List[str]) -> str:
    """
    Restore protected inline backtick code back into the text.
    """
    for i, chunk in enumerate(protected):
        text = text.replace(_INLINE_CODE_TOKEN.format(i), chunk)
    return text


def _protect_code_segments(text: str) -> Tuple[str, List[str]]:
    """
    Temporarily replace code-like segments with placeholders so punctuation
    cleanup does not damage them.
    """
    protected: List[str] = []

    patterns = [
        # Triple-backtick blocks
        r"```[\s\S]*?```",
        # Inline code
        r"`[^`]+`",
        # Python-style quoted strings, including f-strings / raw strings
        r'''(?<!\w)(?:[rubf]{0,3})("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')'''
    ]

    combined = "(" + "|".join(patterns) + ")"

    def _store(match: re.Match) -> str:
        protected.append(match.group(0))
        return _CODE_TOKEN.format(len(protected) - 1)

    text = re.sub(combined, _store, text, flags=re.IGNORECASE)
    return text, protected


def _restore_code_segments(text: str, protected: List[str]) -> str:
    """
    Restore protected code-like segments back into the text.
    """
    for i, chunk in enumerate(protected):
        text = text.replace(_CODE_TOKEN.format(i), chunk)
    return text


def _is_probable_code_line(line: str) -> bool:
    """
    Heuristic detection for un-fenced code lines.
    """
    stripped = line.strip()
    if not stripped:
        return False

    code_starters = (
        "def ", "class ", "import ", "from ", "return ", "yield ",
        "if ", "elif ", "else:", "for ", "while ", "try:", "except ",
        "with ", "async ", "await ", "print(", "raise ", "pass",
        "break", "continue", "@"
    )
    if stripped.startswith(code_starters):
        return True

    if re.match(r"^[A-Za-z_]\w*\s*=\s*.+", stripped):
        return True

    if re.match(r"^\s{4,}\S+", line):
        return True

    if any(op in stripped for op in ("==", "!=", "<=", ">=", ":=", "->", "+=", "-=", "*=", "/=", "//=", "%=")):
        return True

    if stripped.endswith(":") and any(
        k in stripped for k in ("if ", "for ", "while ", "def ", "class ", "try", "except", "with ", "elif ", "else")
    ):
        return True

    return False


def _format_code_segment(code: str) -> str:
    """
    Keep code readable without changing semantics.
    Uses black when available, otherwise does light whitespace cleanup.
    """
    if not code:
        return ""

    code = code.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)

    if black is not None:
        try:
            return black.format_str(code, mode=black.Mode(line_length=88)).strip()
        except Exception:
            pass

    lines = [ln.rstrip() for ln in code.split("\n")]

    # Remove common indentation only when the whole block appears consistently indented
    nonempty = [ln for ln in lines if ln.strip()]
    if nonempty:
        indents = [len(ln) - len(ln.lstrip(" ")) for ln in nonempty]
        min_indent = min(indents)
        if min_indent > 0 and all((not ln.strip()) or ln.startswith(" " * min_indent) for ln in lines):
            lines = [ln[min_indent:] if ln.startswith(" " * min_indent) else ln for ln in lines]

    # Collapse excessive blank lines but keep structure
    out = []
    blank = False
    for ln in lines:
        if not ln.strip():
            if not blank:
                out.append("")
            blank = True
        else:
            out.append(ln)
            blank = False

    return "\n".join(out).strip()


def _split_script_segments(text: str) -> List[Tuple[str, str, bool]]:
    """
    Split text into (kind, content, fenced) segments.
    kind is 'code' or 'prose'.
    fenced is True only for original triple-backtick blocks.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    segments: List[Tuple[str, str, bool]] = []
    buf: List[str] = []
    buf_kind: str | None = None
    buf_fenced = False
    in_fence = False

    def flush() -> None:
        nonlocal buf, buf_kind, buf_fenced
        if buf_kind is not None and buf:
            content = "\n".join(buf).strip("\n")
            if content.strip():
                segments.append((buf_kind, content, buf_fenced))
        buf = []
        buf_kind = None
        buf_fenced = False

    for line in lines:
        stripped = line.strip()

        if stripped.startswith("```"):
            if in_fence:
                buf.append(line)
                flush()
                in_fence = False
                continue
            flush()
            in_fence = True
            buf_kind = "code"
            buf_fenced = True
            buf.append(line)
            continue

        if in_fence:
            buf.append(line)
            continue

        if not stripped:
            if buf_kind is None:
                buf_kind = "prose"
            buf.append(line)
            continue

        line_kind = "code" if _is_probable_code_line(line) else "prose"

        if buf_kind is None:
            buf_kind = line_kind
        elif line_kind != buf_kind:
            flush()
            buf_kind = line_kind

        buf.append(line)

    flush()
    return segments


def _normalize_text_formatting(text: str) -> str:
    """
    Normalize spacing around punctuation, quotes, and parentheses.
    Assumes code-like segments have already been protected.
    """
    if not text:
        return ""

    # Protect inline code first so punctuation cleanup does not change it
    text, inline_protected = _protect_inline_code(text)

    # Collapse repeated spaces/tabs
    text = re.sub(r"[ \t]+", " ", text)

    # Remove spaces before punctuation
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)

    # Remove spaces just inside parentheses / brackets / braces
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    text = re.sub(r"\[\s+", "[", text)
    text = re.sub(r"\s+\]", "]", text)
    text = re.sub(r"\{\s+", "{", text)
    text = re.sub(r"\s+\}", "}", text)

    # Add a space after sentence punctuation when glued to the next token
    text = re.sub(r'([.!?]+)(?=[A-Za-z0-9"“‘(\[])', r"\1 ", text)

    # Add a space after commas/colons/semicolons when needed
    text = re.sub(r'([,;:])(?=[A-Za-z0-9"“‘(\[])', r"\1 ", text)

    # Clean up repeated spaces again
    text = re.sub(r"\s{2,}", " ", text).strip()

    # Restore inline code exactly as it was
    text = _restore_inline_code(text, inline_protected)

    return text


def split_into_sentences(cleaned_script: str) -> list[str]:
    """
    Split cleaned script into readable sentence blocks.
    Keeps sentence-ending punctuation with the sentence.
    """
    if not cleaned_script:
        return []

    text = cleaned_script.strip()

    # Split while preserving punctuation at the end of each sentence.
    parts = re.split(r'([.!?]+["”’)\]]*)\s+', text)

    sentences = []
    buffer = ""

    for i, part in enumerate(parts):
        if i % 2 == 0:
            if part.strip():
                buffer = part.strip()
        else:
            buffer += part
            buffer = buffer.strip()
            if len(buffer.split()) >= 3:
                sentences.append(buffer)
            buffer = ""

    if buffer.strip() and len(buffer.split()) >= 3:
        sentences.append(buffer.strip())

    return sentences


def _clean_prose_segment(text: str) -> str:
    """
    Clean one prose segment.
    """
    text = _normalize_text_formatting(text)
    sentences = split_into_sentences(text)

    filtered = []
    for sent in sentences:
        low = sent.lower()

        if any(kw in low for kw in [
            "link in bio", "follow me", "subscribe", "check out",
            "like and share", "happy coding"
        ]):
            continue

        if any(kw in low for kw in [
            "as an ai", "i am an ai", "this script", "in this response"
        ]):
            continue

        if re.search(r"\b\d+\s*[-to]*\s*\d*\s*seconds\b", low):
            continue

        if len(sent.split()) < 4:
            continue

        filtered.append(sent)

    return "\n\n".join(filtered).strip()


def clean_script(raw_script: str) -> str:
    """
    Clean and format AI-generated script while preserving code examples,
    quotations, punctuation, and readability.
    """
    if not raw_script:
        return ""

    s = raw_script.strip()

    # Protect code-like content first so it is not damaged by cleanup
    s, protected = _protect_code_segments(s)

    # Remove only low-value parentheticals (noise)
    noise_parentheses = [
        r"\(\s*pause\s*\)",
        r"\(\s*laughs?\s*\)",
        r"\(\s*music[^)]*\)",
        r"\(\s*applause\s*\)",
        r"\(\s*scene[^)]*\)",
        r"\(\s*cut[^)]*\)",
    ]
    for pattern in noise_parentheses:
        s = re.sub(pattern, "", s, flags=re.IGNORECASE)

    # Clean markdown / symbols
    # Note: code is already protected, so this will not strip code strings.
    s = re.sub(r"\*+", "", s)
    s = re.sub(r"#\S+", "", s)

    # Normalize punctuation and spacing
    s = _normalize_text_formatting(s)

    # Split into readable sentence blocks
    sentences = split_into_sentences(s)

    filtered = []
    for sent in sentences:
        sent = sent.strip()
        low = sent.lower()

        if not sent:
            continue

        # Remove unwanted content
        if any(kw in low for kw in [
            "link in bio", "follow me", "subscribe", "check out",
            "like and share", "happy coding"
        ]):
            continue

        if any(kw in low for kw in [
            "as an ai", "i am an ai", "this script", "in this response"
        ]):
            continue

        if re.search(r"\b\d+\s*[-to]*\s*\d*\s*seconds\b", low):
            continue

        # Keep meaningful sentences only
        if len(sent.split()) < 4:
            continue

        filtered.append(sent)

    # Fallback if everything was filtered out
    if not filtered:
        fallback = _normalize_text_formatting(raw_script.strip())
        return _restore_code_segments(fallback, protected)

    # Format as readable blocks
    cleaned = "\n\n".join(filtered)

    # Final polish on the restored text
    cleaned = _normalize_text_formatting(cleaned)

    # Restore any protected code segments before returning
    cleaned = _restore_code_segments(cleaned, protected)

    return cleaned


def clean_script_with_code_awareness(raw_script: str) -> str:
    """
    Optional higher-level cleaner that formats fenced code blocks and prose separately.
    Use this if your model output often mixes code and explanation in the same response.
    """
    if not raw_script:
        return ""

    raw_script = raw_script.strip()
    segments = _split_script_segments(raw_script)

    cleaned_parts = []

    for kind, seg, fenced in segments:
        if kind == "code":
            code = seg.strip()

            if code.startswith("```"):
                code = code.split("\n", 1)[1] if "\n" in code else ""
                if code.endswith("```"):
                    code = code[:-3].rstrip()

            code = _format_code_segment(code)

            if not code:
                continue

            if fenced or "\n" in code:
                cleaned_parts.append(f"```python\n{code}\n```")
            else:
                cleaned_parts.append(code)
        else:
            prose = _clean_prose_segment(seg)
            if prose:
                cleaned_parts.append(prose)

    if not cleaned_parts:
        return clean_script(raw_script)

    return "\n\n".join(cleaned_parts).strip()
    
def generate_voice_gtts_with_retry(text: str,
                                   output_path: str,
                                   lang: str = "en",
                                   retries: int = 4,
                                   base_delay: float = 1.0,
                                   force_gender: str | None = None) -> str:
    """
    Generate TTS audio and save to output_path.
    Behavior:
      - If USE_GOOGLE_CLOUD_TTS and google.cloud.texttospeech is available, use Google Cloud TTS
        and pick a real MALE/FEMALE voice (random unless force_gender provided).
      - Otherwise fallback to gTTS and choose a tld that tends to sound different as a proxy
        for gender (gTTS has no gender parameter).
      - If gTTS fails repeatedly, fall back to an offline engine (pyttsx3) when available.
    Parameters:
      text: text to speak
      output_path: path to write mp3
      lang: language code for TTS
      retries: number of attempts (with exponential backoff)
      base_delay: base delay in seconds for backoff
      force_gender: "male", "female", or None (None = random)
    Returns:
      output_path on success; raises RuntimeError on failure.
    """
    import random
    import time
    import os
    import shutil

    # optional offline fallback
    try:
        import pyttsx3
        _PYTTSX3_AVAILABLE = True
    except Exception:
        pyttsx3 = None
        _PYTTSX3_AVAILABLE = False

    gender = force_gender if force_gender in ("male", "female") else random.choice(["male", "female"])
    last_exc = None

    # sets of TLDs to approximate different voice flavors (not a guarantee of gender)
    male_tlds = ["co.uk", "com.au", "ca", "co.nz"]
    female_tlds = ["com", "ie", "co.in", "com.sg"]
    common_tlds = list(set(male_tlds + female_tlds))

    for attempt in range(retries):
        try:
            print(f"[VOICE] Attempt {attempt+1}/{retries} - gender={gender!r} for text: {text[:40]!r}...")
            # --- Preferred path: Google Cloud TTS (real gender control) ---
            if USE_GOOGLE_CLOUD_TTS and 'texttospeech' in globals() and texttospeech is not None:
                try:
                    client = texttospeech.TextToSpeechClient()
                    gender_enum = texttospeech.SsmlVoiceGender.MALE if gender == "male" else texttospeech.SsmlVoiceGender.FEMALE
                    voice = texttospeech.VoiceSelectionParams(
                        language_code=lang or "en-US",
                        ssml_gender=gender_enum,
                    )
                    audio_config = texttospeech.AudioConfig(audio_encoding=texttospeech.AudioEncoding.MP3)
                    synthesis_input = texttospeech.SynthesisInput(text=text)
                    response = client.synthesize_speech(
                        input=synthesis_input,
                        voice=voice,
                        audio_config=audio_config
                    )
                    with open(output_path, "wb") as f:
                        f.write(response.audio_content)
                    print(f"[VOICE:GoogleTTS] Saved {output_path!r} (gender={gender})")
                    return output_path
                except Exception as e:
                    last_exc = e
                    print(f"[WARN] Google Cloud TTS attempt failed: {e!r}")
                    # backoff a bit then fall through to gTTS fallback / retry
                    sleep = base_delay * (2 ** attempt) + random.random() * 0.5
                    time.sleep(sleep)
                    continue

            # --- Fallback: gTTS (no true gender param) ---
            # pick a tld list biased by desired gender for some variety
            tld_choices = male_tlds if gender == "male" else female_tlds
            # sometimes try a cross-tld to diversify
            if random.random() < 0.25:
                tld_choices = common_tlds
            chosen_tld = random.choice(tld_choices)

            # Construct gTTS and save to tmp then move atomically
            tmp = output_path + ".tmp"
            tts = gTTS(text=text, lang=lang, tld=chosen_tld)
            tts.save(tmp)
            try:
                os.replace(tmp, output_path)
            except Exception:
                try:
                    shutil.move(tmp, output_path)
                except Exception:
                    # as last resort, copy then remove
                    shutil.copy(tmp, output_path)
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass
            print(f"[VOICE:gTTS] Saved {output_path!r} with tld={chosen_tld} (proxy gender={gender})")
            return output_path

        except Exception as e:
            last_exc = e
            s = str(e).lower()
            print(f"[WARN] TTS attempt {attempt+1} failed: {e!r}")
            # more conservative backoff for quota-like errors
            if any(tok in s for tok in ("quota", "rate", "429", "limit", "quotaexceeded", "rate limit")):
                sleep = base_delay * (2 ** attempt) + random.random() * 1.0
            else:
                sleep = base_delay * (2 ** attempt) * 0.6 + random.random() * 0.6
            time.sleep(sleep)
            # flip gender for next attempt to vary TLD set
            gender = "female" if gender == "male" else "male"
            continue

    # Final fallback: try offline pyttsx3 if available
    if _PYTTSX3_AVAILABLE:
        try:
            print("[VOICE:pyttsx3] Falling back to pyttsx3 (offline).")
            engine = pyttsx3.init()
            voices = engine.getProperty("voices")
            # attempt to pick a voice vaguely matching requested gender
            if force_gender:
                target = force_gender.lower()
                for v in voices:
                    name_l = (v.name or "").lower()
                    if target in name_l or ("female" in name_l and target == "female") or ("male" in name_l and target == "male"):
                        try:
                            engine.setProperty("voice", v.id)
                            break
                        except Exception:
                            pass
            tmp = output_path + ".tmp"
            engine.save_to_file(text, tmp)
            engine.runAndWait()
            try:
                os.replace(tmp, output_path)
            except Exception:
                try:
                    shutil.move(tmp, output_path)
                except Exception:
                    shutil.copy(tmp, output_path)
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass
            engine.stop()
            print(f"[VOICE:pyttsx3] Saved fallback TTS to {output_path!r}")
            return output_path
        except Exception as e:
            last_exc = e
            print(f"[WARN] pyttsx3 fallback failed: {e!r}")

    raise RuntimeError(f"TTS failed after {retries} attempts; last error: {last_exc!r}")


def clean_tts_text(seg: str) -> str:
    """
    Remove trailing noise from TTS text and strip surrounding balanced quotes/backticks
    so the narrator speaks the inner word/phrase (e.g. "'def'" -> def).

    Keeps contractions like don't intact because those are not balanced quote pairs.
    """
    # remove explicit "end of voice" markers and hashtags
    seg = re.sub(r"end of voice\s*\.*$", "", seg, flags=re.IGNORECASE).strip()
    seg = re.sub(r"#\S+", "", seg)

    # Remove balanced quotes/backticks/curly quotes around words/phrases.
    # This matches a starting quote char, then any content that does not contain
    # quote characters, then the matching closing quote, and replaces with inner text.
    # It will not strip apostrophes inside words (e.g. don't) because those are not balanced pairs.
    try:
        seg = re.sub(
            r"(?P<q>['\"`“”])\s*(?P<inner>[^'\"`“”]+?)\s*(?P=q)",
            lambda m: m.group("inner"),
            seg
        )
    except Exception:
        # In case of an unexpected regex engine issue, fall back to a simpler removal
        seg = seg.replace("`", "").replace("“", "").replace("”", "").replace("'", "").replace('"', "")

    # Collapse repeated whitespace and strip
    seg = re.sub(r"\s{2,}", " ", seg).strip()
    return seg


# --- Programmatic diagram-generation functions via PIL (unchanged) ---
def _load_font(size: int = 36):
    """
    Attempt to load a TTF font; fallback to default if unavailable.
    """
    try:
        return ImageFont.truetype("arial.ttf", size=size)
    except Exception:
        return ImageFont.load_default()

def _text_size(draw: ImageDraw.Draw, text: str, font: ImageFont.ImageFont) -> tuple[int,int]:
    """
    Return width, height of `text` when drawn with `font`, using textbbox.
    """
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    return w, h

# --- Robust text measurement helper (works across Pillow versions) ---
def safe_text_size(draw: ImageDraw.Draw, text: str, font: ImageFont.ImageFont) -> tuple[int,int]:
    """
    Return (width, height) for `text` using the provided draw and font objects,
    trying multiple APIs for compatibility across Pillow versions/builds.
    """
    # try draw.textbbox (modern, gives precise bbox)
    try:
        bbox = draw.textbbox((0, 0), text, font=font)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
        return int(w), int(h)
    except Exception:
        pass

    # try draw.textsize (older API; sometimes missing)
    try:
        ts = draw.textsize(text, font=font)
        return int(ts[0]), int(ts[1])
    except Exception:
        pass

    # try font.getbbox (Pillow >= 8 / newer)
    try:
        bbox = font.getbbox(text)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
        return int(w), int(h)
    except Exception:
        pass

    # try font.getsize (older)
    try:
        gs = font.getsize(text)
        return int(gs[0]), int(gs[1])
    except Exception:
        pass

    # last resort: render to mask
    try:
        mask = font.getmask(text)
        return int(mask.size[0]), int(mask.size[1])
    except Exception:
        pass

    # final fallback: approximate
    avg_char_w = max(6, int(getattr(font, "size", 12) * 0.6))
    w = avg_char_w * max(1, len(text))
    h = int((getattr(font, "size", 12)) * 1.2)
    return int(w), int(h)

def generate_text_overlay_diagram(output_path: str, text: str, width=1024, height=1024,
                                  bg_color="white", text_color="black", font_size=36, margin=50):
    """
    Create an image with the given text overlaid, wrapping lines to fit.
    """
    img = Image.new("RGB", (width, height), color=bg_color)
    draw = ImageDraw.Draw(img)
    font = _load_font(size=font_size)

    # Wrap text to multiple lines so it fits in width - 2*margin
    max_width = width - 2 * margin
    words = text.split()
    lines = []
    current = ""
    for w in words:
        test = current + (" " if current else "") + w
        tw, _ = safe_text_size(draw, test, font)
        if tw <= max_width:
            current = test
        else:
            if current:
                lines.append(current)
            current = w
    if current:
        lines.append(current)

    # Compute total text block height
    _, line_h = safe_text_size(draw, "Ay", font)
    line_height = line_h + 10
    total_h = len(lines) * line_height
    y_text = max(margin, (height - total_h) // 2)

    for line in lines:
        tw, th = safe_text_size(draw, line, font)
        x = (width - tw) // 2
        draw.text((x, y_text), line, fill=text_color, font=font)
        y_text += line_height

    img.save(output_path)
    return output_path

def generate_flowchart_diagram(output_path: str, width=1024, height=1024):
    """
    Draw a simple flowchart: Start -> Input -> Process -> Output -> End.
    """
    img = Image.new("RGB", (width, height), color="white")
    draw = ImageDraw.Draw(img)
    font = _load_font(size=28)

    margin = 100
    step_h = 80
    step_w = int(width * 0.6)
    center_x = width // 2
    steps = ["Start", "Input", "Process", "Output", "End"]
    n = len(steps)
    total_h = n * step_h + (n - 1) * margin
    start_y = (height - total_h) // 2

    for i, label in enumerate(steps):
        top = start_y + i * (step_h + margin)
        left = center_x - step_w // 2
        right = center_x + step_w // 2
        bottom = top + step_h
        if label in ("Start", "End"):
            draw.ellipse([left, top, right, bottom], outline="black", width=4, fill="#e0e0e0")
        else:
            draw.rectangle([left, top, right, bottom], outline="black", width=4, fill="#e0e0e0")
        tw, th = safe_text_size(draw, label, font)
        draw.text((center_x - tw/2, top + step_h/2 - th/2), label, fill="black", font=font)
        if i < n - 1:
            x0 = center_x
            y0 = bottom + 5
            x1 = center_x
            y1 = bottom + margin - 5
            draw.line([(x0, y0), (x1, y1)], fill="black", width=4)
            ah = 8
            draw.polygon([
                (x1, y1),
                (x1 - ah, y1 - ah),
                (x1 + ah, y1 - ah),
            ], fill="black")
    img.save(output_path)
    return output_path

def generate_black_box_diagram(output_path: str, width=1024, height=1024, label="Box"):
    """
    Draw a black box with input/output arrows.
    """
    img = Image.new("RGB", (width, height), color="white")
    draw = ImageDraw.Draw(img)
    font = _load_font(size=36)

    cx, cy = width // 2, height // 2
    box_w, box_h = int(width * 0.4), int(height * 0.2)
    box_x0 = cx - box_w // 2
    box_y0 = cy - box_h // 2
    box_x1 = cx + box_w // 2
    box_y1 = cy + box_h // 2

    draw.rectangle([box_x0, box_y0, box_x1, box_y1], outline="black", width=4, fill="black")
    tw, th = safe_text_size(draw, label, font)
    draw.text((cx - tw/2, cy - th/2), label, fill="white", font=font)

    arrow_y = cy
    start_x = int(width * 0.1)
    end_x = box_x0 - 10
    draw.line([(start_x, arrow_y), (end_x, arrow_y)], fill="black", width=4)
    ah = 10
    draw.polygon([
        (end_x, arrow_y),
        (end_x - ah, arrow_y - ah),
        (end_x - ah, arrow_y + ah),
    ], fill="black")
    tw, th = safe_text_size(draw, "Input", font)
    draw.text((start_x + (end_x - start_x)/2 - tw/2, arrow_y - th - 10), "Input", fill="black", font=font)

    start_x2 = box_x1 + 10
    end_x2 = int(width * 0.9)
    draw.line([(start_x2, arrow_y), (end_x2, arrow_y)], fill="black", width=4)
    draw.polygon([
        (end_x2, arrow_y),
        (end_x2 - ah, arrow_y - ah),
        (end_x2 - ah, arrow_y + ah),
    ], fill="black")
    tw, th = safe_text_size(draw, "Output", font)
    draw.text((start_x2 + (end_x2 - start_x2)/2 - tw/2, arrow_y + 10), "Output", fill="black", font=font)

    img.save(output_path)
    return output_path

def generate_lego_blocks_diagram(output_path: str, width=1024, height=1024, labels=None):
    """
    Draw Lego blocks representation with optional labels.
    """
    img = Image.new("RGB", (width, height), color="white")
    draw = ImageDraw.Draw(img)
    font = _load_font(size=32)

    if labels is None:
        labels = ["A", "B", "C"]
    n = len(labels)
    block_w = int(width * 0.2)
    block_h = int(height * 0.15)
    spacing = int((width - n*block_w) / (n+1))
    y0 = height//2 - block_h//2
    colors = ["#a6cee3","#b2df8a","#fb9a99","#fdbf6f","#cab2d6"]
    for i, lbl in enumerate(labels):
        x0 = spacing + i*(block_w + spacing)
        x1 = x0 + block_w
        y1 = y0 + block_h
        fill = colors[i % len(colors)]
        draw.rectangle([x0, y0, x1, y1], outline="black", width=3, fill=fill)
        tw, th = safe_text_size(draw, lbl, font)
        draw.text((x0 + (block_w-tw)/2, y0 + (block_h-th)/2), lbl, fill="black", font=font)
    img.save(output_path)
    return img

def generate_diagram_for_chunk(chunk_text: str, output_path: str):
    """
    Decide which diagram to generate based on keywords in chunk_text.
    Falls back to generic text-overlay diagram.
    """
    low = chunk_text.lower()
    if "flowchart" in low or ("start" in low and "input" in low and "output" in low):
        return generate_flowchart_diagram(output_path)
    if "lego" in low or "blocks" in low:
        tokens = re.findall(r"[A-Za-z0-9_]+", chunk_text)
        labels = tokens[:3] if tokens else ["A", "B", "C"]
        return generate_lego_blocks_diagram(output_path, labels=labels)
    if "black box" in low or "encapsulation" in low:
        label = chunk_text.split()[0][:10] if chunk_text.split() else "Box"
        return generate_black_box_diagram(output_path, label=label)
    # Otherwise generic
    return generate_text_overlay_diagram(output_path, chunk_text)

# ---------- NEW helper: choose readable text color from a clip/frame ----------
def choose_text_color_from_clip(clip, sample_t=0.5):
    """
    Sample a frame from clip at sample_t seconds (clamped) and return either 'white' or 'black'
    depending on average luminance. Assumes clip.get_frame is available.
    """
    try:
        t = min(max(0.0, sample_t), max(0.0, getattr(clip, "duration", 0.0) - 0.01))
        frame = clip.get_frame(t)  # numpy array HxWx3, RGB
        if frame is None:
            return "white"
        # compute luma
        arr = np.array(frame, dtype=np.float32)
        if arr.ndim == 3 and arr.shape[2] >= 3:
            r, g, b = arr[:,:,0], arr[:,:,1], arr[:,:,2]
            luma = 0.2126*r + 0.7152*g + 0.0722*b
            mean = float(np.mean(luma))
        else:
            mean = float(np.mean(arr))
        # threshold in [0,255]
        return "white" if mean < 140 else "black"
    except Exception:
        return "white"

# ---------- NEW helper: robust text clip creation (TextClip or PIL fallback) ----------
def create_text_clip(text, fontsize=34, color="white", size=(1000, None), method="caption", bg_color=None, duration=None, align="center"):
    """
    Create a text clip robustly across MoviePy versions:
      - Try TextClip(...) call first (common signature)
      - If that fails (unexpected keyword arguments), fallback to PIL rendering and wrap text.
    """
    # Quick attempt at direct TextClip (works on most systems)
    try:
        # Some MoviePy builds expect fontsize; some don't.
        tc = TextClip(text, fontsize=fontsize, color=color, method=method, size=size)
        if duration is not None:
            tc = set_duration_compat(tc, duration)
        return tc
    except TypeError:
        # fallback: try TextClip with 'font' argument only and a default font if available
        try:
            tc = TextClip(text, font="Arial", color=color, size=size, method=method)
            if duration is not None:
                tc = set_duration_compat(tc, duration)
            return tc
        except Exception:
            pass
    except Exception:
        pass

    # PIL rendering fallback
    try:
        # Determine width to wrap to
        w = size[0] if size and size[0] else 1000
        # Choose a font
        try:
            pil_font = ImageFont.truetype("arial.ttf", size=fontsize)
        except Exception:
            pil_font = ImageFont.load_default()

        # Wrap text to width (greedy)
        words = text.split()
        lines = []
        current = ""
        draw_tmp = ImageDraw.Draw(Image.new("RGBA", (10,10)))
        for word in words:
            test = (current + " " + word).strip()
            tw, th = safe_text_size(draw_tmp, test, pil_font)
            if tw <= w or not current:
                current = test
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)

        # compute image height
        _, line_height = safe_text_size(draw_tmp, "Ay", pil_font)
        img_h = int(line_height * len(lines) + 20)
        img_w = int(w + 20)

        if bg_color:
            mode = "RGB"
            bg = bg_color
            img = Image.new(mode, (img_w, img_h), color=bg)
        else:
            mode = "RGBA"
            img = Image.new(mode, (img_w, img_h), color=(0,0,0,0))

        draw = ImageDraw.Draw(img)
        # draw each line centered
        y = 10
        for line in lines:
            tw, th = safe_text_size(draw, line, pil_font)
            x = (img_w - tw) // 2 if align == "center" else 10
            draw.text((x, y), line, font=pil_font, fill=color)
            y += line_height

        # convert PIL image to ImageClip
        clip = ImageClip(np.asarray(img).astype(np.uint8))
        if duration is not None:
            clip = set_duration_compat(clip, duration)
        return clip
    except Exception as e:
        # As last resort, return a blank clip of the requested size/duration
        try:
            fallback = ImageClip(np.zeros((1920,1080,3), dtype=np.uint8))
            if duration is not None:
                fallback = set_duration_compat(fallback, duration)
            return fallback
        except Exception:
            raise RuntimeError("Failed to create text clip: " + str(e))

# ---------- NEW helper: create paragraph overlay fullframe with per-word highlight ----------
def short_phrases(words, max_words: int = 6, max_chars: int = 32):
    """For every spoken word: (the short phrase it belongs to, its position in that phrase)."""
    groups, group = [], []
    for word in words:
        if group and (len(group) >= max_words or len(" ".join(group + [word])) > max_chars):
            groups.append(group)
            group = []
        group.append(word)
        if word[-1] in ".!?:;," and (word[-1] in ".!?" or len(group) >= 3):
            groups.append(group)
            group = []
    if group:
        groups.append(group)
    return [(" ".join(g), i) for g in groups for i in range(len(g))]


def create_paragraph_overlay_fullframe(paragraph: str, highlight_word_index: int,
                                      width: int = 1080, height: int = 1920,
                                      box_width: int = 1000, box_padding: int = 24,
                                      fontsize: int = 56,
                                      base_text_color: tuple = (255,255,255),
                                      highlight_color: tuple = (255,215,0),
                                      box_color: tuple = (0,0,0,180),
                                      bottom_margin: int = 120,
                                      crop_to_box: bool = False,
                                      min_lines: int = 0):
    """
    Create a full-frame RGBA ImageClip containing at bottom-center a semi-opaque rounded
    rectangle with the paragraph text wrapped inside. The word at highlight_word_index
    will be rendered in highlight_color while other words use base_text_color.

    - paragraph: string
    - highlight_word_index: index into the words array (0-based)
    - box_color: RGBA tuple for box fill (e.g. (r,g,b,a))
    - bottom_margin: distance in pixels from the bottom of frame to the bottom of the box
    """
    # Create RGBA canvas (width x height)
    canvas = Image.new("RGBA", (width, height), (0,0,0,0))
    draw = ImageDraw.Draw(canvas)

    # guard box_width so it never exceeds frame
    edge_pad = 16
    max_box_w = max(100, width - 2 * edge_pad)
    rect_w = min(int(box_width), max_box_w)

    # Adaptive fontsize: if requested fontsize causes box to overflow vertically,
    # reduce fontsize stepwise until it fits (down to min_font).
    min_font = 28
    desired_font = int(fontsize)
    chosen_font = None
    chosen_lines = None
    chosen_line_height = None

    # helper to wrap text given a font
    def wrap_for_font(fnt):
        wrap_w = rect_w - 2 * box_padding
        if wrap_w < 40:
            wrap_w = max(40, width - 2*edge_pad - 2*box_padding)
        words = re.findall(r"\S+", paragraph)
        lines = []
        cur = ""
        for w in words:
            test = (cur + " " + w).strip()
            tw, th = safe_text_size(draw, test, fnt)
            if tw <= wrap_w or not cur:
                cur = test
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines

    # Try decreasing font until paragraph fits
    f = desired_font
    while f >= min_font:
        try:
            try:
                pil_font = ImageFont.truetype("arial.ttf", size=f)
            except Exception:
                pil_font = ImageFont.load_default()
            lines = wrap_for_font(pil_font)
            _, line_h = safe_text_size(draw, "Ay", pil_font)
            line_height = int(line_h + max(8, f * 0.12))
            text_h = line_height * len(lines)
            rect_h = int(text_h + 2 * box_padding)
            rect_y1 = height - bottom_margin
            rect_y0 = rect_y1 - rect_h
            # if rect fits with top margin >= edge_pad, accept it
            if rect_y0 >= edge_pad:
                chosen_font = pil_font
                chosen_lines = lines
                chosen_line_height = line_height
                break
            # otherwise decrease font and try again
            f -= 2
        except Exception:
            f -= 2
            continue

    # If still none chosen (very tall paragraph), force the smallest font and clamp box
    if chosen_font is None:
        try:
            chosen_font = ImageFont.truetype("arial.ttf", size=min_font)
        except Exception:
            chosen_font = ImageFont.load_default()
        chosen_lines = wrap_for_font(chosen_font)
        _, line_h = safe_text_size(draw, "Ay", chosen_font)
        chosen_line_height = int(line_h + max(8, min_font * 0.12))
        text_h = chosen_line_height * len(chosen_lines)
        rect_h = int(text_h + 2 * box_padding)
        rect_y1 = height - bottom_margin
        rect_y0 = max(edge_pad, rect_y1 - rect_h)
    else:
        rect_y1 = height - bottom_margin
        rect_h = int(chosen_line_height * len(chosen_lines) + 2 * box_padding)
        rect_y0 = rect_y1 - rect_h

    # keep every box the same height, so one-line and two-line phrases line up
    spare = max(0, min_lines - len(chosen_lines)) * chosen_line_height
    rect_y0 -= spare

    # compute x coords (centered)
    rect_x0 = max(edge_pad, (width - rect_w) // 2)
    rect_x1 = rect_x0 + rect_w

    # draw rounded rectangle for box (keep alpha); Pillow accepts RGBA on RGBA images
    try:
        draw.rounded_rectangle([rect_x0, rect_y0, rect_x1, rect_y1], radius=max(12, int((chosen_font.size if hasattr(chosen_font, 'size') else desired_font) * 0.35)), fill=box_color)
    except Exception:
        draw.rectangle([rect_x0, rect_y0, rect_x1, rect_y1], fill=box_color)

    # draw words line by line, tracking cumulative word indices to find highlight
    word_idx = 0
    y = rect_y0 + box_padding + spare // 2
    for line in chosen_lines:
        line_words = re.findall(r"\S+", line)
        total_line_w = 0
        word_widths = []
        for lw in line_words:
            w_w, _ = safe_text_size(draw, lw + " ", chosen_font)
            word_widths.append(w_w)
            total_line_w += w_w
        # center line in rect
        x = rect_x0 + max(0, (rect_w - total_line_w) // 2)
        for iw, w in enumerate(line_words):
            w_text = w + " "
            w_w = word_widths[iw]
            color = highlight_color if (word_idx == highlight_word_index) else base_text_color
            # PIL fill ignores alpha; use RGB
            if isinstance(color, tuple) and len(color) >= 3:
                fill_col = tuple(int(c) for c in color[:3])
            else:
                fill_col = (255,255,255)
            draw.text((x, y), w_text, font=chosen_font, fill=fill_col)
            x += w_w
            word_idx += 1
        y += chosen_line_height

    # convert to numpy uint8 (H x W x 4)
    arr = np.asarray(canvas).astype(np.uint8)
    if crop_to_box:
        # Keep only the caption box (~1050x350 instead of 1080x1920): 5-6x less
        # memory per word and 5-6x less alpha-blending work per frame.  The caller
        # positions the clip at clip.box_xy.
        _x0 = max(0, int(rect_x0)); _y0 = max(0, int(rect_y0))
        _x1 = min(width, int(rect_x1) + 1); _y1 = min(height, int(rect_y1) + 1)
        clip = ImageClip(np.ascontiguousarray(arr[_y0:_y1, _x0:_x1]))
        clip.box_xy = (_x0, _y0)
        return clip
    clip = ImageClip(arr)
    # clip is full-frame; caller will set duration and positioning (we draw bottom-centered)
    return clip

# -------------------------
# --- Media fetch helpers
# -------------------------
def _validate_downloaded_image(path: str) -> bool:
    """
    Open the file with PIL and verify it is a real, decodable image.
    Returns True when the file is good, False when it is corrupt, truncated,
    or was an HTML error page saved with a .jpg/.png extension.
    """
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 512:
            return False
        from PIL import Image as _PILV
        with _PILV.open(path) as _im:
            _im.verify()          # catches truncated / corrupt headers
        # verify() resets the file pointer — re-open to actually decode a tile
        with _PILV.open(path) as _im:
            _im.load()            # catches files that pass header but fail decode
        return True
    except Exception:
        return False


def _video_has_stream_group_issue(path: str) -> bool:
    """
    Return True when the video's ffmpeg -i output contains a 'Stream group'
    / Track Reference block that breaks MoviePy's ffmpeg_parse_infos parser.
    These blocks appear in Pexels/Pixabay videos built with recent Lavf encoders.
    """
    try:
        import subprocess as _spg
        r = _spg.run(["ffmpeg", "-i", path], capture_output=True, timeout=20)
        raw = (r.stderr or b"").decode("utf-8", errors="replace")
        return "Stream group" in raw
    except Exception:
        return False


def _validate_downloaded_video(path: str) -> bool:
    """
    Use ffprobe to confirm the file has at least one valid video stream.
    Falls back to True when ffprobe is unavailable.
    """
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 1024:
            return False
        import subprocess as _sp2
        result = _sp2.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
            capture_output=True, timeout=20,
        )
        return result.returncode == 0 and b"video" in result.stdout
    except FileNotFoundError:
        return True   # ffprobe not installed — optimistically accept the file
    except Exception:
        return False


# ═════════════════════════════════════════════════════════════════════════
# RENDER-SPEED SETTINGS
# ═════════════════════════════════════════════════════════════════════════
OUT_W, OUT_H = 1080, 1920
# Smallest background rendition we accept, measured AFTER cropping to 9:16.
# 1080 = a 1920x1080 landscape file or a 720x1280 portrait file.  Anything
# bigger (4K!) only costs download + decode time and is never visible behind
# the code / caption panels.  Lower it (e.g. 720) for even faster prep.
BG_VIDEO_MIN_COVER_H = 1080
# libx264 preset for the FINAL render.  compress_local.py re-compresses the
# file later with preset=slow, so the intermediate encode should be fast.
# Options (fast -> slow): ultrafast, superfast, veryfast, faster, fast, medium.
RENDER_PRESET = "veryfast"
RENDER_CRF = "23"


def _cover_h(w, h):
    """Height of the source after a 9:16 cover-crop (the real 'useful' resolution)."""
    try:
        w, h = float(w), float(h)
        if w <= 0 or h <= 0:
            return 0.0
        return h if (w / h) >= (9 / 16) else w * 16 / 9
    except Exception:
        return 0.0


def _pick_rendition(cands, min_cover_h=None):
    """
    cands: list of dicts {"url", "w", "h"}.
    Returns the SMALLEST file whose cropped resolution still meets min_cover_h;
    if none qualifies, the largest available.  Smaller file = faster download,
    faster ffmpeg prep.
    """
    min_cover_h = BG_VIDEO_MIN_COVER_H if min_cover_h is None else min_cover_h
    cands = [c for c in cands if c.get("url")]
    if not cands:
        return None
    ok = [c for c in cands if _cover_h(c.get("w"), c.get("h")) >= min_cover_h]
    if ok:
        return min(ok, key=lambda c: (c.get("w") or 0) * (c.get("h") or 0))["url"]
    return max(cands, key=lambda c: (c.get("w") or 0) * (c.get("h") or 0))["url"]


def _prepare_bg_video(src_path, duration, fps=24, log=None):
    """
    ONE ffmpeg pass that turns whatever was downloaded into exactly what the
    render needs: 1080x1920, `fps`, looped/trimmed to `duration`, no audio,
    fresh container (this also removes the 'Stream group / tref' block that
    breaks MoviePy, so no separate sanitize step is needed).

    Why: MoviePy decodes every frame of the source through a pipe as raw RGB
    and then crops/resizes it in Python.  A 4K frame is ~25 MB; a 1080x1920
    frame is ~6 MB.  Doing the crop/scale in ffmpeg (C, multi-threaded) once is
    far faster than doing it per frame, per section, in Python.
    Returns the new path, or None if anything failed (caller falls back).
    """
    import subprocess as _sp
    try:
        if not os.path.isfile(src_path):
            return None
        out = os.path.splitext(src_path)[0] + f"_ready_{int(math.ceil(duration))}s.mp4"
        if os.path.isfile(out) and os.path.getsize(out) > 2048:
            return out
        vf = (f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=bilinear,"
              f"crop={OUT_W}:{OUT_H},fps={fps},format=yuv420p")
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-stream_loop", "-1", "-i", src_path,
            "-t", f"{float(duration) + 0.5:.2f}",
            "-an", "-sn", "-dn",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            "-map_metadata", "-1", "-movflags", "+faststart",
            out,
        ]
        r = _sp.run(cmd, capture_output=True, timeout=900)
        if r.returncode != 0 or not os.path.isfile(out) or os.path.getsize(out) < 2048:
            if log:
                log.warning("[BG-PREP] ffmpeg failed (exit %s): %s", r.returncode,
                            (r.stderr or b"")[-300:].decode("utf-8", "replace"))
            return None
        if _video_has_stream_group_issue(out):
            if log:
                log.warning("[BG-PREP] output still has a Stream group block; falling back.")
            return None
        if log:
            log.info("[BG-PREP] %s -> %s (%.1f MB)", os.path.basename(src_path),
                     os.path.basename(out), os.path.getsize(out) / 1e6)
        return out
    except Exception as e:
        if log:
            log.warning("[BG-PREP] exception: %s", e)
        return None


def _prepare_bg_image(src_path):
    """
    Cover-crop to 9:16 and resize to 1080x1920 ONCE with PIL, saved as a small
    JPEG.  The renderer then uses a clip that is already the right size, so no
    per-frame crop/resize/on_color is needed.  Falls back to the original path.
    """
    try:
        out = os.path.splitext(src_path)[0] + f"_{OUT_W}x{OUT_H}.jpg"
        if os.path.isfile(out) and os.path.getsize(out) > 512:
            return out
        from PIL import Image as _I, ImageOps as _IO
        with _I.open(src_path) as im:
            try:
                im.draft("RGB", (OUT_W, OUT_H))   # JPEG: decode at reduced size (huge speed-up on big originals)
            except Exception:
                pass
            im = _IO.exif_transpose(im)
            im = im.convert("RGB")
            im = _IO.fit(im, (OUT_W, OUT_H), method=_I.BICUBIC, centering=(0.5, 0.5))
            im.save(out, "JPEG", quality=90)
        return out
    except Exception:
        return src_path


def _download_file(url, dest_path, session=None, timeout=30):
    """Download url to dest_path.  Raises on HTTP errors or empty responses."""
    sess = session or requests
    with sess.get(url, stream=True, timeout=timeout) as r:
        r.raise_for_status()
        size = 0
        with open(dest_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)
                    size += len(chunk)
    if size < 512:
        # Server returned an almost-empty body (e.g. rate-limit HTML page)
        try:
            os.remove(dest_path)
        except Exception:
            pass
        raise ValueError(f"Downloaded file too small ({size} bytes) — likely an error response: {url}")
    return dest_path

def search_pexels_images(query, per_page=80, page=1, orientation="portrait"):
    if not PEXELS_KEY:
        return []
    headers = {"Authorization": PEXELS_KEY}
    url = "https://api.pexels.com/v1/search"
    # The video is 9:16, so ask for portrait photos first (less wasted crop),
    # and fall back to any orientation if that returns nothing.
    for ori in ([orientation, None] if orientation else [None]):
        params = {"query": query, "per_page": per_page, "page": page}
        if ori:
            params["orientation"] = ori
        r = requests.get(url, headers=headers, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
        photos = []
        for p in data.get("photos", []):
            src = p.get("src", {})
            # 'original' can be 6000+ px / 10+ MB.  large2x (~1880 px) is more than
            # enough for a 1080x1920 frame and downloads/decodes ~20x faster.
            photo_url = src.get("large2x") or src.get("portrait") or src.get("large") or src.get("original") or src.get("medium")
            if photo_url:
                photos.append({"id": p.get("id"), "url": photo_url})
        if photos:
            return photos
    return []

def search_pexels_videos(query, per_page=15, page=1):
    if not PEXELS_KEY:
        return []
    headers = {"Authorization": PEXELS_KEY}
    url = "https://api.pexels.com/videos/search"
    # 1) portrait + at least HD   2) any orientation, at least HD   3) anything
    for ori, size in (("portrait", "small"), (None, "small"), (None, None)):
        params = {"query": query, "per_page": per_page, "page": page}
        if ori:
            params["orientation"] = ori
        if size:
            params["size"] = size
        r = requests.get(url, headers=headers, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
        vids = []
        for v in data.get("videos", []):
            cands = []
            for f in v.get("video_files", []):
                if (f.get("file_type") or "").lower() in ("video/mp4", "mp4") and f.get("link"):
                    cands.append({"url": f.get("link"), "w": f.get("width") or 0, "h": f.get("height") or 0})
            # OLD behaviour: always took the TALLEST file (often 4K).  Now: the
            # smallest file that still covers a 1080x1920 frame after cropping.
            chosen = _pick_rendition(cands)
            if chosen:
                vids.append({"id": v.get("id"), "url": chosen})
        if vids:
            return vids
    return []

def search_pixabay_images(query, per_page=50, page=1):
    if not PIXABAY_KEY:
        return []
    url = "https://pixabay.com/api/"
    for ori in ("vertical", "all"):      # 9:16 video -> prefer vertical photos
        params = {
            "key": PIXABAY_KEY,
            "q": query,
            "image_type": "photo",
            "orientation": ori,
            "per_page": per_page,
            "page": page,
            "safesearch": "true"
        }
        r = requests.get(url, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
        hits = []
        for h in data.get("hits", []):
            pic = h.get("largeImageURL") or h.get("webformatURL")   # largeImageURL is capped at 1280 px: already light
            if pic:
                hits.append({"id": h.get("id"), "url": pic})
        if hits:
            return hits
    return []

def search_pixabay_videos(query, per_page=50, page=1):
    if not PIXABAY_KEY:
        return []
    params = {"key": PIXABAY_KEY, "q": query, "per_page": per_page, "page": page}
    url = "https://pixabay.com/api/videos/"
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    data = r.json()
    vids = []
    for h in data.get("hits", []):
        vids_info = h.get("videos", {}) or {}
        # OLD behaviour: always took "large" (frequently 4K).  Now: the smallest
        # rendition (medium / small / large) that still covers 1080x1920 after cropping.
        cands = [{"url": vi.get("url"), "w": vi.get("width") or 0, "h": vi.get("height") or 0}
                 for vi in vids_info.values() if isinstance(vi, dict) and vi.get("url")]
        chosen = _pick_rendition(cands)
        if chosen:
            vids.append({"id": h.get("id"), "url": chosen})
    return vids

def fetch_media_for_topic(topic, num_images_needed, prefer_video_prob=0.5, temp_dir="tmp_media"):
    """
    Fetch either a video or images for the given topic.
    Returns dict: {"type":"video","path":"/tmp/...mp4"} or {"type":"images","paths":[...]}
    Uses Pexels and Pixabay (randomly tries providers). Will try both providers if needed.
    """
    os.makedirs(temp_dir, exist_ok=True)
    providers = ["pexels", "pixabay"]
    random.shuffle(providers)
    want_video = random.random() < prefer_video_prob

    def try_fetch_video(provider):
        """Download a background video, skipping corrupt/unreadable files.
        Tries up to 3 candidates from the search results before giving up."""
        try:
            if provider == "pexels":
                vids = search_pexels_videos(topic, per_page=15)
            else:
                vids = search_pixabay_videos(topic, per_page=50)
            if not vids:
                return None
            random.shuffle(vids)
            candidates = vids[:3]   # try up to 3 to survive one or two bad files
            for choice in candidates:
                url = choice["url"]
                dest = os.path.join(temp_dir, f"bg_video_{provider}_{choice['id']}.mp4")
                try:
                    print(f"[FETCH] Downloading video from {provider}: {url}")
                    _download_file(url, dest)
                except Exception as dl_e:
                    print(f"[WARN] Download failed ({provider}): {dl_e!r}")
                    continue
                # Validate the file has a real video stream before accepting it
                if not _validate_downloaded_video(dest):
                    print(f"[WARN] Video failed integrity check, skipping: {dest}")
                    try:
                        os.remove(dest)
                    except Exception:
                        pass
                    continue

                # Pre-sanitize at fetch time if the video has a Stream group /
                # Track Reference block that breaks MoviePy's ffmpeg parser.
                # Doing this here means VideoFileClip always gets a clean file —
                # no fallback logic needed at load time for this specific issue.
                if _video_has_stream_group_issue(dest):
                    print(f"[FETCH] Stream group / tref detected in {dest} — pre-sanitizing...")
                    _clean = _sanitize_video_for_moviepy(dest)
                    if _clean != dest and os.path.isfile(_clean):
                        # Verify the cleaned file is also valid
                        if _validate_downloaded_video(_clean):
                            print(f"[FETCH] Pre-sanitized OK: {_clean}")
                            dest = _clean
                        else:
                            print(f"[WARN] Pre-sanitized video still invalid, skipping.")
                            continue
                    else:
                        print(f"[WARN] Pre-sanitize failed, skipping this candidate.")
                        continue

                print(f"[FETCH] Video OK: {dest}")
                return dest
            print(f"[WARN] All video candidates from {provider} were corrupt or unreadable.")
            return None
        except Exception as e:
            print(f"[WARN] video fetch failed for {provider}: {e!r}")
            return None

    def try_fetch_images(provider, needed):
        collected = []
        page = 1
        per_page = 80 if provider == "pexels" else 50
        while len(collected) < needed and page < 6:
            try:
                if provider == "pexels":
                    hits = search_pexels_images(topic, per_page=per_page, page=page)
                else:
                    hits = search_pixabay_images(topic, per_page=per_page, page=page)
                if not hits:
                    break
                random.shuffle(hits)
                for h in hits:
                    if len(collected) >= needed:
                        break
                    uid = h.get("id") or abs(hash(h.get("url")))
                    dest = os.path.join(temp_dir, f"img_{provider}_{uid}.jpg")
                    if not os.path.exists(dest):
                        try:
                            _download_file(h["url"], dest)
                        except Exception as e:
                            print(f"[WARN] failed to download {h['url']}: {e!r}")
                            continue
                    # Validate the downloaded file is a real decodable image
                    if not _validate_downloaded_image(dest):
                        print(f"[WARN] Corrupt or undecodable image, skipping: {dest}")
                        try:
                            os.remove(dest)
                        except Exception:
                            pass
                        continue
                    collected.append(dest)
                page += 1
            except Exception as e:
                print(f"[WARN] image search failed for {provider} page {page}: {e!r}")
                break
        return collected

    if want_video:
        for provider in providers:
            vid = try_fetch_video(provider)
            if vid:
                return {"type":"video", "path": vid}
        for provider in providers:
            imgs = try_fetch_images(provider, num_images_needed)
            if len(imgs) >= 1:
                return {"type":"images", "paths": imgs}
    else:
        for provider in providers:
            imgs = try_fetch_images(provider, num_images_needed)
            if len(imgs) >= 1:
                return {"type":"images", "paths": imgs}
        for provider in providers:
            vid = try_fetch_video(provider)
            if vid:
                return {"type":"video", "path": vid}

    # All providers failed — return a sentinel that triggers the solid-colour
    # fallback in the caller rather than crashing the entire pipeline.
    log.warning("[FETCH] All media providers failed for topic '%s' — video will use solid colour background.", topic)
    return {"type": "images", "paths": []}

# --- Practical-example generation & rendering helpers (CLEANED, SINGLE COPY) ---

import os
import sys
import re
import ast
import io
import time
import tokenize as py_tokenize
import keyword as _py_keyword
from functools import lru_cache
from PIL import Image, ImageDraw, ImageFont

# small keyword lists for lightweight syntax highlighting
PY_KEYWORDS = {
    "if", "else", "elif", "for", "while", "in", "range", "print", "def", "return", "import",
    "from", "class", "with", "as", "try", "except", "finally", "break", "continue", "True", "False", "None",
    "and", "or", "not", "pass", "lambda", "yield", "global", "nonlocal", "assert", "async", "await",
    "del", "raise", "is"
}

# default code font tuning
DEFAULT_CODE_FONT_SIZE = 46   # large default for high-visibility rendering
MIN_CODE_FONT_SIZE = 22       # floor so code is always legible on a phone screen
MAX_CODE_FONT_SIZE = 50       # ceiling: ~34 monospace columns across a 1080px-wide panel
CODE_MARGIN_X = 48
CODE_MARGIN_Y = 40
CODE_LINE_SPACING = 12        # breathing room between lines


def _color_for_token(tok: str):
    if re.match(r"^(['\"]).*\1$", tok) or tok.startswith(("'", '"')):
        return (206, 145, 120)
    if re.fullmatch(r"\d+(\.\d+)?", tok):
        return (173, 214, 255)
    if tok in PY_KEYWORDS:
        return (255, 215, 0)
    return (240, 240, 240)


def _code_looks_complete(code: str) -> bool:
    """
    Best-effort completeness check to avoid truncating practical examples too early.
    """
    code = (code or "").strip()
    if not code:
        return False

    lines = [ln.rstrip() for ln in code.splitlines()]
    last_nonempty = ""
    for ln in reversed(lines):
        if ln.strip():
            last_nonempty = ln.strip()
            break

    if not last_nonempty:
        return False

    unfinished_markers = (
        ":", "=", "[", "(", "{", "\\", ",",
        "# 1.", "# 2.", "# 3.", "# 4.",
        "# step", "# part", "# example", "# subsetting", "# selecting", "# range"
    )
    low = last_nonempty.lower()
    if any(low.endswith(marker) for marker in unfinished_markers):
        return False

    if last_nonempty.startswith("#") and any(
        k in low for k in ("range", "subset", "select", "practice", "example", "step", "part")
    ):
        return False

    for left, right in [("(", ")"), ("[", "]"), ("{", "}")]:
        if code.count(left) != code.count(right):
            return False

    if re.search(r"[\+\-\*/%=<>|&^~]$", last_nonempty):
        return False

    return True


def _normalize_code_text(raw_code: str) -> str:
    code = (raw_code or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    code = re.sub(r"^\s*```(?:\w+)?\s*\n?", "", code)
    code = re.sub(r"\n?\s*```\s*$", "", code)
    return code.strip("\n")


def _extract_code_and_explanations(raw: str) -> tuple[str, str]:
    raw = (raw or "").strip()
    if not raw:
        return "", ""

    # FIX: was r"```(?:\w+)?\s*([\s\S]*?)```" (non-greedy *?) which would
    # match only the SHORTEST span between the first pair of triple-backtick
    # fences. When Gemini includes a second fence (e.g. an inline example
    # inside the explanation block) the non-greedy match grabbed only the
    # text up to that inner fence, producing a truncated code block that
    # failed _code_looks_complete() and triggered unnecessary retries.
    # Greedy match ([\s\S]*) takes the longest span, i.e. the whole real
    # code block up to the *last* closing fence — which is what we want.
    mcode = re.search(r"```(?:\w+)?\s*([\s\S]*)```", raw)
    if mcode:
        code = _normalize_code_text(mcode.group(1))
        expl_text = raw[mcode.end():].strip()
        return code, expl_text

    lines = raw.splitlines()
    code_lines = []
    rest_lines = []
    in_code = False

    code_start_re = re.compile(
        r'^\s*(import |from |def |class |print\(|if |for |while |async |with |try:|except:|'
        r'return |assert |raise |lambda |@|#)'
    )

    for L in lines:
        if code_start_re.match(L):
            in_code = True
            code_lines.append(L)
        elif in_code and (L.strip() == "" or L.startswith("    ") or L.startswith("\t") or L.strip().startswith("#")):
            code_lines.append(L)
        else:
            rest_lines.append(L)

    code = _normalize_code_text("\n".join(code_lines))
    expl_text = "\n".join(rest_lines).strip()
    return code, expl_text


def safe_text_size(draw, text, font):
    """
    Cross-version-safe text measurement: returns (width, height).
    """
    try:
        text = text if text is not None else ""
        if not text:
            fs = getattr(font, "size", None)
            if fs is None:
                try:
                    fs = font.getsize("A")[1] if hasattr(font, "getsize") else 12
                except Exception:
                    fs = 12
            return (0, int(fs + 4))

        bbox = draw.textbbox((0, 0), text if text else " ", font=font)
        return (int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1]))
    except Exception:
        try:
            return draw.textsize(text if text else " ", font=font)
        except Exception:
            try:
                fsize = getattr(font, "size", None)
                if fsize is None:
                    fsize = font.getsize("A")[1] if hasattr(font, "getsize") else 12
            except Exception:
                fsize = 12
            est_w = max(1, int(len(text or "") * (fsize * 0.55)))
            est_h = int(fsize + 6)
            return (est_w, est_h)


@lru_cache(maxsize=128)
def load_font(font_name, size):
    """
    Try several likely font filenames on Windows/Linux/macOS; fallback to default.
    """
    candidates = []
    if font_name:
        candidates.append(font_name)

    candidates += [
        "Consolas.ttf",
        "Consola.ttf",
        "Consola.TTF",
        "Courier_New.ttf",
        "Courier New.ttf",
        "Courier.ttf",
        "DejaVuSansMono.ttf",
        "LiberationMono-Regular.ttf",
        "Menlo.ttc",
        "SF-Mono-Regular.otf",
        "RobotoMono-Regular.ttf",
    ]

    for fn in candidates:
        try:
            return ImageFont.truetype(fn, size=size)
        except Exception:
            continue

    sys_dirs = []
    if sys.platform.startswith("win"):
        sys_dirs += [os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")]
    else:
        sys_dirs += [
            "/usr/share/fonts/truetype",
            "/usr/share/fonts",
            "/usr/local/share/fonts",
            "/Library/Fonts",
            "/System/Library/Fonts",
            os.path.expanduser("~/.local/share/fonts"),
            os.path.expanduser("~/.fonts"),
        ]

    for base in sys_dirs:
        try:
            if not os.path.isdir(base):
                continue

            for fn in candidates:
                candidate_path = os.path.join(base, fn)
                if os.path.isfile(candidate_path):
                    try:
                        return ImageFont.truetype(candidate_path, size=size)
                    except Exception:
                        pass

            for entry in os.listdir(base):
                low = entry.lower()
                if ("mono" in low or "console" in low or "courier" in low) and (
                    low.endswith(".ttf") or low.endswith(".otf") or low.endswith(".ttc")
                ):
                    try:
                        return ImageFont.truetype(os.path.join(base, entry), size=size)
                    except Exception:
                        pass
        except Exception:
            continue

    try:
        return ImageFont.load_default()
    except Exception:
        return None


def fit_code_font_size(draw, code_text, box_width, box_height, font_name=None,
                       start_size=DEFAULT_CODE_FONT_SIZE,
                       min_size=MIN_CODE_FONT_SIZE,
                       max_size=MAX_CODE_FONT_SIZE):
    """
    Pick the largest font size that fits the code inside the available box.
    """
    code_text = _normalize_code_text(code_text)
    start_size = max(min_size, min(max_size, start_size))

    def _fits(font):
        lines = code_text.splitlines() or [""]
        max_w = 0
        total_h = 0
        for ln in lines:
            w, h = safe_text_size(draw, ln if ln else " ", font)
            max_w = max(max_w, w)
            total_h += h + CODE_LINE_SPACING
        return max_w <= box_width and total_h <= box_height

    for size in range(start_size, min_size - 1, -1):
        font = load_font(font_name, size)
        try:
            if font is not None and _fits(font):
                return font
        except Exception:
            continue

    return load_font(font_name, min_size)


def wrap_code_to_width(draw, code_text, font, max_width):
    """
    Wrap long lines so code stays inside the available width.
    Display helper only; it does not alter the underlying code.
    """
    code_text = _normalize_code_text(code_text)
    wrapped_lines = []

    for line in code_text.splitlines():
        if not line.strip():
            wrapped_lines.append("")
            continue

        indent_match = re.match(r"^(\s*)", line)
        indent = indent_match.group(1) if indent_match else ""
        content = line[len(indent):]

        current = indent
        for token in re.split(r"(\s+)", content):
            candidate = current + token
            w, _ = safe_text_size(draw, candidate if candidate else " ", font)
            if w <= max_width or not current.strip():
                current = candidate
            else:
                wrapped_lines.append(current.rstrip())
                current = indent + token.lstrip()

        if current.strip() or current == indent:
            wrapped_lines.append(current.rstrip())

    return "\n".join(wrapped_lines).rstrip()


def _fit_blocks_to_target(blocks: list[str], n_sections: int):
    """
    Make blocks exactly n_sections long by merging or splitting while preserving order.
    """
    blocks = [b.strip("\n") for b in blocks if b and b.strip()]
    if not blocks:
        return [""] * n_sections

    if len(blocks) == n_sections:
        return blocks

    if len(blocks) > n_sections:
        merged = []
        total = len(blocks)
        start = 0
        for i in range(n_sections):
            end = round((i + 1) * total / n_sections)
            chunk = "\n\n".join(blocks[start:end]).strip()
            if chunk:
                merged.append(chunk)
            start = end
        while len(merged) < n_sections:
            merged.append("")
        return merged[:n_sections]

    blocks = blocks[:]
    while len(blocks) < n_sections:
        idx = max(range(len(blocks)), key=lambda i: len(blocks[i]))
        target = blocks.pop(idx)
        lines = target.splitlines()
        if len(lines) <= 1:
            blocks.insert(idx, target)
            blocks.append("")
            continue

        mid = max(1, len(lines) // 2)
        left = "\n".join(lines[:mid]).rstrip()
        right = "\n".join(lines[mid:]).rstrip()

        parts = [p for p in (left, right) if p.strip()]
        if parts:
            for offset, part in enumerate(parts):
                blocks.insert(idx + offset, part)
        else:
            blocks.insert(idx, target)
            blocks.append("")

        if len(blocks) == 0:
            blocks = [""] * n_sections
            break

    if len(blocks) > n_sections:
        blocks = blocks[:n_sections]
    while len(blocks) < n_sections:
        blocks.append("")
    return blocks


def _split_code_for_explanations(code_text: str, n_sections: int, language: str = "python"):
    """
    Split code into exactly n_sections parts, trying to keep logical blocks intact.
    """
    code_text = _normalize_code_text(code_text)
    if n_sections <= 1:
        return [code_text]

    if not _code_looks_complete(code_text):
        return [code_text]

    if (language or "").lower() == "python":
        try:
            tree = ast.parse(code_text)
            lines = code_text.splitlines()

            spans = []
            for node in tree.body:
                start = getattr(node, "lineno", None)
                end = getattr(node, "end_lineno", None)
                if start is not None and end is not None:
                    spans.append((start - 1, end))

            blocks = []
            used = set()
            for start, end in spans:
                if 0 <= start < end <= len(lines):
                    blocks.append("\n".join(lines[start:end]).rstrip())
                    used.update(range(start, end))

            leftover = []
            for idx, line in enumerate(lines):
                if idx not in used and line.strip():
                    leftover.append(line)
            if leftover:
                blocks.append("\n".join(leftover).rstrip())

            blocks = [b for b in blocks if b.strip()]
            if blocks:
                return _fit_blocks_to_target(blocks, n_sections)
        except Exception:
            pass

    raw_blocks = re.split(r"\n\s*\n+", code_text)
    blocks = [b.strip("\n") for b in raw_blocks if b.strip()]
    if not blocks:
        blocks = [code_text]

    return _fit_blocks_to_target(blocks, n_sections)


def split_code_into_sections(code: str, desired_sections: int = 3, language: str = "python") -> list[dict]:
    """
    Try to split a single code block into desired_sections logical chunks.
    """
    code = _normalize_code_text(code)
    if not code:
        return []

    if not _code_looks_complete(code):
        return [{"code": code, "explanation": ""}]

    parts = [p.strip() for p in re.split(r"\n\s*\n", code) if p.strip()]
    if len(parts) >= desired_sections:
        groups = []
        per = max(1, len(parts) // desired_sections)
        for i in range(0, len(parts), per):
            groups.append("\n\n".join(parts[i:i + per]).strip())
        # BUG FIXED: `groups[:desired_sections]` used to discard the surplus groups, i.e. silently
        # DROP the last lines of the code.  Merge the surplus into the final group instead.
        if len(groups) > desired_sections:
            groups = groups[:desired_sections - 1] + ["\n\n".join(groups[desired_sections - 1:]).strip()]
        return [{"code": g, "explanation": ""} for g in groups]

    if (language or "").lower() == "python":
        try:
            tree = ast.parse(code)
            lines = code.splitlines()

            spans = []
            for node in tree.body:
                start = getattr(node, "lineno", None)
                end = getattr(node, "end_lineno", None)
                if start is not None and end is not None:
                    spans.append((start - 1, end))

            blocks = []
            used = set()
            for start, end in spans:
                if 0 <= start < end <= len(lines):
                    blocks.append("\n".join(lines[start:end]).rstrip())
                    used.update(range(start, end))

            leftover = []
            for idx, line in enumerate(lines):
                if idx not in used and line.strip():
                    leftover.append(line)
            if leftover:
                blocks.append("\n".join(leftover).rstrip())

            blocks = [b for b in blocks if b.strip()]
            if blocks:
                return [{"code": c, "explanation": ""} for c in _fit_blocks_to_target(blocks, desired_sections)]
        except Exception:
            pass

    lines = code.splitlines()
    if len(lines) <= 8:
        return [{"code": code, "explanation": ""}]

    chunk_size = max(3, len(lines) // desired_sections)
    chunks = []
    for i in range(0, len(lines), chunk_size):
        chunk_lines = lines[i:i + chunk_size]
        chunks.append("\n".join(chunk_lines).rstrip())

    chunks = [c for c in chunks if c.strip()]
    chunks = _fit_blocks_to_target(chunks, desired_sections)
    return [{"code": c, "explanation": ""} for c in chunks]

# ─────────────────────────────────────────────────────────────────────────────
# Budget-driven code sectioning
# ─────────────────────────────────────────────────────────────────────────────
# Long code must ALWAYS be shown in several short sections, each narrated on its own.
# The number of sections is decided by the CODE (what fits on screen at a large font) -
# never by how many paragraphs the model happened to write.  Sections are cut only at
# top-level statement boundaries, so every section is valid, indentation-correct Python,
# and a new section starts at "# Example ..." style headers.
SECTION_FONT_PX       = 40     # font used to size a section (the renderer goes bigger when it can)
SECTION_TEXT_W        = 981    # px of text width inside the code panel (matches the renderer)
SECTION_BUDGET_PX     = 700    # max wrapped-code height of one section at SECTION_FONT_PX
SECTION_MAX_SRC_LINES = 10     # max non-blank source lines in one section
_SECTION_HEADER_RE = re.compile(
    r"^\s*#\s*(example|step|part|section|demo|task|case|exercise|\d+\s*[\.\):]|-{2,}|={2,}|#{2,})", re.I)


def _strip_blank_edges(text: str) -> str:
    """Remove leading/trailing BLANK lines only (indentation of the first line is kept)."""
    lines = (text or "").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(ln.rstrip() for ln in lines)


def _estimate_code_height(text: str) -> int:
    """Rendered height (px) of `text` at SECTION_FONT_PX, using the real wrapping logic."""
    try:
        font = load_font(None, SECTION_FONT_PX)
        draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
        visual = _build_render_lines(text, font, SECTION_TEXT_W)
        _, h = _estimate_render_size(draw, visual, font)
        return int(h) + 44
    except Exception:
        return len(text.splitlines()) * 60 + 44


def _python_block_ranges(code: str):
    """Top-level statements as (start, end) line ranges; comments attach to the statement below."""
    lines = code.split("\n")
    tree = ast.parse(code)
    if not tree.body:
        return lines, []
    starts = []
    for k, node in enumerate(tree.body):
        s = node.lineno - 1
        decos = getattr(node, "decorator_list", None)
        if decos:
            s = min(s, min(d.lineno for d in decos) - 1)
        if k == 0:
            b = 0                                   # leading comments belong to the first block
        else:
            prev_end = tree.body[k - 1].end_lineno  # 0-based index of the line after the previous node
            b = s
            for idx in range(prev_end, s):
                if lines[idx].strip():
                    b = idx                         # first comment in the gap -> belongs to this node
                    break
        if starts and b <= starts[-1]:
            continue                                # e.g. `a = 1; b = 2` on one line
        starts.append(b)
    ranges = [(starts[k], starts[k + 1] if k + 1 < len(starts) else len(lines)) for k in range(len(starts))]
    return lines, ranges


def _generic_block_ranges(code: str):
    """Fallback (non-Python or unparsable code): cut at zero-indent lines that start a statement."""
    lines = code.split("\n")
    cont_re = re.compile(r"^\s*(elif\b|else\b|except\b|finally\b|[\)\]\}])")
    starts = [0]
    for i in range(1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln[0] in " \t" or cont_re.match(ln):
            continue
        prev = next((lines[j] for j in range(i - 1, -1, -1) if lines[j].strip()), "")
        if prev.rstrip().endswith(("\\", ",", "(", "[", "{")):
            continue
        if prev.lstrip().startswith("#") and not prev[:1].isspace():
            continue                                # comment lines stick to the code below them
        starts.append(i)
    return lines, [(starts[k], starts[k + 1] if k + 1 < len(starts) else len(lines)) for k in range(len(starts))]


def split_code_into_sections_by_budget(code: str, language: str = "python") -> list[dict]:
    """
    Split `code` into as many short sections as needed so that every section is comfortably
    readable on screen.  Never drops or reorders code.
    """
    code = _normalize_code_text(code or "").replace("\r\n", "\n").replace("\r", "\n")
    code = _strip_blank_edges(code)
    if not code:
        return []

    lines, ranges = None, None
    if (language or "").lower() == "python":
        try:
            lines, ranges = _python_block_ranges(code)
        except Exception:
            lines, ranges = None, None
    if not ranges:
        lines, ranges = _generic_block_ranges(code)
    if not ranges:
        return [{"code": code, "explanation": ""}]

    def text_of(i, j):
        return _strip_blank_edges("\n".join(lines[ranges[i][0]:ranges[j][1]]))

    def src_count(txt):
        return sum(1 for ln in txt.split("\n") if ln.strip())

    def fits(txt):
        return src_count(txt) <= SECTION_MAX_SRC_LINES and _estimate_code_height(txt) <= SECTION_BUDGET_PX

    def starts_with_header(i):
        first = next((ln for ln in lines[ranges[i][0]:ranges[i][1]] if ln.strip()), "")
        return bool(_SECTION_HEADER_RE.match(first))

    n = len(ranges)

    def pack(i0, i1, limit_px):
        """greedy packing of blocks i0..i1-1 into groups that fit within limit_px"""
        out, i = [], i0
        while i < i1:
            j = i
            while j + 1 < i1:
                txt = text_of(i, j + 1)
                if src_count(txt) > SECTION_MAX_SRC_LINES or _estimate_code_height(txt) > limit_px:
                    break
                j += 1
            out.append((i, j))
            i = j + 1
        return out

    # 1) logical parts: every "# Example ..." / "# Step ..." header starts a new part.
    #    Code before the first header (imports, intro print) stays with the first part.
    header_blocks = [k for k in range(n) if starts_with_header(k)]
    cuts = header_blocks[1:] if header_blocks else []
    bounds = [0] + cuts + [n]
    parts = [(bounds[k], bounds[k + 1]) for k in range(len(bounds) - 1) if bounds[k] < bounds[k + 1]]

    # 2) each part is split only if it does not fit one panel - into the FEWEST sections that
    #    fit, then re-balanced so the sections are of similar size (no full panel + 1-line leftover)
    groups = []
    for (p0, p1) in parts:
        base = pack(p0, p1, SECTION_BUDGET_PX)
        k = len(base)
        if k > 1:
            lo, hi = 160, SECTION_BUDGET_PX
            while lo < hi:
                mid = (lo + hi) // 2
                if len(pack(p0, p1, mid)) <= k:
                    hi = mid
                else:
                    lo = mid + 1
            base = pack(p0, p1, hi)
        groups.extend(base)

    texts = [text_of(a, b) for a, b in groups]
    texts = [x for x in texts if x.strip()]

    # safety net: the sections together must still be exactly the original code
    squash = lambda s: re.sub(r"\s+", "", s)
    if squash("\n".join(texts)) != squash(code):
        return [{"code": code, "explanation": ""}]
    return [{"code": x, "explanation": ""} for x in texts]



def _parse_aligned_practical_narration(
    response_text: str, expected_sections: int
) -> tuple[list[str], str | None]:
    """Parse model narration that is explicitly keyed to the displayed code sections."""
    # tolerate markdown decoration such as **[SECTION 1]**, ### [SECTION 1]: or `[SECTION 1]`
    section_pattern = re.compile(r"(?im)^[ \t\*#_`>\-]*\[SECTION\s+(\d+)\][ \t\*:_`\.\-]*$")
    visual_pattern = re.compile(r"(?im)^[ \t\*#_`>\-]*\[VISUAL\][ \t\*:_`\.\-]*$")
    markers = []
    for match in section_pattern.finditer(response_text or ""):
        markers.append((match.start(), match.end(), "section", int(match.group(1))))
    for match in visual_pattern.finditer(response_text or ""):
        markers.append((match.start(), match.end(), "visual", None))
    markers.sort(key=lambda marker: marker[0])

    explanations = {}
    visual_narration = None
    for index, marker in enumerate(markers):
        _, content_start, kind, section_number = marker
        content_end = markers[index + 1][0] if index + 1 < len(markers) else len(response_text)
        content = (response_text[content_start:content_end] or "").strip()
        if kind == "section":
            if section_number in explanations:
                raise ValueError(f"Duplicate narration marker for section {section_number}")
            if not content:
                raise ValueError(f"Narration for section {section_number} is empty")
            explanations[section_number] = content
        else:
            if visual_narration is not None:
                raise ValueError("Duplicate [VISUAL] narration marker")
            visual_narration = content or None

    expected = set(range(1, expected_sections + 1))
    if set(explanations) != expected:
        missing = sorted(expected - set(explanations))
        extra = sorted(set(explanations) - expected)
        raise ValueError(f"Expected one narration for each code section (missing={missing}, extra={extra})")
    return [explanations[number] for number in range(1, expected_sections + 1)], visual_narration


def generate_practical_example(topic: str, language: str = "python", max_attempts: int = 6) -> dict:
    global text_model, _selected_gemini_model_id

    try:
        log = logging.getLogger("create_video")
    except Exception:
        import logging as _logging
        log = _logging.getLogger("create_video")

    prompt = (
        f"Produce a complete, practical example that demonstrates '{topic}' in {language}.\n"
        "- Provide a SINGLE runnable code block delimited by triple backticks (```), labeled with the language.\n"
        "- The code MUST be 100% complete — every import, every line, every statement needed "
        "to run from top to bottom. Do NOT limit the number of lines; write as many as the topic requires.\n"
        "- NEVER truncate. NEVER use placeholder comments like '# ...' or '# rest of code here'. Write every line in full.\n"
        "- CRITICAL: Write ALL code at MODULE LEVEL only. NEVER wrap it inside a def function() block. "
        "Code must execute line-by-line when the file is run directly.\n"
        "- Your code MUST produce visible output. If using matplotlib/seaborn: the VERY LAST two lines MUST be "
        "plt.tight_layout() then plt.show(). If using only print(): include multiple print() calls. "
        "Never produce code that generates no output.\n"
        "- After the code fence, write ONE explanation paragraph per logical section of the code "
        "(e.g. one for imports, one for data setup, one for the main computation, one for the output/plot). "
        "Each paragraph MUST explain what those SPECIFIC lines do — do not skip any section of the code.\n"
        "- IMPORTANT: Do NOT write a general topic introduction paragraph. "
        "Start the explanations directly with the first section of code.\n"
        "- Separate each explanation paragraph with a blank line.\n"
        "- If a plot is included, add a final paragraph starting exactly with '[VISUAL]' "
        "describing what the plot shows.\n"
        "Return only the code fence then the explanation paragraphs, nothing else."
    )
    fixed_project_code = _read_fixed_project_code()
    if not fixed_project_code:
        prompt += _practical_style_addendum()
        prompt += _variety_addendum()

    def _model_name_from_obj(model_obj):
        try:
            name = getattr(model_obj, "name", None)
            if name:
                return str(name)
        except Exception:
            pass
        try:
            if isinstance(model_obj, dict):
                name = model_obj.get("name")
                if name:
                    return str(name)
        except Exception:
            pass
        return None

    def _is_rate_or_quota_error(exc: Exception) -> bool:
        try:
            s = str(exc).lower()
            return any(tok in s for tok in ("quota", "rate", "429", "resource_exhausted", "limit", "exceeded"))
        except Exception:
            return False

    if text_model is None:
        text_model = _discover_gemini_text_model()

    candidate_models = []
    try:
        listed = list(client.models.list())
        for m in listed:
            name = _model_name_from_obj(m)
            if name:
                candidate_models.append(name)
    except Exception:
        candidate_models = []

    if _selected_gemini_model_id:
        candidate_order = [_selected_gemini_model_id] + [c for c in candidate_models if c != _selected_gemini_model_id]
    else:
        candidate_order = candidate_models or [text_model]

    seen = set()
    deduped = []
    for c in candidate_order:
        if c and c not in seen:
            seen.add(c)
            deduped.append(c)
    candidate_order = _gemini_candidate_models()

    last_exc = None
    for attempt in range(max_attempts):
        model_choice = candidate_order[attempt % len(candidate_order)]
        try:
            if fixed_project_code:
                # Beginner-project part: the code is exact and already tested, so the
                # first generation call is skipped. Narration is still written by Gemini
                # against the displayed code sections below.
                code, expl_text = fixed_project_code, ""
            else:
                raw, model_choice = _gemini_generate_text(prompt, label="PRACTICAL", prefer=model_choice)

                if not raw:
                    raise ValueError("Empty practical response")

                code, expl_text = _extract_code_and_explanations(raw)
            if not code.strip():
                raise ValueError("Could not extract code from practical response")

            if not _code_looks_complete(code):
                raise ValueError("Extracted code looks incomplete; retrying for a fuller block")

            paragraphs = []
            visual_narration = None

            if expl_text:
                # --- NEW: Robust Regex Extraction for [VISUAL] ---
                # This guarantees extraction even if Gemini adds weird newlines or formatting
                visual_match = re.search(r'\[VISUAL\](.*)', expl_text, flags=re.IGNORECASE | re.DOTALL)
                if visual_match:
                    visual_narration = visual_match.group(1).strip()
                    # Strip the visual tag and text out of the main explanation pool
                    expl_text = re.sub(r'\[VISUAL\].*', '', expl_text, flags=re.IGNORECASE | re.DOTALL).strip()
                
                parts = [p.strip() for p in re.split(r'\n\s*\n', expl_text) if p.strip()]
                
                if parts:
                    paragraphs = parts  # use ALL paragraphs — never cap narrator coverage
                else:
                    sents = re.split(r'(?<=[\.\?\!])\s+', expl_text)
                    cur = []
                    for s in sents:
                        if not s.strip() or s.startswith("[VISUAL]"):
                            continue
                        cur.append(s.strip())
                        if len(cur) >= 2:
                            paragraphs.append(" ".join(cur))
                            cur = []
                    if cur:
                        paragraphs.append(" ".join(cur))
                if not paragraphs:
                    paragraphs = [expl_text.strip()[:400]]
            else:
                paragraphs = ["Here's a short practical snippet demonstrating the concept."]

            # The number of sections comes from the CODE, never from how many paragraphs the
            # model wrote (one long paragraph used to produce ONE giant, unreadable panel).
            try:
                sections = split_code_into_sections_by_budget(code, language=language)
            except Exception as _sec_e:
                log.warning("[PRACTICAL] budget sectioning failed (%s); using legacy splitter", _sec_e)
                sections = []
            if not sections:
                try:
                    sections = split_code_into_sections(code, desired_sections=len(paragraphs) or 1, language=language)
                except Exception:
                    sections = [{"code": code, "explanation": ""}]
            log.info("[PRACTICAL] code split into %d section(s): %s", len(sections),
                     [len([ln for ln in s["code"].splitlines() if ln.strip()]) for s in sections])

            sections = [sec for sec in sections if (sec.get("code") or "").strip()]
            if not sections:
                sections = [{"code": code, "explanation": ""}]

            for idx, sec in enumerate(sections):
                sec["explanation"] = paragraphs[idx] if idx < len(paragraphs) else (paragraphs[-1] if paragraphs else "")

            # Re-author the spoken explanations against the exact code chunks
            # that the renderer will display. The initial response's prose is
            # not safe to pair by paragraph order after code has been split.
            section_code = [sec.get("code", "").strip() for sec in sections]
            produces_visual = _code_has_plotting_statements(code)
            required_markers = "\n\n".join(
                f"[SECTION {idx + 1}]\nspoken explanation"
                for idx in range(len(section_code))
            )
            if produces_visual:
                required_markers += "\n\n[VISUAL]\nwhat the generated visual represents"
            aligned_prompt = (
                f"You are narrating a {language} coding tutorial about '{topic}'.\n"
                "Write one accurate, spoken explanation for EACH displayed code section below. "
                "Explain only what that section's code does, in the order it appears. "
                "Name the relevant functions, variables, values, and control flow. "
                "Do not describe code that is not in that section, invent output, or give a general introduction.\n"
                "Keep each section's narration short enough to read on a phone screen: about 40 to 80 words "
                "(3 to 5 sentences), plain text, no markdown, no bullet points.\n"
                "If the complete example produces a chart or other visual, also describe what that visual "
                "actually represents using the code and data shown; do not use a generic 'here is the output' line.\n"
                "Return exactly the following blocks and no other headings. Replace each placeholder with "
                "spoken narration; do not omit or renumber any section marker:\n"
                f"{required_markers}\n\n"
                + (
                    "The code produces a visual, so the final [VISUAL] block is required.\n\n"
                    if produces_visual
                    else "The code does not produce a chart or other visual; do not include [VISUAL].\n\n"
                )
                + f"Complete code:\n```{language}\n{code}\n```\n\n"
                + "Exact code displayed in each section:\n"
                + "\n\n".join(
                    f"[SECTION {idx + 1} CODE]\n```{language}\n{chunk}\n```"
                    for idx, chunk in enumerate(section_code)
                )
            )
            aligned_prompt += _narration_style_addendum()
            aligned_explanations, aligned_visual, _aligned_err = None, None, None
            for _aligned_try in range(3):
                aligned_text, model_choice = _gemini_generate_text(aligned_prompt, label="NARRATION", prefer=model_choice)
                try:
                    aligned_explanations, aligned_visual = _parse_aligned_practical_narration(
                        aligned_text, len(sections)
                    )
                    break
                except Exception as _pe:
                    _aligned_err = _pe
                    log.warning("[PRACTICAL] narration/section alignment failed (try %d/3): %s",
                                _aligned_try + 1, _pe)
            if aligned_explanations is None:
                raise _aligned_err
            for idx, explanation in enumerate(aligned_explanations):
                sections[idx]["explanation"] = explanation
            if aligned_visual:
                visual_narration = aligned_visual
            elif produces_visual:
                raise ValueError("The aligned narration omitted the required description of the generated visual")

            joined_code = "\n\n".join([s["code"] for s in sections if s.get("code", "").strip()])

            if not _code_looks_complete(joined_code):
                raise ValueError("Final joined code still looks incomplete")

            _selected_gemini_model_id = model_choice
            text_model = model_choice

            if not fixed_project_code:
                _record_example(joined_code)

            return {
                "code": joined_code,
                "explanations": [s["explanation"] for s in sections],
                "language": language,
                "sections": sections,
                "visual_narration": visual_narration,
            }

        except Exception as e:
            last_exc = e
            time.sleep(0.5 * (2 ** attempt))
            if _is_rate_or_quota_error(e):
                continue
            continue

    raise RuntimeError(f"generate_practical_example failed: {last_exc!r}")

def _syntax_color_for_token(tok_type, tok_text):
    if tok_type == py_tokenize.NAME:
        if _py_keyword.iskeyword(tok_text) or tok_text in PY_KEYWORDS:
            return (120, 220, 255, 255)
        return (240, 240, 240, 255)
    if tok_type == py_tokenize.STRING:
        return (160, 255, 170, 255)
    if tok_type == py_tokenize.NUMBER:
        return (255, 210, 140, 255)
    if tok_type == py_tokenize.COMMENT:
        return (170, 170, 170, 255)
    if tok_type == py_tokenize.OP:
        return (235, 235, 235, 255)
    return (240, 240, 240, 255)


def _generic_color_for_piece(piece: str):
    p = (piece or "").strip()
    if not p:
        return (240, 240, 240, 255)
    if _py_keyword.iskeyword(p):
        return (120, 220, 255, 255)
    if re.fullmatch(r"\d+(\.\d+)?", p):
        return (255, 210, 140, 255)
    if re.match(r"^(['\"]).*\1$", p) or p.startswith(("'", '"')):
        return (160, 255, 170, 255)
    if p.startswith("#"):
        return (170, 170, 170, 255)
    return (240, 240, 240, 255)


def _tokenize_python_line(line: str):
    """
    Tokenize one logical line of Python code into (text, color) runs.

    KEY FIX: py_tokenize tells us each token's start/end column.  We use
    those positions to reconstruct the *exact* whitespace that appeared in
    the original source between tokens, so 'for item' never merges into
    'foritem' and 'if 2' never becomes 'if2int'.
    """
    line = (line or "").replace("\t", "    ")
    try:
        raw_toks = []
        sio = io.StringIO(line + "\n")
        for tok in py_tokenize.generate_tokens(sio.readline):
            if tok.type in (py_tokenize.ENCODING, py_tokenize.NL,
                            py_tokenize.NEWLINE, py_tokenize.ENDMARKER):
                continue
            if tok.type in (py_tokenize.INDENT, py_tokenize.DEDENT):
                continue
            if not tok.string:
                continue
            raw_toks.append(tok)

        if not raw_toks:
            raise ValueError("no tokens")

        runs = []
        cursor = 0   # current character position within `line`

        for tok in raw_toks:
            tok_start_col = tok.start[1]   # column where this token begins

            # Emit any gap (spaces) between the cursor and this token's start
            if tok_start_col > cursor:
                gap = line[cursor:tok_start_col]
                if gap:
                    # Spaces keep the default foreground colour
                    runs.append((gap, (240, 240, 240, 255)))

            text  = tok.string
            color = _syntax_color_for_token(tok.type, text)
            runs.append((text, color))
            cursor = tok.end[1]   # advance past this token

        # Anything left after the last token (e.g. trailing comment not caught)
        if cursor < len(line):
            tail = line[cursor:]
            if tail.strip():
                runs.append((tail, _generic_color_for_piece(tail.strip())))

        if runs:
            return runs
        # runs is empty even though tokenizer didn't raise — fall through

    except Exception:
        pass

    # Fallback: split on whitespace boundaries, preserving spaces as tokens.
    # Handles complex f-strings and other constructs py_tokenize rejects.
    pieces = re.findall(r"\s+|[^\s]+", line)
    return [(p, _generic_color_for_piece(p)) for p in pieces]


def _wrap_colored_runs(draw, runs, font, max_width):
    """
    Wrap one logical line of colored runs into visual lines no wider than max_width.

    BUG FIXED: a token wider than the whole line (a long comment or string literal -
    both are single tokens) used to be placed on an empty line WITHOUT being split.
    render_code_to_image then saw "does not fit" and kept shrinking the font until the
    longest comment fitted, so every panel ended up with tiny text.  Now:
      * a token that fits on a fresh line is moved down intact (identifiers never split);
      * a long multi-word token (comment / string) is split at a word boundary;
      * only a single token wider than a whole line is split mid-token;
      * continuation lines get a hanging indent ("# " for comments) so wrapped code stays
        readable and its structure is still obvious.
    """
    lines = []

    def _w(s):
        return safe_text_size(draw, s, font)[0]

    # ---- continuation prefix (hanging indent) -------------------------------------
    first_text = next((t for t, _ in runs if t), "")
    lead = first_text if first_text.isspace() else ""
    body_text = "".join(t for t, _ in runs)[len(lead):]
    is_comment = body_text.lstrip().startswith("#")
    cont_prefix = lead + ("# " if is_comment else "    ")
    cont_color = (170, 170, 170, 255) if is_comment else (240, 240, 240, 255)
    cont_w = _w(cont_prefix)
    if cont_w > max_width * 0.45:          # indent too deep to be useful
        cont_prefix, cont_w = "", 0

    state = {"text": "", "runs": [], "w": 0, "body": False, "cont": False}

    def add(txt, color, w, body=True):
        state["text"] += txt
        state["runs"].append((txt, color))
        state["w"] += w
        if body:
            state["body"] = True

    def brk():
        """finish the current visual line and start a continuation line"""
        if state["runs"]:
            lines.append((state["text"], state["runs"]))
        state["text"], state["runs"], state["w"] = "", [], 0
        state["body"], state["cont"] = False, True
        if cont_prefix:
            add(cont_prefix, cont_color, cont_w, body=False)

    def place(raw_text, color):
        """place one run, wrapping / splitting it if it does not fit"""
        if raw_text.isspace():
            w = _w(raw_text)
            if state["w"] + w <= max_width:
                add(raw_text, color, w, body=False)
            elif state["body"]:
                brk()                       # drop the whitespace at the wrap point
            return

        piece = raw_text
        guard = 0
        while piece and guard < 400:
            guard += 1
            avail = max_width - state["w"]
            w_piece = _w(piece)
            if w_piece <= avail:
                add(piece, color, w_piece)
                piece = ""
                break

            multi_word = " " in piece.strip()
            if state["body"] and not multi_word and w_piece <= max_width - cont_w:
                brk()                       # whole token fits on a fresh line
                continue

            # longest prefix that still fits on this line (binary search)
            lo, hi = 0, len(piece)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if _w(piece[:mid]) <= avail:
                    lo = mid
                else:
                    hi = mid - 1
            split_at = lo
            if 0 < split_at < len(piece) and piece[split_at] != " ":
                sp = piece.rfind(" ", 0, split_at)
                if sp > 0:
                    split_at = sp + 1       # break at a word boundary
            if split_at <= 0:
                if state["body"]:
                    brk()
                    continue
                split_at = 1                # glyph wider than the line: force progress
            head = piece[:split_at]
            add(head, color, _w(head))
            piece = piece[split_at:].lstrip(" ")
            if piece:
                brk()

    # Group runs that touch each other (no space between them) into chunks, so that e.g.
    # `{fruits}")` is kept together instead of leaving a lone `")` on the next line.
    chunks, cur = [], []
    for run in runs:
        txt = run[0]
        if not txt:
            continue
        if txt.isspace():
            if cur:
                chunks.append(cur)
                cur = []
            chunks.append([run])
            continue
        if cur and (cur[-1][0].endswith(" ") or txt.startswith(" ")):
            chunks.append(cur)
            cur = []
        cur.append(run)
    if cur:
        chunks.append(cur)

    for chunk in chunks:
        joined = "".join(tx for tx, _ in chunk)
        if len(chunk) > 1 and " " not in joined:          # an unbreakable multi-token "word"
            wc = _w(joined)
            if state["w"] + wc <= max_width:
                for tx, col in chunk:
                    add(tx, col, _w(tx))
                continue
            if state["body"] and wc <= max_width - cont_w:
                brk()
                for tx, col in chunk:
                    add(tx, col, _w(tx))
                continue
        for tx, col in chunk:
            place(tx, col)

    if state["runs"] and (state["body"] or not state["cont"]):
        lines.append((state["text"], state["runs"]))
    return lines


def _build_render_lines(code_text: str, font, max_width: int, language: str = "python"):
    """
    Convert code into wrapped visual lines, each line being a list of colored runs.
    Wrapping happens before drawing, which keeps highlighting aligned.

    Indentation is preserved by always expanding tabs to 4-space units BEFORE
    tokenising so the leading-space runs carry the correct pixel width.
    """
    code_text = _normalize_code_text(code_text)
    # Always convert tabs to 4 spaces so indent columns are deterministic
    code_text = code_text.expandtabs(4)
    draw_tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    visual_lines = []
    source_lines = code_text.splitlines() or [""]

    for src in source_lines:
        if not src.strip():
            # Blank line: emit a single non-empty placeholder so line height is counted
            visual_lines.append([(" ", (240, 240, 240, 255))])
            continue

        if (language or "").lower() == "python":
            # Tokenize the already tab-expanded line
            runs = _tokenize_python_line(src)
        else:
            runs = [(p, _generic_color_for_piece(p)) for p in re.findall(r"\s+|[^\s]+", src)]

        # If tokenizer returned nothing, fall back to a full-line grey run
        if not runs:
            runs = [(src, (240, 240, 240, 255))]

        wrapped = _wrap_colored_runs(draw_tmp, runs, font, max_width=max_width)
        if wrapped:
            visual_lines.extend([runs_line for _, runs_line in wrapped])
        else:
            visual_lines.append(runs)

    return visual_lines


def _estimate_render_size(draw, visual_lines, font):
    max_w = 0
    total_h = 0
    for runs in visual_lines:
        line_text = "".join(piece for piece, _ in runs) if isinstance(runs, list) else str(runs)
        w, h = safe_text_size(draw, line_text if line_text else " ", font)
        max_w = max(max_w, w)
        total_h += h + CODE_LINE_SPACING
    return max_w, total_h


def render_code_to_image(code: str, out_path: str, width: int = 1000, padding: int = 28,
                         max_w: int | None = None, max_h: int | None = None,
                         font_name: str | None = None, base_font_size: int = DEFAULT_CODE_FONT_SIZE,
                         bg_color=(18, 14, 18, 255), default_fg=(240, 240, 240, 255),
                         allow_wrap: bool = True, language: str = "python",
                         fill_width: bool = False, no_clip: bool = False):
    """
    Render code into an image with wrap-aware syntax coloring.
    fill_width=True makes the image exactly max_w wide (no later up/down-scaling, so the
    text stays crisp and is the size that was measured).
    Indentation is preserved by measuring leading spaces using the monospace font's
    actual space-width so every indent level lines up exactly on screen.
    """
    # ── Normalise and expand tabs to spaces before any measurement ──
    code = _normalize_code_text(code)
    # Always expand tabs to 4-space indents so indentation is deterministic
    code = code.expandtabs(4)

    max_w = max_w or width
    max_h = max_h or int(width * 2)
    draw_tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))

    chosen_font = None
    chosen_lines = None
    chosen_size = None

    # Prefer the largest font that still fits; step down by 1 px for precision
    start_fs = min(MAX_CODE_FONT_SIZE, max(base_font_size, MIN_CODE_FONT_SIZE))
    for fs in range(start_fs, MIN_CODE_FONT_SIZE - 1, -1):
        font = load_font(font_name, fs)
        # Use a slightly tighter inner width to avoid right-edge clipping
        inner_max_w = max(10, int(max_w - padding * 2) - 8)

        try:
            if allow_wrap:
                visual_lines = _build_render_lines(code, font, inner_max_w, language=language)
            else:
                visual_lines = [[(ln, default_fg)] for ln in (code.splitlines() or [""])]

            w_est, h_est = _estimate_render_size(draw_tmp, visual_lines, font)
            w_est += padding * 2
            h_est += padding * 2

            if w_est <= max_w and h_est <= max_h:
                chosen_font = font
                chosen_lines = visual_lines
                chosen_size = fs
                break
        except Exception:
            continue

    if chosen_font is None:
        chosen_size = MIN_CODE_FONT_SIZE
        chosen_font = load_font(font_name, chosen_size)
        inner_max_w = max(10, int(max_w - padding * 2) - 8)
        chosen_lines = _build_render_lines(code, chosen_font, inner_max_w, language=language)

    # Second pass: if still too tall, shrink one px at a time
    w_est, h_est = _estimate_render_size(draw_tmp, chosen_lines, chosen_font)
    if h_est + padding * 2 > max_h:
        for fs in range(chosen_size, MIN_CODE_FONT_SIZE - 1, -1):
            font = load_font(font_name, fs)
            inner_max_w = max(10, int(max_w - padding * 2) - 8)
            try:
                visual_lines = _build_render_lines(code, font, inner_max_w, language=language)
                w_est, h_est = _estimate_render_size(draw_tmp, visual_lines, font)
                if w_est + padding * 2 <= max_w and h_est + padding * 2 <= max_h:
                    chosen_font = font
                    chosen_lines = visual_lines
                    chosen_size = fs
                    break
            except Exception:
                continue

    # ── Measure a single space width for indent alignment ──
    # In a monospace font every char is the same width; for proportional fallbacks
    # we use the space character as the indent unit to keep columns aligned.
    try:
        _space_w, _ = safe_text_size(draw_tmp, " ", chosen_font)
        _space_w = max(1, _space_w)
    except Exception:
        _space_w = max(1, int(chosen_size * 0.55))

    max_line_w = 0
    line_heights = []
    for runs in chosen_lines:
        line_text = "".join(piece for piece, _ in runs)
        w, h = safe_text_size(draw_tmp, line_text if line_text else " ", chosen_font)
        max_line_w = max(max_line_w, w)
        line_heights.append(h)

    # Size canvas to content (capped at max dimensions)
    img_w = max_w if fill_width else min(max_w, max_line_w + padding * 2)
    _full_h = sum(int(h + CODE_LINE_SPACING) for h in line_heights) + padding * 2
    # no_clip=True: never cut off lines of code (the caller scales the finished panel down to fit
    # instead).  A clipped panel meant the narrator described lines the viewer could not see.
    img_h = _full_h if no_clip else min(max_h, _full_h)
    img_w = max(260, int(img_w))
    img_h = max(120, int(img_h))

    img = Image.new("RGBA", (img_w, img_h), color=tuple(bg_color))
    draw = ImageDraw.Draw(img)

    # ── Draw a subtle line-number gutter tint for readability ──
    gutter_w = max(4, int(padding * 0.35))
    try:
        draw.rectangle([0, 0, gutter_w, img_h], fill=(40, 40, 60, 180))
    except Exception:
        pass

    y = padding
    for idx, runs in enumerate(chosen_lines):
        line_h = line_heights[idx] if idx < len(line_heights) else chosen_size + 6

        # Draw all runs left-to-right starting at the left margin.
        # Leading-indent spaces are now explicit runs emitted by the tokenizer,
        # so we simply paint every run in sequence — no skipping needed.
        x = padding
        for piece, color in runs:
            if not piece:
                continue
            # Subtle drop-shadow for legibility on busy backgrounds
            try:
                draw.text((x + 1, y + 1), piece, font=chosen_font, fill=(0, 0, 0, 110))
            except Exception:
                pass
            draw.text((x, y), piece, font=chosen_font,
                      fill=tuple(color) if color else tuple(default_fg))
            w_piece, _ = safe_text_size(draw, piece, chosen_font)
            x += w_piece

        y += int(line_h + CODE_LINE_SPACING)

    try:
        img.save(out_path)
    except Exception:
        img.convert("RGB").save(out_path, format="PNG")
    return out_path


def cleanup_attached_audio_from_clip(clip):
    """
    Recursively close audio readers attached to a clip.
    """
    try:
        if hasattr(clip, "audio") and clip.audio is not None:
            a = clip.audio
            try:
                if hasattr(a, "close"):
                    a.close()
            except Exception:
                pass
            try:
                if hasattr(a, "reader") and a.reader is not None and hasattr(a.reader, "close_proc"):
                    a.reader.close_proc()
            except Exception:
                pass
            try:
                clip.audio = None
            except Exception:
                pass

        if hasattr(clip, "clips") and clip.clips:
            for sub in getattr(clip, "clips"):
                try:
                    cleanup_attached_audio_from_clip(sub)
                except Exception:
                    pass
    except Exception:
        pass


def scleanup_attached_audio_from_clip(clip):
    """
    Backward-compatible alias for older typo-based call sites.
    """
    return cleanup_attached_audio_from_clip(clip)

def extract_and_render_visual(code: str, out_path: str):
    """
    REWRITTEN: Runs practical-example code in an isolated subprocess and
    captures every matplotlib figure it produces.

    Key improvements
    ────────────────
    • Code is written to a temp FILE (no f-string / repr embedding) so
      curly braces, triple-quotes and backslashes in AI code never corrupt
      the runner script.
    • Resumability cache removed – every call starts fresh with a UUID
      run-dir so stale blank/debug images never bleed across topics.
    • Seaborn FacetGrid figures captured via plt.get_fignums() AND by
      scanning _exec_ns for objects with a .fig attribute.
    • DataFrame / Series auto-table if no figure produced.
    • Clean stdout terminal image as final fallback.

    Returns a list of absolute PNG paths (always at least one item).
    """
    import os, sys, time, uuid, subprocess, shutil
    import re as _re2
    from PIL import Image

    out_dir   = os.path.dirname(os.path.abspath(out_path))
    base_name = os.path.splitext(os.path.basename(out_path))[0]
    os.makedirs(out_dir, exist_ok=True)

    # Per-call UUID temp dir – no stale-file pollution between topics
    run_dir = os.path.join(out_dir, f"_visrun_{uuid.uuid4().hex[:8]}")
    os.makedirs(run_dir, exist_ok=True)

    # Strip markdown fences
    clean = _re2.sub(r"^```[a-zA-Z]*\n?", "", code, flags=_re2.MULTILINE)
    clean = clean.replace("```", "").strip()

    # Write user code to file (zero risk of f-string / repr corruption)
    code_file   = os.path.join(run_dir, "user_code.py")
    runner_file = os.path.join(run_dir, "runner.py")
    with open(code_file, "w", encoding="utf-8") as fh:
        fh.write(clean)

    # Safe path strings for the runner f-string (only paths, not user code)
    s_run  = run_dir.replace("\\", "\\\\")
    s_code = code_file.replace("\\", "\\\\")

    runner_src = f"""
import os, sys, io, subprocess as _sub, re as _re
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import warnings
warnings.filterwarnings('ignore')

RUN_DIR   = r'{s_run}'
CODE_FILE = r'{s_code}'

# ── auto-install missing packages ───────────────────────────────────
_pip_map = {{'sklearn':'scikit-learn','cv2':'opencv-python-headless',
    'PIL':'Pillow','bs4':'beautifulsoup4','yaml':'pyyaml',
    'dotenv':'python-dotenv','skimage':'scikit-image'}}
_stdlib = {{'os','sys','re','math','random','time','datetime','pathlib','io',
    'json','csv','itertools','functools','collections','typing','abc','copy',
    'string','struct','operator','heapq','bisect','array','queue','enum',
    'dataclasses','contextlib','gc','weakref','threading','multiprocessing',
    'socket','email','http','urllib','xml','html','base64','hashlib','hmac',
    'secrets','uuid','decimal','fractions','statistics','cmath','numbers',
    'textwrap','pprint','reprlib','traceback','linecache','inspect','keyword',
    'tokenize','ast','dis','code','warnings','logging','unittest','doctest',
    'argparse','subprocess','shutil','tempfile','glob','fnmatch','stat',
    'platform','sysconfig','builtins'}}
with open(CODE_FILE,'r',encoding='utf-8') as _fh:
    _src = _fh.read()
_imports = _re.findall(r'^(?:import|from)[ \\t]+([a-zA-Z0-9_]+)', _src, _re.MULTILINE)
for _pkg in set(_imports) - _stdlib:
    try:
        __import__(_pkg)
    except ImportError:
        _pn = _pip_map.get(_pkg, _pkg)
        try:
            _sub.check_call([sys.executable,'-m','pip','install',_pn,'-q',
                '--timeout','30','--retries','1'],
                stdout=_sub.DEVNULL, stderr=_sub.DEVNULL, timeout=90)
        except Exception:
            pass

# ── suppress plt so figures stay alive ──────────────────────────────
_plt_close_orig = plt.close
_plt_show_orig  = plt.show
plt.close = lambda *a, **kw: None
plt.show  = lambda *a, **kw: None

# ── capture stdout ───────────────────────────────────────────────────
_buf  = io.StringIO()
_orig = sys.stdout
sys.stdout = _buf

# ── pre-process + run user code ─────────────────────────────────────
_exec_ns = {{}}
try:
    with open(CODE_FILE,'r',encoding='utf-8') as _fh2:
        _src2 = _fh2.read()

    # PRE-PROCESS A: detect top-level function defs that are never called
    # (Gemini sometimes wraps all code in def main(): ... without calling it)
    try:
        import ast as _ast2
        _tree2 = _ast2.parse(_src2)
        # collect names of top-level (col_offset==0) function defs
        _toplevel_fns = [n.name for n in _tree2.body
                         if isinstance(n, _ast2.FunctionDef)]
        # collect names that appear as plain calls anywhere in the tree
        _called_names = set()
        for _nd in _ast2.walk(_tree2):
            if isinstance(_nd, _ast2.Call):
                if isinstance(getattr(_nd, 'func', None), _ast2.Name):
                    _called_names.add(_nd.func.id)
        _uncalled = [fn for fn in _toplevel_fns
                     if fn not in _called_names and not fn.startswith('_')]
        if _uncalled:
            _call_block = '\n\n# Auto-call uncalled top-level functions\n'
            _call_block += '\n'.join(f'{{fn}}()' for fn in _uncalled) + '\n'
            _src2 = _src2.rstrip() + _call_block
    except Exception:
        pass

    # PRE-PROCESS B: append plt.show() if code uses matplotlib/seaborn but omits it
    _uses_plot = ('plt.' in _src2 or 'sns.' in _src2)
    _has_show  = ('plt.show()' in _src2 or 'plt.show ()' in _src2)
    if _uses_plot and not _has_show:
        _src2 = _src2.rstrip() + '\nplt.tight_layout()\nplt.show()\n'

    # Write pre-processed code back so CODE_FILE reflects what actually runs
    with open(CODE_FILE,'w',encoding='utf-8') as _fh3:
        _fh3.write(_src2)

    exec(compile(_src2, CODE_FILE, 'exec'), _exec_ns)
except Exception as _e:
    print(f'[CODE ERROR] {{_e}}')

sys.stdout = _orig
_captured  = _buf.getvalue()
plt.close  = _plt_close_orig
plt.show   = _plt_show_orig

# ── collect figures: pyplot registry + FacetGrid .fig attrs ─────────
_figs = []
try:
    for _num in plt.get_fignums():
        _figs.append(plt.figure(_num))
except Exception:
    pass
for _v in list(_exec_ns.values()):
    try:
        if hasattr(_v,'fig') and hasattr(_v.fig,'savefig') and _v.fig not in _figs:
            _figs.append(_v.fig)
    except Exception:
        pass

# ── save figures ─────────────────────────────────────────────────────
_saved = []
for _i, _fig in enumerate(_figs, start=1):
    _fp = os.path.join(RUN_DIR, f'fig{{_i}}.png')
    try:
        _fig.savefig(_fp, bbox_inches='tight', dpi=150)
        _saved.append(_fp)
    except Exception:
        pass
try:
    plt.close('all')
except Exception:
    pass

# ── fallback A: auto-render DataFrame / Series as table ─────────────
if not _saved:
    try:
        import pandas as _pd
        _dfs = [(k,v) for k,v in _exec_ns.items()
                if not k.startswith('_')
                and isinstance(v,(_pd.DataFrame,_pd.Series))]
        if _dfs:
            _nm,_obj = _dfs[0]
            _is_df = isinstance(_obj,_pd.DataFrame)
            _rows = ([list(r) for r in _obj.head(12).itertuples(index=False)]
                     if _is_df else [[x] for x in list(_obj.head(12))])
            _cols = (list(_obj.columns) if _is_df else [_nm])
            _f2,_ax = plt.subplots(figsize=(10, max(2.5,len(_rows)*0.5+1.5)))
            _ax.axis('tight'); _ax.axis('off')
            _tbl = _ax.table(
                cellText=[[str(round(c,4) if isinstance(c,float) else c) for c in r]
                          for r in _rows],
                colLabels=[str(c) for c in _cols],
                loc='center', cellLoc='center')
            _tbl.auto_set_font_size(True); _tbl.set_fontsize(10); _tbl.scale(1.1,1.4)
            _lbl = 'DataFrame' if _is_df else 'Series'
            _f2.suptitle(f'{{_lbl}}: {{_nm}}', fontsize=12, fontweight='bold', y=0.98)
            plt.tight_layout()
            _fp2 = os.path.join(RUN_DIR,'fig1.png')
            _f2.savefig(_fp2,bbox_inches='tight',dpi=150)
            plt.close('all')
            _saved.append(_fp2)
    except Exception:
        pass

# ── fallback B: stdout terminal image ────────────────────────────────
if not _saved:
    from PIL import Image, ImageDraw, ImageFont
    _lines = [l for l in _captured.strip().split('\n') if l.strip()][:28]
    if not _lines:
        _lines = ['[No visible output — code may have produced no output.]',
                  'Tip: ensure plt.show() and print() are at module level.']
    _fs,_pad,_lh = 19,24,27
    try:    _font = ImageFont.truetype('DejaVuSansMono.ttf',_fs)
    except Exception:
        try: _font = ImageFont.truetype('Consolas.ttf',_fs)
        except Exception: _font = ImageFont.load_default()
    _mc = max(len(l) for l in _lines)
    _iw = min(1060,max(480,_pad*2+_mc*(_fs//2+2)))
    _ih = _pad*2+len(_lines)*_lh+_lh+4
    _img = Image.new('RGB',(_iw,_ih),(22,22,30))
    _drw = ImageDraw.Draw(_img)
    _drw.rectangle([0,0,_iw,_lh+4],fill=(40,40,55))
    _drw.text((_pad,4),'Output',fill=(140,180,255),font=_font)
    _y = _pad+_lh
    for _l in _lines:
        _drw.text((_pad,_y),_l,fill=(180,255,200),font=_font)
        _y += _lh
    _fp3 = os.path.join(RUN_DIR,'fig1.png')
    _img.save(_fp3)
    _saved.append(_fp3)

with open(os.path.join(RUN_DIR,'outputs.txt'),'w') as _fh3:
    _fh3.write('\\n'.join(_saved))
"""

    with open(runner_file, "w", encoding="utf-8") as fh:
        fh.write(runner_src)

    # ── execute runner ────────────────────────────────────────────────────
    result_paths = []
    try:
        proc = subprocess.run(
            [sys.executable, runner_file],
            env={k: v for k, v in os.environ.items() if not any(w in k.upper() for w in ("KEY", "SECRET", "TOKEN"))},
            timeout=150,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            try:
                log.warning("[VISUAL] Runner stderr: %s", proc.stderr[-600:])
            except Exception:
                pass
        outputs_txt = os.path.join(run_dir, "outputs.txt")
        if os.path.exists(outputs_txt):
            with open(outputs_txt) as fh:
                result_paths = [p.strip() for p in fh.read().splitlines() if p.strip()]
    except subprocess.TimeoutExpired:
        try:
            log.warning("[VISUAL] Runner timed out")
        except Exception:
            pass
    except Exception as exc:
        try:
            log.warning("[VISUAL] Runner error: %s", exc)
        except Exception:
            pass

    # ── copy results to canonical output location ─────────────────────────
    final_paths = []
    for i, src_p in enumerate(result_paths, start=1):
        if os.path.exists(src_p):
            dst_p = os.path.join(out_dir, f"{base_name}_fig{i}.png")
            try:
                shutil.copy2(src_p, dst_p)
                final_paths.append(dst_p)
            except Exception:
                final_paths.append(src_p)

    # ── in-process fallback: run code directly when subprocess fails ────────
    # This fires when the subprocess timed-out, crashed, or produced no files.
    # Running in-process is riskier (import side-effects) but guarantees that
    # a clean matplotlib environment will capture figures the subprocess missed.
    if not final_paths:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as _plt_ip
            import io as _io_ip, sys as _sys_ip

            with open(code_file, "r", encoding="utf-8") as _fh_ip:
                _src_ip = _fh_ip.read()

            # intercept show/close so figures stay alive
            _close_orig_ip = _plt_ip.close
            _show_orig_ip  = _plt_ip.show
            _plt_ip.close = lambda *a, **kw: None
            _plt_ip.show  = lambda *a, **kw: None

            _buf_ip = _io_ip.StringIO()
            _orig_ip = _sys_ip.stdout
            _sys_ip.stdout = _buf_ip

            _ns_ip = {}
            try:
                exec(compile(_src_ip, code_file, "exec"), _ns_ip)
            except Exception:
                pass

            _sys_ip.stdout = _orig_ip
            _plt_ip.close = _close_orig_ip
            _plt_ip.show  = _show_orig_ip

            # collect from pyplot registry
            _figs_ip = []
            try:
                for _n in _plt_ip.get_fignums():
                    _figs_ip.append(_plt_ip.figure(_n))
            except Exception:
                pass
            # collect FacetGrid / PairGrid .fig attrs
            for _v in list(_ns_ip.values()):
                try:
                    if hasattr(_v, "fig") and hasattr(_v.fig, "savefig") and _v.fig not in _figs_ip:
                        _figs_ip.append(_v.fig)
                except Exception:
                    pass

            for _i_ip, _fig_ip in enumerate(_figs_ip, start=1):
                try:
                    _fp_ip = os.path.join(out_dir, f"{base_name}_fig{_i_ip}.png")
                    _fig_ip.savefig(_fp_ip, bbox_inches="tight", dpi=150)
                    final_paths.append(_fp_ip)
                except Exception:
                    pass
            try:
                _plt_ip.close("all")
            except Exception:
                pass

            # DataFrame table if still nothing
            if not final_paths:
                try:
                    import pandas as _pd_ip
                    _dfs_ip = [(k, v) for k, v in _ns_ip.items()
                               if not k.startswith("_")
                               and isinstance(v, (_pd_ip.DataFrame, _pd_ip.Series))]
                    if _dfs_ip:
                        _nm_ip, _obj_ip = _dfs_ip[0]
                        _is_df_ip = isinstance(_obj_ip, _pd_ip.DataFrame)
                        _rows_ip = ([list(r) for r in _obj_ip.head(10).itertuples(index=False)]
                                    if _is_df_ip else [[x] for x in list(_obj_ip.head(10))])
                        _cols_ip = (list(_obj_ip.columns) if _is_df_ip else [_nm_ip])
                        _f2_ip, _ax_ip = _plt_ip.subplots(
                            figsize=(10, max(2.5, len(_rows_ip) * 0.5 + 1.5)))
                        _ax_ip.axis("tight"); _ax_ip.axis("off")
                        _tbl_ip = _ax_ip.table(
                            cellText=[[str(round(c, 4) if isinstance(c, float) else c)
                                       for c in r] for r in _rows_ip],
                            colLabels=[str(c) for c in _cols_ip],
                            loc="center", cellLoc="center")
                        _tbl_ip.auto_set_font_size(True)
                        _tbl_ip.set_fontsize(10)
                        _tbl_ip.scale(1.1, 1.4)
                        _lbl_ip = "DataFrame" if _is_df_ip else "Series"
                        _f2_ip.suptitle(f"{_lbl_ip}: {_nm_ip}",
                                        fontsize=12, fontweight="bold", y=0.98)
                        _plt_ip.tight_layout()
                        _fp2_ip = os.path.join(out_dir, f"{base_name}_fig1.png")
                        _f2_ip.savefig(_fp2_ip, bbox_inches="tight", dpi=150)
                        _plt_ip.close("all")
                        final_paths.append(_fp2_ip)
                except Exception:
                    pass

        except Exception as _ip_err:
            try:
                log.warning("[VISUAL] In-process fallback failed: %s", _ip_err)
            except Exception:
                pass

    # ── absolute last resort: error placeholder (subprocess + in-process both failed) ──
    if not final_paths:
        try:
            from PIL import Image as _PI, ImageDraw as _PID, ImageFont as _PIF
            _err = _PI.new("RGB", (900, 200), (25, 25, 35))
            _drw = _PID.Draw(_err)
            _drw.rectangle([0, 0, 900, 38], fill=(50, 20, 20))
            _drw.text((16, 8), "Visual output", fill=(220, 100, 100))
            _drw.text((16, 60),
                      "The code ran but produced no figure or print() output.",
                      fill=(200, 200, 200))
            _drw.text((16, 100),
                      "Ensure plt.show() is at module level and code has no errors.",
                      fill=(180, 180, 180))
            fb = os.path.join(out_dir, f"{base_name}_fig1.png")
            _err.save(fb)
            final_paths.append(fb)
        except Exception:
            pass

    return final_paths


def _build_practical_sections(
    code_text: str,
    explanations: list,
    language: str = "python",
    min_lines_per_section: int = 2,
    min_chars_per_section: int = 120,
):
    """
    Split *code_text* into exactly ``len(explanations)`` sections, pairing each
    section with its corresponding explanation.

    Strategy (in priority order):
      1. AST-level split for Python (keeps logical top-level nodes together).
      2. Blank-line split into paragraph-like blocks, then merge/expand to n.
      3. Line-count split as last resort.

    Returns
    -------
    (sections, repeat_full_code, full_code)
        sections         – list of dicts with keys "code" and "explanation"
        repeat_full_code – True when every section shows the full code (no
                           meaningful split was possible)
        full_code        – the normalised full source string
    """
    import ast as _ast

    full_code = (code_text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    n = max(1, len(explanations) if explanations else 1)

    def _pair(blocks):
        """Merge/expand *blocks* to exactly n items and zip with explanations."""
        # Use the existing _fit_blocks_to_target helper that is defined earlier
        # in the same module; fall back to a simple equal-chunk split if it is
        # somehow not reachable.
        try:
            fitted = _fit_blocks_to_target(blocks, n)
        except Exception:
            lines = full_code.splitlines()
            per = max(1, len(lines) // n)
            fitted = []
            for i in range(n):
                chunk = lines[i * per: (i + 1) * per] if i < n - 1 else lines[i * per:]
                fitted.append("\n".join(chunk).strip() or full_code)
            while len(fitted) < n:
                fitted.append(full_code)
            fitted = fitted[:n]

        secs = []
        repeat = False
        for i, blk in enumerate(fitted):
            code_chunk = blk.strip() if blk.strip() else full_code
            if len(code_chunk) < min_chars_per_section or len(code_chunk.splitlines()) < min_lines_per_section:
                code_chunk = full_code
                repeat = True
            secs.append({
                "code": code_chunk,
                "explanation": explanations[i] if i < len(explanations) else "",
            })
        return secs, repeat

    # 1. AST split (Python only)
    if (language or "").lower() == "python":
        try:
            tree = _ast.parse(full_code)
            src_lines = full_code.splitlines()
            blocks, used = [], set()
            for node in tree.body:
                s = getattr(node, "lineno", None)
                e = getattr(node, "end_lineno", None)
                if s is not None and e is not None and 0 <= s - 1 < e <= len(src_lines):
                    blocks.append("\n".join(src_lines[s - 1: e]).rstrip())
                    used.update(range(s - 1, e))
            leftover = [ln for i, ln in enumerate(src_lines) if i not in used and ln.strip()]
            if leftover:
                blocks.append("\n".join(leftover).rstrip())
            blocks = [b for b in blocks if b.strip()]
            if blocks:
                secs, repeat = _pair(blocks)
                return secs, repeat, full_code
        except Exception:
            pass

    # 2. Blank-line block split
    raw_blocks = re.split(r"\n\s*\n+", full_code)
    blocks = [b.strip("\n") for b in raw_blocks if b.strip()]
    if len(blocks) >= 2:
        secs, repeat = _pair(blocks)
        return secs, repeat, full_code

    # 3. Line-count split (last resort)
    src_lines = full_code.splitlines()
    per = max(min_lines_per_section, len(src_lines) // n)
    blocks = []
    for i in range(n):
        chunk = src_lines[i * per: (i + 1) * per] if i < n - 1 else src_lines[i * per:]
        blocks.append("\n".join(chunk).strip())
    blocks = [b for b in blocks if b.strip()] or [full_code]
    secs, repeat = _pair(blocks)
    return secs, repeat, full_code


# ---- Plotting-detection helper ----
def _code_has_plotting_statements(code: str) -> bool:
    """
    Return True when the code is likely to produce a matplotlib / seaborn /
    plotly / bokeh / altair visual output.

    Only inspects the source text — no execution required.
    """
    import re as _re_plot
    code = (code or "")
    _plotting_patterns = [
        r'\bplt\s*\.',          # matplotlib.pyplot
        r'\bsns\s*\.',          # seaborn
        r'\bgo\s*\.',           # plotly.graph_objects
        r'\bpx\s*\.',           # plotly.express
        r'\bfig\s*\.',          # generic figure object
        r'\.plot\s*\(',         # DataFrame.plot(), ax.plot()
        r'\.bar(?:h)?\s*\(',    # .bar() / .barh()
        r'\.scatter\s*\(',
        r'\.hist\s*\(',
        r'\.pie\s*\(',
        r'\.boxplot\s*\(',
        r'\.heatmap\s*\(',
        r'\.contour(?:f)?\s*\(',
        r'imshow\s*\(',
        r'\bmatplotlib\b',
        r'\bseaborn\b',
        r'\bplotly\b',
        r'\bbokeh\b',
        r'\baltair\b',
    ]
    for pat in _plotting_patterns:
        if _re_plot.search(pat, code):
            return True
    return False


# ---- create_practical_section_clips (updated to use chunking + sync + enhanced code rendering) ----
def create_practical_section_clips(code_text: str, explanations: list[str],
                                   bg_master, out_dir: str, base_sample_t: float = 0.0,
                                   width: int = 1080, height: int = 1920,
                   
                                   language: str = "python",
                                   voice_volume: float = 1.0,
                                   music_volume: float = 0.0,
                                   visual_narration: str = None,
                                   prebuilt_sections: Optional[list[dict]] = None) -> list:
    """
    Create a small sequence of clips that together form a practical/example section.
    - code_text: the code to show (string)
    - explanations: list of explanation paragraphs (strings) that correspond to short audio clips
    - bg_master: a background master clip (VideoFileClip or concatenation) used as moving backdrop
    - out_dir: directory to write temporary assets (audio, images)
    - base_sample_t: start time on bg_master to sample frames from (clamped)
    Returns: list of video clips (with audio) ready to append to main timeline.
    """
    import os
    import re
    import math
    import shutil
    import time
    import traceback
    import logging
    import numpy as np
    from functools import lru_cache
    from PIL import Image, ImageDraw, ImageFont

    # MoviePy imports (version-tolerant)
    try:
        from moviepy import ImageClip, AudioFileClip, concatenate_videoclips, CompositeVideoClip
    except Exception:
        try:
            from moviepy.video.VideoClip import ImageClip
            from moviepy.audio.io.AudioFileClip import AudioFileClip
            from moviepy.video.compositing.concatenate import concatenate_videoclips
            from moviepy.video.compositing.CompositeVideoClip import CompositeVideoClip
        except Exception as e:
            raise ImportError("MoviePy imports failed. Install moviepy and ensure ffmpeg is available. Error: " + str(e))

    try:
        log = logging.getLogger("create_video")
    except Exception:
        import logging as _logging
        log = _logging.getLogger("create_video")

    os.makedirs(out_dir, exist_ok=True)
    practical_clips = []

    # ── Wipe ALL practical assets from any previous run ───────────────────────
    # A stale asset (audio, code image, explanation frame, figure) from a prior
    # topic causes narrator/code mismatches because the old content is loaded
    # instead of what the current run just generated.  We delete everything
    # whose name starts with any known practical prefix, plus the shared code
    # panel, figure images, and intro overview, before writing anything new.
    _PRACTICAL_PREFIXES = (
        "practical_code",       # per-section code images + shared panel
        "practical_aud",        # per-section TTS audio
        "practical_expl",       # per-section explanation frames (all word variants)
        "practical_page",       # PDF-page images
        "practical_inline_fig", # matplotlib / output figures
        "practical_intro",      # intro overview slide
        "practical_visual",     # visual-slide audio / captions / indicators
        "extracted_visual",     # figures extracted from the code
        "_visrun_",             # isolated code-runner temp dirs
    )
    _PRACTICAL_EXACT = {
        "practical_code_shared.png",   # shared full-code panel (repeat mode)
    }
    try:
        for fn in os.listdir(out_dir):
            low = fn.lower()
            if any(low.startswith(p) for p in _PRACTICAL_PREFIXES) or fn in _PRACTICAL_EXACT:
                fp = os.path.join(out_dir, fn)
                try:
                    if os.path.isfile(fp) or os.path.islink(fp):
                        os.unlink(fp)
                    elif os.path.isdir(fp):
                        shutil.rmtree(fp, ignore_errors=True)
                    log.debug("[CLEANUP] Removed stale asset: %s", fn)
                except Exception:
                    log.debug("[CLEANUP] Could not remove stale asset %s", fp)
    except Exception:
        pass

    # --- compatibility helpers ---
    def _call_set_duration(clip, duration):
        try:
            sd = globals().get("set_duration_compat")
            if callable(sd):
                return sd(clip, float(duration))
        except Exception:
            pass
        try:
            if hasattr(clip, "set_duration"):
                return clip.set_duration(float(duration))
        except Exception:
            pass
        try:
            clip.duration = float(duration)
            return clip
        except Exception:
            return clip

    def _call_set_position(clip, pos):
        # FIX 5: MoviePy v2 uses with_position; v1 uses set_position / set_pos.
        # Try v2 first so TikTok panels are centred correctly in both versions.
        try:
            if hasattr(clip, "with_position"):
                return clip.with_position(pos)
        except Exception:
            pass
        try:
            sp = globals().get("ensure_clip_position")
            if callable(sp):
                return sp(clip, pos)
        except Exception:
            pass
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
            if isinstance(pos, tuple):
                callable_pos = (lambda t, _p=pos: _p)
                try:
                    setattr(clip, "pos", callable_pos)
                except Exception:
                    try:
                        clip.pos = callable_pos
                    except Exception:
                        pass
            else:
                try:
                    setattr(clip, "pos", pos)
                except Exception:
                    try:
                        clip.pos = pos
                    except Exception:
                        pass
        except Exception:
            pass
        return clip

    def _call_resize(clip, **kwargs):
        try:
            rc = globals().get("resize_compat")
            if callable(rc):
                return rc(clip, **kwargs)
        except Exception:
            pass
        try:
            return clip.resize(**kwargs)
        except Exception:
            try:
                return clip.resize(kwargs.get("width"), kwargs.get("height"))
            except Exception:
                return clip

    def _remove_mask(clip):
        try:
            if hasattr(clip, "without_mask"):
                return clip.without_mask()
        except Exception:
            pass
        try:
            clip.mask = None
        except Exception:
            pass
        return clip

    def _imageclip_from_array(arr, duration):
        try:
            ic = ImageClip(arr)
            ic = _call_set_duration(ic, duration)
            try:
                if isinstance(arr, np.ndarray) and arr.ndim == 3 and arr.shape[2] == 4:
                    return ic
            except Exception:
                pass
            return _remove_mask(ic)
        except Exception:
            try:
                pil = Image.fromarray(arr.astype(np.uint8))
                rgba = np.asarray(pil.convert("RGBA"))
                ic = ImageClip(rgba)
                ic = _call_set_duration(ic, duration)
                return _remove_mask(ic)
            except Exception:
                return None

    def _solid_imageclip(w, h, color=(12, 12, 12), duration=1.0):
        try:
            arr = np.full((max(1, int(h)), max(1, int(w)), 3), tuple(color), dtype=np.uint8)
            return _imageclip_from_array(arr, duration)
        except Exception:
            arr = np.full((8, 8, 3), tuple(color), dtype=np.uint8)
            ic = _imageclip_from_array(arr, duration)
            try:
                if ic is not None:
                    ic = _call_resize(ic, width=int(w), height=int(h))
                    ic = _call_set_duration(ic, duration)
                    return ic
            except Exception:
                pass
            return ic

    def _safe_get_frame(clip):
        try:
            if clip is None:
                return None
            if hasattr(clip, "get_frame"):
                try:
                    return clip.get_frame(0)
                except Exception:
                    try:
                        dur = float(getattr(clip, "duration", 0.0) or 0.0)
                        t = dur / 2.0 if dur > 0 else 0.0
                        return clip.get_frame(t)
                    except Exception:
                        return None
            if isinstance(clip, Image.Image):
                return np.asarray(clip.convert("RGB"))
            return None
        except Exception:
            return None

    def _ensure_playable_clip(clip, duration):
        try:
            clip = _call_set_duration(clip, duration)
            return clip
        except Exception:
            pass
        try:
            frame = _safe_get_frame(clip)
            if frame is not None:
                ic = _imageclip_from_array(np.asarray(frame).astype(np.uint8), duration)
                if ic is not None:
                    return ic
        except Exception:
            pass
        try:
            wrapped = CompositeVideoClip([clip], size=(width, height))
            wrapped = _call_set_duration(wrapped, duration)
            return wrapped
        except Exception:
            pass
        try:
            return _solid_imageclip(width, height, duration=duration)
        except Exception:
            arr = np.full((max(1, height), max(1, width), 3), (12, 12, 12), dtype=np.uint8)
            return _imageclip_from_array(arr, duration)

    # --- layout preferences (3-panel: code / figure / explanation) ---
    # Code panel is intentionally large so ALL code is visible without cutoff.
    # Figure sits in the middle; explanation is pinned compact at the bottom.
    top_space_pct  = 0.03    # clear of the phone status bar / notch
    code_area_pct  = 0.50    # (the code panel now takes whatever the explanation leaves free)
    figure_area_pct= 0.22    # figure band (suppressed when no visual exists)
    expl_area_pct  = 0.45    # max height of the explanation panel (incl. its border)

    # Visuals are shown on dedicated slides AFTER the last code section (with their own narration).
    # Drawing the chart inline on the last code slide too duplicated it and stole space from the code.
    _INLINE_FIGURE_ON_LAST_SECTION = False

    _EXPL_FONT_PX    = int(width * 0.047)   # ~50 px on a 1080-wide frame: big and phone-readable
    _EXPL_PANEL_RGBA = (24, 104, 222, 255)  # deeper blue -> white text has >5:1 contrast

    def _resize_exact(clip, w, h):
        """Resize to exactly (w, h) - resized(width=, height=) can be 1px off on MoviePy v2."""
        try:
            # Already the right size (the normal case now that the background is
            # pre-fitted to 1080x1920)?  Skip: a resize filter runs on EVERY frame.
            if (int(getattr(clip, "w", 0) or 0), int(getattr(clip, "h", 0) or 0)) == (int(w), int(h)):
                return clip
            if hasattr(clip, "resized"):
                return clip.resized(new_size=(int(w), int(h)))
            return clip.resize((int(w), int(h)))
        except Exception:
            return _call_resize(clip, width=w, height=h)

    def _ui_font(size):
        for face in ("arialbd.ttf", "Arial Bold.ttf", "DejaVuSans-Bold.ttf", "arial.ttf", "DejaVuSans.ttf"):
            try:
                return ImageFont.truetype(face, size=size)
            except Exception:
                pass
        return ImageFont.load_default()

    def _add_part_header(image_path, label, accent, font_px, header_h, bg_rgba,
                         progress=None, text_fill=(255, 255, 255, 255)):
        """
        Put a header band (pill label such as 'Part 2 of 10') ABOVE the code so the label can
        never cover a line of code, and draw an optional progress bar along the bottom edge.
        """
        try:
            body = Image.open(image_path).convert("RGBA")
            bw, bh = body.size
            canvas = Image.new("RGBA", (bw, bh + header_h), tuple(bg_rgba))
            canvas.paste(body, (0, header_h))
            d = ImageDraw.Draw(canvas)
            f = _ui_font(font_px)
            tw, th = safe_text_size(d, label, f)
            pad_x, pad_y = 24, 9
            px1 = bw - 24
            px0 = px1 - tw - 2 * pad_x
            py0 = max(4, (header_h - (th + 2 * pad_y)) // 2)
            py1 = py0 + th + 2 * pad_y
            d.rounded_rectangle([px0, py0, px1, py1], radius=(py1 - py0) // 2, fill=(*tuple(accent[:3]), 255))
            try:
                d.text(((px0 + px1) / 2, (py0 + py1) / 2), label, font=f, fill=text_fill, anchor="mm")
            except Exception:
                d.text((px0 + pad_x, py0 + pad_y - 2), label, font=f, fill=text_fill)
            if progress is not None:
                bar_h = 9
                y1 = bh + header_h - 6
                y0 = y1 - bar_h
                d.rectangle([0, y0, bw, y1], fill=(60, 60, 60, 210))
                d.rectangle([0, y0, int(bw * max(0.0, min(1.0, progress))), y1], fill=(*tuple(accent[:3]), 255))
            canvas.save(image_path)
        except Exception:
            pass
        return image_path

    explanations = list(explanations or [])
    target_sections = max(1, len(explanations) or 1)

    # Each explanation maps 1-to-1 with a code section — used as-is.
    # (FIX B that dropped explanations[0] is removed: it caused a 1-position
    #  sync shift where narration for section N played while section N-1's
    #  code was on screen, or vice versa.)

    # Preserve the exact section/code/narration pairs created together.
    # Re-splitting flattened code here can move a narration onto different code.
    if prebuilt_sections:
        sections = [
            {
                "code": (section.get("code") or "").strip(),
                "explanation": (section.get("explanation") or "").strip(),
            }
            for section in prebuilt_sections
            if isinstance(section, dict)
        ]
        if len(sections) != len(prebuilt_sections) or not sections:
            raise ValueError("Practical sections must be dictionaries with code and explanation text")
        if any(not section["code"] or not section["explanation"] for section in sections):
            raise ValueError("Every practical section must contain both displayed code and its narration")
        full_code = "\n\n".join(section["code"] for section in sections)
        expected_code = (code_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if full_code != expected_code:
            raise ValueError("Prebuilt practical sections do not match the complete code")
        explanations = [section["explanation"] for section in sections]
        target_sections = len(sections)
        repeat_full_code = False
    else:
        # Build exact code sections first, then pair them one-on-one with explanations.
        try:
            sections, repeat_full_code, full_code = _build_practical_sections(
                code_text or "",
                explanations,
                language=language,
                min_lines_per_section=2,
                min_chars_per_section=120
            )
        except Exception:
            full_code = (code_text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
            repeat_full_code = False  # re-evaluated by threshold below
            sections = [
                {
                    "code": full_code,
                    "explanation": explanations[i] if i < len(explanations) else ""
                }
                for i in range(target_sections)
            ]

    # Pad or normalize section count
    if len(sections) != target_sections:
        if len(sections) > target_sections:
            sections = sections[:target_sections]
        else:
            while len(sections) < target_sections:
                sections.append({
                    "code": full_code if full_code.strip() else "",
                    "explanation": explanations[len(sections)] if len(sections) < len(explanations) else ""
                })

    # Hard guard: never allow missing code if code exists
    if full_code.strip():
        if any(not (sec.get("code", "") or "").strip() for sec in sections):
            repeat_full_code = True
            sections = [
                {
                    "code": full_code,
                    "explanation": explanations[i] if i < len(explanations) else ""
                }
                for i in range(target_sections)
            ]

    # ── Smart split decision ─────────────────────────────────────────────
    # Estimate full-code readability. When prebuilt section/narration pairs
    # are supplied, keep displaying only the matching code section regardless
    # of font size so viewers can follow exactly what the narrator describes.
    _full_line_count_est = max(1, full_code.count('\n') + 1)
    _approx_max_h_est    = int(height * 0.85)
    _est_full_font = min(
        MAX_CODE_FONT_SIZE,
        max(MIN_CODE_FONT_SIZE, int(_approx_max_h_est / (_full_line_count_est * 1.30)))
    )
    _SPLIT_FONT_THRESHOLD = 22  # px — show full code when font ≥ this
    if _est_full_font >= _SPLIT_FONT_THRESHOLD and not prebuilt_sections:
        repeat_full_code = True   # fits with readable font → full code every slide
    # else: keep repeat_full_code=False → each section shows its own chunk

    # ── Code display formatter ───────────────────────────────────────────
    def _format_code_for_display(code: str) -> str:
        """
        Normalise Python code for on-screen display:
          • Tab → 4 spaces, trailing whitespace stripped.
          • Consecutive blank lines collapsed to one.
          • Blank line inserted before every # --- section header.
          • Missing space between keyword and identifier fixed:
              'ifscore>=90:' → 'if score >= 90:'
              'elifscore>=80:' → 'elif score >= 80:'
              'importos' → 'import os'
              'fromos importpath' → 'from os import path'
          • Operator spacing enforced via autopep8 (installed if absent).
        """
        import re

        # ── 1. Basic normalisation ──────────────────────────────────────
        out, prev_blank = [], False
        for ln in (code or "").splitlines():
            ln = ln.expandtabs(4).rstrip()
            blank = not ln.strip()
            if blank and prev_blank:
                continue
            out.append(ln)
            prev_blank = blank
        result = []
        for k, ln in enumerate(out):
            if k > 0 and ln.startswith('# ---') and result and result[-1].strip():
                result.append('')
            result.append(ln)
        code = '\n'.join(result).strip()

        # ── 2. Fix missing keyword-identifier spacing ────────────────────
        # Compound keywords (if/elif/for/while/with/except/finally):
        # ALWAYS precede a condition — safe to space-fix.
        # Guard: skip when the token after the keyword is followed by '='
        # (assignment context, e.g. 'foreach = [...]' must stay as-is).
        fixed_lines = []
        for ln in code.splitlines():
            stripped = ln.lstrip()
            ind = ln[:len(ln) - len(stripped)]

            for kw in sorted(['elif', 'while', 'except', 'finally',
                               'for', 'with', 'if'], key=len, reverse=True):
                kl = len(kw)
                if not (stripped.startswith(kw) and len(stripped) > kl
                        and stripped[kl] not in ' \t:(\n#\r'
                        and (stripped[kl].isalnum() or stripped[kl] in '_"\"')):
                    continue
                m = re.match(r'([A-Za-z_][A-Za-z0-9_]*)', stripped[kl:])
                if m:
                    after = stripped[kl + m.end():]
                    if (after.lstrip().startswith('=')
                            and not after.lstrip().startswith('==')):
                        continue  # assignment — not a keyword usage
                stripped = kw + ' ' + stripped[kl:]
                break

            # 'import MODULE' — only bare dotted module path at end of line
            if (stripped.startswith('import') and len(stripped) > 6
                    and stripped[6] not in ' \t\n#\r'
                    and (stripped[6].isalnum() or stripped[6] == '_')):
                rest = stripped[6:]
                if re.match(r'[A-Za-z_][A-Za-z0-9_.]*\s*(?:#.*)?$', rest):
                    stripped = 'import ' + rest

            # Other statement keywords (return/yield/raise/def/class etc.)
            for kw in sorted(['return', 'yield', 'raise', 'assert', 'del',
                               'global', 'nonlocal', 'lambda',
                               'class', 'def', 'async', 'await'],
                              key=len, reverse=True):
                kl = len(kw)
                if not (stripped.startswith(kw) and len(stripped) > kl
                        and stripped[kl] not in ' \t:(\n#\r'
                        and (stripped[kl].isalnum() or stripped[kl] in '_"\"')):
                    continue
                m = re.match(r'([A-Za-z_][A-Za-z0-9_]*)', stripped[kl:])
                if m:
                    after = stripped[kl + m.end():]
                    if (after.lstrip().startswith('=')
                            and not after.lstrip().startswith('==')):
                        continue  # e.g. 'classname = ...' or 'returncode = 0'
                stripped = kw + ' ' + stripped[kl:]
                break

            fixed_lines.append(ind + stripped)
        code = '\n'.join(fixed_lines)

        # ── 2b. Fix 'from X import Y' with any missing spaces ────────────
        # Handles 'fromos importpath, getcwd' → 'from os import path, getcwd'
        code = re.sub(
            r'^(\s*)from([A-Za-z_][A-Za-z0-9_.]*)(\s+)import([A-Za-z_].*)$',
            r'\1from \2 import \4', code, flags=re.MULTILINE
        )
        # Fix mid-line 'importNAME' after 'from X '
        code = re.sub(
            r'^(\s*from\s+\S+\s+)import([A-Za-z_*])',
            r'\1import \2', code, flags=re.MULTILINE
        )

        # ── 3. autopep8 — operator spacing + full PEP 8 ──────────────────
        _ap8 = None
        try:
            import autopep8 as _ap8
        except ImportError:
            try:
                import subprocess as _sp, sys as _sys
                _sp.run([_sys.executable, '-m', 'pip', 'install', '-q', 'autopep8'],
                        capture_output=True, timeout=60)
                import autopep8 as _ap8
            except Exception:
                pass
        if _ap8 is not None:
            try:
                code = _ap8.fix_code(
                    code,
                    options={'max_line_length': 120, 'aggressive': 2,
                             'indent_size': 4}
                )
            except Exception:
                pass
        else:
            # Minimal regex fallback for operator spacing
            for _op in ['>=', '<=', '==', '!=', '->', '+=', '-=', '*=', '/=', '%=']:
                code = re.sub(
                    r'([A-Za-z0-9_\)\]])(' + re.escape(_op) + r')'
                    r'([A-Za-z0-9_\(\[])',
                    r'\1 \2 \3', code
                )
        return code.strip()

    shared_code_arr = None
    shared_code_path = os.path.join(out_dir, "practical_code_shared.png")

    bg_dur = float(getattr(bg_master, "duration", 0.0) or 0.0)
    if bg_dur <= 0.0:
        base_sample_t = 0.0
    else:
        base_sample_t = max(0.0, min(float(base_sample_t or 0.0), max(0.0, bg_dur - 0.5)))

    def _add_rounded_margin_panel(image_path: str, margin_color, margin: int = 18, radius: int = 34, inner_radius: int = None):
        try:
            img = Image.open(image_path).convert("RGBA")
            w, h = img.size

            if inner_radius is None:
                inner_radius = max(10, radius - max(4, margin // 2))

            out_w = w + (margin * 2)
            out_h = h + (margin * 2)

            panel = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(panel)

            draw.rounded_rectangle([0, 0, out_w - 1, out_h - 1], radius=radius, fill=tuple(margin_color))

            inner_mask = Image.new("L", (w, h), 0)
            mask_draw = ImageDraw.Draw(inner_mask)
            mask_draw.rounded_rectangle([0, 0, w - 1, h - 1], radius=inner_radius, fill=255)

            clipped_img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            clipped_img.paste(img, (0, 0), inner_mask)

            panel.paste(clipped_img, (margin, margin), clipped_img)

            final_mask = Image.new("L", (out_w, out_h), 0)
            final_mask_draw = ImageDraw.Draw(final_mask)
            final_mask_draw.rounded_rectangle([0, 0, out_w - 1, out_h - 1], radius=radius, fill=255)
            panel.putalpha(final_mask)

            panel.save(image_path)
            return image_path
        except Exception:
            return image_path

    def render_expl_image_with_highlight(text: str, out_path: str, width_px: int, font_size: int, highlight_word_index: int,
                                         padding: int = 32, max_h: int = None, highlight_color=(255, 244, 120, 220),
                                         crop_to_content: bool = False, return_bboxes: bool = False):
        """
        Render explanation text as a full-width panel.

        When return_bboxes=True, returns (out_path, word_bboxes) where
        word_bboxes is a list of (rx0, ry0, rx1, ry1) tuples — one per word —
        so the caller can apply highlights in-memory without re-rendering.

        highlight_word_index=-1 draws no highlight (base frame for fast copy).
        """
        try:
            # ── Font selection with fallback chain ──────────────────────────
            def _load_font(size):
                for face in ("arial.ttf", "DejaVuSans.ttf", "FreeSans.ttf", "LiberationSans-Regular.ttf"):
                    try:
                        return ImageFont.truetype(face, size=size)
                    except Exception:
                        pass
                return ImageFont.load_default()

            font = _load_font(font_size)
            draw_tmp = ImageDraw.Draw(Image.new("RGB", (10, 10)))

            inner_w = width_px - 2 * padding

            raw_words = re.findall(r'\S+', text or "")

            def _wrap_words(font_obj):
                wrapped = []
                cur_line = []
                cur_w = 0
                for word in raw_words:
                    w_word, _ = safe_text_size(draw_tmp, word, font_obj)
                    w_space, _ = safe_text_size(draw_tmp, " ", font_obj)
                    gap = w_space if cur_line else 0
                    if cur_w + gap + w_word <= inner_w or not cur_line:
                        cur_line.append(word)
                        cur_w += gap + w_word
                    else:
                        wrapped.append(cur_line)
                        cur_line = [word]
                        cur_w = w_word
                if cur_line:
                    wrapped.append(cur_line)
                return wrapped

            wrapped_lines = _wrap_words(font)
            _, line_h = safe_text_size(draw_tmp, "Ay", font)
            line_spacing = max(8, int(font_size * 0.26))
            line_h += line_spacing
            total_h = line_h * len(wrapped_lines) + 2 * padding

            if max_h and total_h > max_h:
                while font_size > 14 and total_h > max_h:
                    font_size = max(14, font_size - 2)   # fine steps: keep the font as big as the space allows
                    font = _load_font(font_size)
                    wrapped_lines = _wrap_words(font)
                    _, line_h = safe_text_size(draw_tmp, "Ay", font)
                    line_spacing = max(8, int(font_size * 0.26))
                    line_h += line_spacing
                    total_h = line_h * len(wrapped_lines) + 2 * padding

            img_h = max(min(total_h, max_h or total_h), 120)
            img_w = width_px
            img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)

            y = padding
            word_idx = 0
            # Collect bounding boxes for every word so the caller can highlight
            # in-memory without re-rendering (returned when return_bboxes=True).
            collected_bboxes = []
            layout_words = []      # (word, x, y) so the highlight can redraw the word legibly

            for line_words in wrapped_lines:
                if y + line_h > img_h:
                    break

                space_w, _ = safe_text_size(draw, " ", font)
                line_text_w = sum(safe_text_size(draw, w, font)[0] for w in line_words)
                line_text_w += space_w * max(0, len(line_words) - 1)
                x = padding + max(0, (inner_w - line_text_w) // 2)

                for word in line_words:
                    w_word, h_word = safe_text_size(draw, word, font)
                    try:
                        _asc, _desc = font.getmetrics()
                    except Exception:
                        _asc, _desc = h_word, 0
                    rx0 = max(0,     int(x - 6))
                    ry0 = max(0,     int(y - 3))
                    rx1 = min(img_w, int(x + w_word + 6))
                    ry1 = min(img_h, int(y + _asc + _desc + 3))
                    collected_bboxes.append((rx0, ry0, rx1, ry1))
                    layout_words.append((word, x, y))

                    # Draw highlight only for the requested word index
                    # (-1 means no highlight — base frame render)
                    if word_idx == highlight_word_index and highlight_word_index >= 0:
                        if rx1 > rx0 and ry1 > ry0:
                            try:
                                hl = Image.new("RGBA", (rx1 - rx0, ry1 - ry0), tuple(highlight_color))
                                img.paste(hl, (rx0, ry0), hl)
                            except Exception:
                                draw.rectangle([rx0, ry0, rx1, ry1], fill=tuple(highlight_color[:3]))

                    # Drop shadow then white text
                    try:
                        draw.text((x + 1, y + 1), word, font=font, fill=(0, 0, 0, 180))
                    except Exception:
                        pass
                    draw.text((x, y), word, font=font, fill=(255, 255, 255, 255))

                    x += w_word + space_w
                    word_idx += 1

                y += line_h

            img.save(out_path)
            render_expl_image_with_highlight._last = {"words": layout_words, "font": font}
            if return_bboxes:
                return out_path, collected_bboxes
            return out_path

        except Exception as _expl_e:
            try:
                Image.new("RGBA", (width_px, max(160, (max_h or 260))),
                          (0, 0, 0, 0)).save(out_path)
            except Exception:
                pass
            if return_bboxes:
                return out_path, []
            return out_path

    def _build_explanation_word_highlight_clip(expl_text, chunk_dur, section_index, chunk_index, expl_panel_width, expl_area_height):
        """
        Build the per-word karaoke highlight clip for one explanation chunk.

        PERFORMANCE FIX: The old approach wrote one PNG to disk per word
        (up to 80+ files per section × 5 sections = 400+ disk writes), then
        re-opened each file, causing PIL draw_bitmap to be called thousands of
        times — hanging the process for minutes.

        New approach:
          1. Render the base frame ONCE with all text drawn, no highlight.
             Record each word's bounding box (rx0,ry0,rx1,ry1) at render time.
          2. For each word, copy the base numpy array in memory, paint the
             highlight rectangle as an array slice, and build the ImageClip
             directly — zero repeated disk I/O, zero repeated PIL text calls.
        """
        expl_tokens = re.findall(r'\S+', (expl_text or "").strip())
        static_expl_path = os.path.join(out_dir, f"practical_expl_{section_index}_chunk{chunk_index}.png")

        _expl_font_size = _EXPL_FONT_PX
        _hl_color = (255, 213, 0, 255)     # solid amber highlight; the spoken word is redrawn in dark ink on top
        _bm = 18                            # border added by _add_rounded_margin_panel (shifts the text)

        # ── Syllable-proportional timing ─────────────────────────────────
        def _syllable_count(word):
            w = re.sub(r'[^a-zA-Z]', '', word).lower()
            return max(1, len(re.findall(r'[aeiou]+', w)))

        # ── No-words fallback ─────────────────────────────────────────────
        if not expl_tokens:
            try:
                render_expl_image_with_highlight(expl_text, static_expl_path,
                                                 width_px=expl_panel_width - 36,
                                                 font_size=_expl_font_size,
                                                 highlight_word_index=-1,
                                                 padding=32,
                                                 max_h=max(120, int(expl_area_height) - 36),
                                                 highlight_color=_hl_color,
                                                 crop_to_content=False)
                _add_rounded_margin_panel(static_expl_path, margin_color=_EXPL_PANEL_RGBA, margin=18, radius=34)
                img_e = Image.open(static_expl_path).convert("RGBA")
                arr_e = np.asarray(img_e).astype(np.uint8)
                expl_clip = _imageclip_from_array(arr_e, chunk_dur)
                if expl_clip is not None:
                    return _call_set_duration(expl_clip, chunk_dur)
            except Exception:
                pass
            return None

        n_words = len(expl_tokens)

        # ── Compute per-word durations (syllable-proportional) ────────────
        syllables      = [_syllable_count(w) for w in expl_tokens]
        total_syl      = max(1, sum(syllables))
        word_durations = [max(0.08, float(chunk_dur) * (s / total_syl)) for s in syllables]
        word_durations[-1] = max(0.08, float(chunk_dur) - sum(word_durations[:-1]))

        # ── Step 1: render the base image ONCE and collect word bboxes ────
        # We call render_expl_image_with_highlight with a special sentinel
        # index (-1 = no highlight) and capture the word_bboxes it returns.
        base_arr  = None   # numpy RGBA base frame (no highlight)
        _word_layout, _word_font = None, None
        word_bboxes = []   # list of (rx0, ry0, rx1, ry1) per word

        try:
            # render_expl_image_with_highlight now returns (path, bboxes) when
            # called with return_bboxes=True; the old signature still works.
            result = render_expl_image_with_highlight(
                expl_text, static_expl_path,
                width_px=expl_panel_width - 36,
                font_size=_expl_font_size,
                highlight_word_index=-1,   # -1 → no highlight drawn
                padding=32,
                max_h=max(120, int(expl_area_height) - 36),
                highlight_color=_hl_color,
                crop_to_content=False,
                return_bboxes=True,        # NEW: also return word bbox list
            )
            if isinstance(result, tuple):
                _, word_bboxes = result
            _last = getattr(render_expl_image_with_highlight, "_last", None) or {}
            _word_layout, _word_font = _last.get("words"), _last.get("font")
            _add_rounded_margin_panel(static_expl_path, margin_color=_EXPL_PANEL_RGBA, margin=18, radius=34)
            base_img = Image.open(static_expl_path).convert("RGBA")
            base_arr = np.asarray(base_img).astype(np.uint8)
        except Exception as _be:
            log.debug("[EXPL-CLIP] Base render failed: %s", _be)

        if base_arr is None:
            # Base render failed — return a static clip with no highlight
            try:
                img_e = Image.open(static_expl_path).convert("RGBA")
                arr_e = np.asarray(img_e).astype(np.uint8)
                clip  = _imageclip_from_array(arr_e, chunk_dur)
                return _call_set_duration(clip, chunk_dur) if clip else None
            except Exception:
                return None

        # ── Step 2: ONE base panel + one SMALL highlight tile per spoken word ──────────
        # MEMORY FIX: the previous approach kept a full-size RGBA frame for every word
        # (~100 words x 4 MB per section).  Now the panel is stored once and each word only
        # adds a tiny tile (its own box) that is shown while that word is being spoken.
        img_h, img_w = base_arr.shape[:2]

        def _set_start(c, ts):
            fn = getattr(c, "with_start", None) or getattr(c, "set_start")
            return fn(ts)

        base_clip = _imageclip_from_array(base_arr, chunk_dur)
        if base_clip is None:
            return None
        base_clip = _call_set_duration(base_clip, chunk_dur)

        tiles = []
        t_cursor = 0.0
        for wi, this_dur in enumerate(word_durations):
            try:
                if wi < len(word_bboxes):
                    rx0, ry0, rx1, ry1 = word_bboxes[wi]
                    # bboxes are in text-image coordinates; the panel border shifts them by _bm
                    rx0 = max(0, int(rx0) + _bm); ry0 = max(0, int(ry0) + _bm)
                    rx1 = min(img_w, int(rx1) + _bm); ry1 = min(img_h, int(ry1) + _bm)
                    if rx1 > rx0 and ry1 > ry0:
                        tile = base_arr[ry0:ry1, rx0:rx1].copy()
                        tile[...] = (_hl_color[0], _hl_color[1], _hl_color[2], 255)   # solid highlight
                        if _word_layout and _word_font is not None and wi < len(_word_layout):
                            try:
                                _w_txt, _w_x, _w_y = _word_layout[wi]
                                _pil_tile = Image.fromarray(tile, "RGBA")
                                ImageDraw.Draw(_pil_tile).text(
                                    (int(_w_x) + _bm - rx0, int(_w_y) + _bm - ry0),
                                    _w_txt, font=_word_font, fill=(18, 24, 38, 255))   # dark ink
                                tile = np.asarray(_pil_tile).astype(np.uint8)
                            except Exception:
                                pass
                        tclip = _imageclip_from_array(tile, this_dur)
                        if tclip is not None:
                            tclip = _call_set_duration(tclip, this_dur)
                            tclip = _set_start(tclip, t_cursor)
                            tclip = _call_set_position(tclip, (rx0, ry0))
                            tiles.append(tclip)
            except Exception:
                pass   # a failed tile just means no highlight for that one word
            t_cursor += this_dur

        try:
            expl_clip = CompositeVideoClip([base_clip] + tiles, size=(img_w, img_h))
        except Exception:
            expl_clip = base_clip   # no highlight, but the narration text is still shown

        return _call_set_duration(expl_clip, chunk_dur)

    # ── Detect whether the code will produce a visual output ────────────────
    # _code_has_plots == True  → run visual extraction, show figure slides
    # _code_has_plots == False → suppress ALL visual panels; never show
    #                            a fallback stdout image as if it were a chart
    _code_has_plots = _code_has_plotting_statements(full_code)
    log.info("[VISUAL] Code has plotting statements: %s", _code_has_plots)

    # FIX E: Extract the figure/output ONCE before the section loop.
    # Every section slide then shows code + figure + explanation together,
    # so the viewer always sees the output while the narrator explains it.
    # NOTE: extraction is now GATED on _code_has_plots so that non-plotting
    # code never causes a fallback stdout terminal image to appear in the
    # figure panel.
    _vfig_arr = None
    _vfig_border_color = (52, 199, 89, 255)   # green border for figure panel
    _vfig_base = os.path.join(out_dir, "practical_inline_fig.png")
    try:
        if _INLINE_FIGURE_ON_LAST_SECTION and full_code.strip() and _code_has_plots:
            _vfig_paths_raw = extract_and_render_visual(full_code, _vfig_base)
            _vfig_valid = []
            for _vp in _vfig_paths_raw:
                try:
                    from PIL import Image as _PILVF
                    import numpy as _npvf
                    with _PILVF.open(_vp) as _vim:
                        _varr = _npvf.array(_vim.convert("RGB")).astype(float)
                    _rm = float(_npvf.mean(_varr[:, :, 0]))
                    _gm = float(_npvf.mean(_varr[:, :, 1]))
                    _bm = float(_npvf.mean(_varr[:, :, 2]))
                    # Reject only solid dark-red error frames (r>90, g<25, b<25)
                    if _rm > 90 and _gm < 25 and _bm < 25:
                        continue
                    # Accept stdout-output images (dark bg, green text) and real plots
                    _vfig_valid.append(_vp)
                except Exception:
                    _vfig_valid.append(_vp)
            if _vfig_valid:
                _vpimg = Image.open(_vfig_valid[0]).convert("RGBA")
                _vpw, _vph = _vpimg.size
                # Contain-fit to figure area (max width: 95% of frame)
                _max_vw = int(width * 0.95)
                _max_vh = int(height * figure_area_pct) - 24
                _vscale = min(_max_vw / max(1, _vpw), _max_vh / max(1, _vph), 2.5)
                _vpnw = max(1, int(_vpw * _vscale))
                _vpnh = max(1, int(_vph * _vscale))
                try:
                    _rfilter = Image.Resampling.LANCZOS
                except AttributeError:
                    _rfilter = Image.LANCZOS
                _vpimg = _vpimg.resize((_vpnw, _vpnh), _rfilter)
                # Add a rounded green border
                _vm, _vr = 12, 20
                _vpanel = Image.new("RGBA", (_vpnw + _vm*2, _vpnh + _vm*2), (0,0,0,0))
                _vpd = ImageDraw.Draw(_vpanel)
                try:
                    _vpd.rounded_rectangle([0, 0, _vpnw+_vm*2-1, _vpnh+_vm*2-1],
                                            radius=_vr, fill=_vfig_border_color)
                except Exception:
                    _vpd.rectangle([0, 0, _vpnw+_vm*2-1, _vpnh+_vm*2-1],
                                   fill=_vfig_border_color)
                _vpanel.paste(_vpimg, (_vm, _vm), _vpimg)
                _vfig_arr = np.asarray(_vpanel).astype(np.uint8)
                log.info("[INLINE-VISUAL] Figure ready for inline display: %s (%dx%d)",
                         _vfig_valid[0], _vpanel.size[0], _vpanel.size[1])
    except Exception as _vfe:
        log.warning("[INLINE-VISUAL] Early extraction failed: %s", _vfe)
        _vfig_arr = None

    # ── INTRO CODE OVERVIEW SLIDE ────────────────────────────────────────────
    # Before the per-section breakdown begins, show the COMPLETE code on a
    # single slide so the viewer always sees the full picture first.
    # This slide uses a short fixed duration (no audio); it is the visual
    # "table of contents" for the code that follows.
    seg_offset = 0.0          # MUST be initialised here — the overview block uses it
    _intro_slide_dur = 3.5   # seconds — enough to scan the full listing
    if full_code.strip() and len(sections) > 1:
        try:
            _intro_code_path = os.path.join(out_dir, "practical_intro_overview.png")
            _intro_panel_w   = int(width * 0.99)
            _intro_top_m     = int(height * top_space_pct)
            # Allocate up to 88% of the frame height for the overview panel
            _intro_max_h     = int(height * 0.88)
            _intro_display   = _format_code_for_display(full_code)
            # Only show the overview when the WHOLE listing is readable on one slide.  For long code
            # it would be tiny and cut off (lines the narrator then talks about but nobody sees),
            # so skip it - the per-section slides below show every line at a large font.
            _ov_probe_font = load_font(None, 30)
            _ov_probe_lines = _build_render_lines(_intro_display, _ov_probe_font, _intro_panel_w - 36 - 44 - 8)
            _, _ov_probe_h = _estimate_render_size(ImageDraw.Draw(Image.new("RGBA", (10, 10))),
                                                   _ov_probe_lines, _ov_probe_font)
            if _ov_probe_h + 44 > _intro_max_h - 36 - 70:
                raise RuntimeError("full code is too long for a readable one-slide overview")
            _intro_line_cnt  = max(1, _intro_display.count('\n') + 1)
            # Choose a font large enough to read but small enough to fit all lines
            _intro_pref_fs   = min(
                MAX_CODE_FONT_SIZE,
                max(MIN_CODE_FONT_SIZE, int(_intro_max_h / (_intro_line_cnt * 1.25)))
            )
            _ov_header_h = max(34, int(width * 0.034)) + 30
            render_code_to_image(
                _intro_display,
                _intro_code_path,
                width=_intro_panel_w - 36,          # the 18px border is added on each side afterwards
                padding=22,
                max_w=_intro_panel_w - 36,
                max_h=_intro_max_h - 36 - _ov_header_h,
                base_font_size=_intro_pref_fs,
                bg_color=(16, 16, 24, 215),
                allow_wrap=True,
                fill_width=True,
            )
            # Header band with the label (never covers code), then the cyan overview border
            _add_part_header(_intro_code_path, "Full Code Overview", (0, 210, 210, 255),
                             max(34, int(width * 0.034)), _ov_header_h, (16, 16, 24, 215),
                             progress=None, text_fill=(0, 0, 0, 255))
            _add_rounded_margin_panel(_intro_code_path,
                                      margin_color=(0, 210, 210, 255), margin=18, radius=34)

            _ov_final = Image.open(_intro_code_path).convert("RGBA")
            _ov_arr   = np.asarray(_ov_final).astype(np.uint8)
            _ov_ic    = _imageclip_from_array(_ov_arr, _intro_slide_dur)
            if _ov_ic is not None:
                _ov_ic = _call_set_duration(_ov_ic, _intro_slide_dur)
                # Get a background frame for the overview slide
                try:
                    _ov_bg = subclip_compat(bg_master, 0.0, _intro_slide_dur)
                    _ov_bg = _call_set_duration(_ov_bg, _intro_slide_dur)
                except Exception:
                    _ov_bg = _solid_imageclip(width, height, duration=_intro_slide_dur)
                _ov_cp_w = getattr(_ov_ic, 'w', _ov_arr.shape[1])
                _ov_cp_x = max(0, (width - _ov_cp_w) // 2)
                _ov_cp_y = _intro_top_m
                _ov_ic   = _call_set_position(_ov_ic, (_ov_cp_x, _ov_cp_y))
                _ov_ic   = _call_set_duration(_ov_ic, _intro_slide_dur)
                _ov_composed = CompositeVideoClip([_ov_bg, _ov_ic], size=(width, height))
                _ov_composed = _call_set_duration(_ov_composed, _intro_slide_dur)
                _ov_playable = _ensure_playable_clip(_ov_composed, _intro_slide_dur)
                practical_clips.append(_ov_playable)
                seg_offset += _intro_slide_dur
                log.info("[INTRO-OVERVIEW] Added full-code overview slide (%.1fs)", _intro_slide_dur)
        except Exception as _ov_e:
            log.debug("[INTRO-OVERVIEW] Could not create overview slide: %s", _ov_e)

    # iterate sections
    # seg_offset already holds the overview-slide advance (or 0.0 if skipped)
    for i, sec in enumerate(sections):
        code_block = (sec.get("code", "") or "").strip()
        expl_text = (sec.get("explanation", "") or "").strip()
        if i < len(explanations) and not expl_text:
            expl_text = (explanations[i] or "").strip()

        if not code_block and not expl_text:
            continue

        if not code_block and full_code.strip():
            code_block = full_code

        expl_text_for_tts = clean_tts_text(expl_text) if "clean_tts_text" in globals() else expl_text
        if not expl_text_for_tts:
            expl_text_for_tts = "Here is an example of this concept."

        # compute layout numbers once per section
        safety_margin = max(8, int(height * 0.03))
        top_margin = int(height * top_space_pct)
        code_area_height   = int(height * code_area_pct)
        figure_area_height = int(height * figure_area_pct)   # FIX D
        expl_area_height   = int(height * expl_area_pct)     # budget for the explanation panel
        code_panel_width = int(width * 0.99)
        expl_panel_width = int(width * 0.98)
        code_inner_w = max(260, code_panel_width - 24)
        _BORDER = 18   # thickness _add_rounded_margin_panel adds on every side

        # ── Measure the explanation panel FIRST ─────────────────────────────
        # It is rendered at the biggest font that fits its budget; whatever height it
        # does not need is handed to the code panel (which no longer has to shrink its
        # font to leave room).
        _measured_expl_h = expl_area_height
        try:
            _probe_path = os.path.join(out_dir, f"practical_expl_probe_{i}.png")
            render_expl_image_with_highlight(
                expl_text_for_tts, _probe_path,
                width_px=expl_panel_width - 2 * _BORDER,
                font_size=_EXPL_FONT_PX,
                highlight_word_index=-1,
                padding=32,
                max_h=max(120, expl_area_height - 2 * _BORDER),
                highlight_color=(255, 213, 0, 255),
                crop_to_content=False,
            )
            with Image.open(_probe_path) as _pim:
                _measured_expl_h = min(expl_area_height, _pim.size[1] + 2 * _BORDER)
            try:
                os.remove(_probe_path)
            except Exception:
                pass
        except Exception:
            pass

        _gap_px = int(height * 0.02)
        _dynamic_code_max_h = max(
            int(height * 0.30),
            height - top_margin - safety_margin - _gap_px - _measured_expl_h
        )

        # Format the code to display: split mode -> section chunk (large font),
        # repeat mode -> full code (font fills the panel).
        _display_code = _format_code_for_display(
            full_code if repeat_full_code else code_block
        )
        _code_line_count = max(1, _display_code.count('\n') + 1) if _display_code.strip() else 20
        preferred_base_font = min(
            MAX_CODE_FONT_SIZE,
            max(MIN_CODE_FONT_SIZE, int(_dynamic_code_max_h / (_code_line_count * 1.30)))
        )

        try:
            _LANCZOS = Image.Resampling.LANCZOS
        except AttributeError:
            _LANCZOS = Image.LANCZOS

        def _fit_down(pil_img):
            """Uniformly shrink (never stretch) so the panel fits its box; text is never distorted."""
            iw, ih = pil_img.size
            s = min(1.0, code_panel_width / max(1, iw), _dynamic_code_max_h / max(1, ih))
            if s < 1.0:
                pil_img = pil_img.resize((max(1, int(iw * s)), max(1, int(ih * s))), _LANCZOS)
            return pil_img

        static_code_path = os.path.join(out_dir, f"practical_code_{i}.png")
        code_clip = None

        _code_bg = (18, 18, 18, 215)
        _show_part_badge = (not repeat_full_code) and len(sections) > 1
        _badge_font_px = max(30, int(width * 0.034))
        _header_h = (_badge_font_px + 30) if _show_part_badge else 0
        # Render at exactly the width/height left after the border so nothing is rescaled later.
        _code_render_w = code_panel_width - 2 * _BORDER
        _code_render_h = max(160, _dynamic_code_max_h - 2 * _BORDER - _header_h)

        try:
            if repeat_full_code and full_code.strip():
                if shared_code_arr is None:
                    render_code_to_image(
                        _display_code,
                        shared_code_path,
                        width=_code_render_w,
                        padding=22,
                        max_w=_code_render_w,
                        max_h=_code_render_h,
                        font_name=None,
                        base_font_size=preferred_base_font,
                        bg_color=_code_bg,
                        allow_wrap=True,
                        fill_width=True,
                        no_clip=True,
                    )
                    _add_rounded_margin_panel(shared_code_path, margin_color=(255, 215, 0, 255), margin=_BORDER, radius=34)
                    _sc_img = _fit_down(Image.open(shared_code_path).convert("RGBA"))
                    shared_code_arr = np.asarray(_sc_img).astype(np.uint8)

                code_clip = _imageclip_from_array(shared_code_arr, 1.0)
                if code_clip is None:
                    raise RuntimeError("Failed to create shared code ImageClip")
            else:
                render_code_to_image(
                    _display_code,           # formatted section code
                    static_code_path,
                    width=_code_render_w,
                    padding=22,
                    max_w=_code_render_w,
                    max_h=_code_render_h,
                    font_name=None,
                    base_font_size=preferred_base_font,
                    bg_color=_code_bg,
                    allow_wrap=True,
                    fill_width=True,
                    no_clip=True,
                )
                # ── Section-distinct border colour ──────────────────────
                _sec_palette = [
                    (255, 215,   0, 255),  # gold
                    ( 30, 144, 255, 255),  # dodger blue
                    ( 50, 205,  50, 255),  # lime green
                    (255, 100,   0, 255),  # orange
                    (180,  60, 220, 255),  # purple
                    (  0, 210, 190, 255),  # teal
                ]
                _sec_border = (
                    _sec_palette[i % len(_sec_palette)]
                    if not repeat_full_code else (255, 215, 0, 255)
                )

                # ── "Part X of N" pill + progress bar in a header band above the code ──
                if _show_part_badge:
                    _add_part_header(static_code_path, f"Part {i + 1} of {len(sections)}",
                                     _sec_border, _badge_font_px, _header_h, _code_bg,
                                     progress=(i + 1) / len(sections))

                _add_rounded_margin_panel(static_code_path,
                                          margin_color=_sec_border, margin=_BORDER, radius=34)

                img = _fit_down(Image.open(static_code_path).convert("RGBA"))
                arr = np.asarray(img).astype(np.uint8)
                code_clip = _imageclip_from_array(arr, 1.0)
                if code_clip is None:
                    raise RuntimeError("Failed to create code ImageClip")

            if getattr(code_clip, "w", 0) > code_panel_width:
                code_clip = _call_resize(code_clip, width=code_panel_width)
            if getattr(code_clip, "h", 0) > _dynamic_code_max_h:
                code_clip = _call_resize(code_clip, height=_dynamic_code_max_h)
        except Exception:
            ph_w = code_panel_width
            ph_h = min(int(_dynamic_code_max_h * 0.9), max(80, int(height * 0.22)))
            code_clip = _solid_imageclip(ph_w, ph_h, duration=1.0)

        # narration clip for this section
        aud_chunk_path = os.path.join(out_dir, f"practical_aud_{i}.mp3")
        audio_clip = None
        chunk_dur = None

        try:
            if expl_text_for_tts.strip():
                # ALWAYS regenerate: never reuse a stale file from a previous run.
                # A cached audio file may belong to a completely different topic or
                # explanation — reusing it destroys narrator/code synchronisation.
                if os.path.exists(aud_chunk_path):
                    try:
                        os.remove(aud_chunk_path)
                    except Exception:
                        pass
                generate_voice_gtts_with_retry(expl_text_for_tts, aud_chunk_path)
                audio_clip = AudioFileClip(aud_chunk_path)
                chunk_dur = float(audio_clip.duration or 0.0)
                if chunk_dur <= 0.05:
                    chunk_dur = max(2.0, len(expl_text_for_tts.split()) / 2.5)
            else:
                audio_clip = None
                chunk_dur = max(2.0, len(expl_text_for_tts.split()) / 2.5)
        except Exception as e:
            log.warning("[PRACTICAL] TTS/AUDIO failed for section %d: %s", i, e)
            audio_clip = None
            chunk_dur = max(2.0, len(expl_text_for_tts.split()) / 2.5)

        chunk_dur = max(1.0, float(chunk_dur or 2.0))

        if audio_clip is not None:
            try:
                try:
                    audio_clip = audio_clip.subclip(0, min(chunk_dur, float(audio_clip.duration)))
                except Exception:
                    try:
                        audio_clip = audio_clip.set_duration(float(chunk_dur))
                    except Exception:
                        pass
            except Exception:
                pass

        # explanation image clip
        static_expl_path = os.path.join(out_dir, f"practical_expl_{i}.png")
        try:
            expl_clip = _build_explanation_word_highlight_clip(
                expl_text=expl_text_for_tts,
                chunk_dur=chunk_dur,
                section_index=i,
                chunk_index=0,
                expl_panel_width=expl_panel_width,
                expl_area_height=expl_area_height
            )
            if expl_clip is None:
                raise RuntimeError("Failed to create expl ImageClip")

            expl_clip = _call_set_duration(expl_clip, chunk_dur)
            if getattr(expl_clip, "h", 0) and getattr(expl_clip, "h", 0) > expl_area_height:
                expl_clip = _call_resize(expl_clip, height=expl_area_height)
            if getattr(expl_clip, "w", 0) and getattr(expl_clip, "w", 0) > int(width * 0.98):
                expl_clip = _call_resize(expl_clip, width=int(width * 0.98))
        except Exception:
            try:
                render_expl_image_with_highlight(
                    expl_text_for_tts, static_expl_path,
                    width_px=expl_panel_width - 36,
                    font_size=_EXPL_FONT_PX,
                    highlight_word_index=-1,   # static fallback — no highlight
                    padding=32,
                    max_h=max(120, int(expl_area_height) - 36),
                    highlight_color=(255, 244, 120, 220),
                    crop_to_content=True
                )
                _add_rounded_margin_panel(static_expl_path, margin_color=_EXPL_PANEL_RGBA, margin=18, radius=34)

                img_e = Image.open(static_expl_path).convert("RGBA")
                arr_e = np.asarray(img_e).astype(np.uint8)
                expl_clip = _imageclip_from_array(arr_e, chunk_dur)
                if expl_clip is None:
                    raise RuntimeError("Failed to create expl ImageClip")
                expl_clip = _call_set_duration(expl_clip, chunk_dur)
                if getattr(expl_clip, "h", arr_e.shape[0]) > expl_area_height:
                    expl_clip = _call_resize(expl_clip, height=expl_area_height)
                if getattr(expl_clip, "w", arr_e.shape[1]) > int(width * 0.98):
                    expl_clip = _call_resize(expl_clip, width=int(width * 0.98))
            except Exception:
                ph_w = int(width * 0.94)
                ph_h = min(max(80, int(expl_area_height * 0.9)), max(60, int(expl_area_height)))
                expl_clip = _solid_imageclip(ph_w, ph_h, duration=chunk_dur)

        # background segment for this chunk
        try:
            seg_start = base_sample_t + seg_offset
            seg_end = seg_start + chunk_dur
            if bg_dur and seg_end > bg_dur:
                seg_start = max(0.0, bg_dur - chunk_dur)
                seg_end = seg_start + chunk_dur

            sub_bg = subclip_compat(bg_master, seg_start, seg_end)
            sub_bg = _call_set_duration(sub_bg, chunk_dur)
            try:
                sub_bg = _resize_exact(sub_bg, width, height)
            except Exception:
                pass
        except Exception:
            try:
                frame = _safe_get_frame(bg_master)
                sub_bg = _imageclip_from_array(frame, chunk_dur) if frame is not None else _solid_imageclip(width, height, duration=chunk_dur)
            except Exception:
                sub_bg = _solid_imageclip(width, height, duration=chunk_dur)

        # position code and explanation in the usable vertical area
        try:
            code_h = int(getattr(code_clip, "h", code_clip.size[1]) if code_clip is not None else 0)
            expl_h = int(getattr(expl_clip, "h", expl_clip.size[1]) if expl_clip is not None else 0)
        except Exception:
            code_h = 0
            expl_h = 0

        inter_gap = int(height * 0.02)
        combined_h = code_h + inter_gap + expl_h
        available_for_stack = height - top_margin - safety_margin

        if combined_h > available_for_stack:
            excess = combined_h - available_for_stack
            if expl_clip is not None and expl_h > 80:
                try:
                    new_expl_h = max(40, expl_h - int(excess * 0.75))
                    expl_clip = _call_resize(expl_clip, height=new_expl_h)
                    expl_h = int(getattr(expl_clip, "h", new_expl_h))
                except Exception:
                    pass
            combined_h = code_h + inter_gap + expl_h

            if combined_h > available_for_stack and code_clip is not None and code_h > 80:
                try:
                    new_code_h = max(60, code_h - int(combined_h - available_for_stack))
                    code_clip = _call_resize(code_clip, height=new_code_h)
                    code_h = int(getattr(code_clip, "h", new_code_h))
                except Exception:
                    pass
            combined_h = code_h + inter_gap + expl_h

        start_y = int(top_margin + max(0, (available_for_stack - combined_h) // 2))
        code_y = start_y
        expl_y = start_y + code_h + inter_gap

        # FIX H: Original per-section positioning is now handled by FIX F
        # inside the compositing block, so these assignments are kept as
        # no-ops (the code_y / expl_y variables still computed above are
        # only used as fallbacks if FIX F fails).

        # Compose background + code + figure + explanation
        try:
            final_bg = _call_set_duration(sub_bg, chunk_dur)
            final_bg = _call_set_position(final_bg, (0, 0))
            final_bg = _remove_mask(final_bg)

            # FIX F: Build figure_clip from the pre-extracted figure array.
            # Visual panel is COMPLETELY SUPPRESSED when:
            #   • _vfig_arr is None (no real plot was generated), OR
            #   • _code_has_plots is False (code only uses print() / no chart lib)
            # When a visual does exist it appears on the LAST section slide so
            # all earlier sections display their code with the largest readable
            # font and no competing panel. Dedicated post-section visual slides
            # follow separately (see "VISUAL SLIDES" block below the section loop).
            _is_last_section = (i == len(sections) - 1)
            figure_clip = None
            # Suppression rule: no figure panel unless code actually produces one.
            _show_figure = _INLINE_FIGURE_ON_LAST_SECTION and (_vfig_arr is not None) and _is_last_section and _code_has_plots
            if _show_figure:
                try:
                    figure_clip = _imageclip_from_array(_vfig_arr, chunk_dur)
                    if figure_clip is not None:
                        fig_max_h = max(60, int(height * figure_area_pct) - 16)
                        fig_max_w = max(120, int(width * 0.95))
                        _fcw = getattr(figure_clip, 'w', _vfig_arr.shape[1])
                        _fch = getattr(figure_clip, 'h', _vfig_arr.shape[0])
                        if _fcw > fig_max_w:
                            figure_clip = _call_resize(figure_clip, width=fig_max_w)
                            _fch = int(_fch * fig_max_w / max(1, _fcw))
                        if _fch > fig_max_h:
                            figure_clip = _call_resize(figure_clip, height=fig_max_h)
                        figure_clip = _call_set_duration(figure_clip, chunk_dur)
                except Exception as _fce:
                    log.debug("[INLINE-VISUAL] Could not build figure clip: %s", _fce)
                    figure_clip = None

            # ── Dynamic bottom-anchored layout ─────────────────────────────
            # Code panel: starts at top_margin and expands downward as far as
            # the rendered code requires (no fixed cap beyond _dynamic_code_max_h).
            # Explanation panel: always pinned to the extreme bottom of the frame.
            # Figure panel: sits between code and explanation when space allows;
            # automatically hidden when long code would overlap it so that every
            # line of generated practical code is always fully displayed.
            _code_h2  = int(getattr(code_clip,   'h', 0) if code_clip   else 0)
            _fig_h2   = int(getattr(figure_clip, 'h', 0) if figure_clip else 0)
            _expl_h2  = int(getattr(expl_clip,   'h', 0) if expl_clip   else 0)
            _inter2   = int(height * 0.015)

            # Code: anchored at the top of the frame
            _code_y2      = top_margin
            _code_bottom2 = _code_y2 + _code_h2

            # Explanation: pinned to the extreme bottom
            _expl_y2 = height - safety_margin - _expl_h2

            # Figure: positioned just above the explanation
            if figure_clip is not None:
                _fig_y2 = _expl_y2 - _inter2 - _fig_h2
            else:
                _fig_y2 = _expl_y2

            # If code is long and would overlap the figure area, hide the figure
            # so the code panel can occupy the full height of the screen.
            if figure_clip is not None and _code_bottom2 > (_fig_y2 - _inter2):
                figure_clip = None
                _fig_h2 = 0
                _fig_y2 = _expl_y2

            # Last-resort guard: if code still overlaps explanation, push
            # explanation below the code with a small gap.
            if _code_bottom2 > (_expl_y2 - _inter2):
                _expl_y2 = _code_bottom2 + _inter2

            if code_clip is not None:
                try:
                    _ccw = getattr(code_clip, 'w', width)
                    _cx2 = max(0, (width - _ccw) // 2)
                    code_clip = _call_set_position(code_clip, (_cx2, int(_code_y2)))
                    code_clip = _call_set_duration(code_clip, chunk_dur)
                except Exception:
                    pass

            if figure_clip is not None:
                try:
                    _fcw2 = getattr(figure_clip, 'w', width)
                    _fx2  = max(0, (width - _fcw2) // 2)
                    figure_clip = _call_set_position(figure_clip, (_fx2, int(_fig_y2)))
                    figure_clip = _call_set_duration(figure_clip, chunk_dur)
                except Exception:
                    pass

            if expl_clip is not None:
                try:
                    _ecw2 = getattr(expl_clip, 'w', width)
                    _ex2  = max(0, (width - _ecw2) // 2)
                    expl_clip = _call_set_position(expl_clip, (_ex2, int(_expl_y2)))
                    expl_clip = _call_set_duration(expl_clip, chunk_dur)
                except Exception:
                    pass

            elements = [final_bg]
            if code_clip is not None:
                elements.append(code_clip)
            if figure_clip is not None:                # FIX F: figure inline
                elements.append(figure_clip)
            if expl_clip is not None:
                elements.append(expl_clip)

            composed = CompositeVideoClip(elements, size=(width, height))
            composed = _call_set_duration(composed, chunk_dur)

            if audio_clip is not None:
                try:
                    try:
                        audio_clip = audio_clip.set_duration(float(chunk_dur))
                    except Exception:
                        pass
                    if voice_volume != 1.0:
                        try:
                            audio_clip = audio_clip.volumex(float(voice_volume))
                        except Exception:
                            try:
                                audio_clip = audio_clip.multiply_volume(float(voice_volume))
                            except Exception:
                                pass
                    try:
                        sa = globals().get("set_audio_compat")
                        if callable(sa):
                            composed = sa(composed, audio_clip)
                        else:
                            composed = composed.set_audio(audio_clip)
                    except Exception:
                        try:
                            composed = composed.set_audio(audio_clip)
                        except Exception:
                            pass
                except Exception:
                    log.debug("[PRACTICAL] failed attaching audio for section %d", i)

            composed = _call_set_duration(composed, chunk_dur)
            final_playable = _ensure_playable_clip(composed, chunk_dur)
            practical_clips.append(final_playable)
        except Exception as e:
            log.warning("[PRACTICAL] Failed to compose final section %d: %s", i, e)
            try:
                audio_bg = sub_bg
                if audio_clip is not None:
                    try:
                        sa = globals().get("set_audio_compat")
                        if callable(sa):
                            audio_bg = sa(audio_bg, audio_clip)
                        else:
                            audio_bg = audio_bg.set_audio(audio_clip)
                    except Exception:
                        try:
                            audio_bg = audio_bg.set_audio(audio_clip)
                        except Exception:
                            pass
                audio_bg = _ensure_playable_clip(audio_bg, chunk_dur)
                practical_clips.append(audio_bg)
            except Exception:
                pass

        seg_offset += float(chunk_dur)

    # ── VISUAL SLIDES — appended AFTER all code sections ────────────────────
    # When the practical code contains matplotlib/seaborn/plotly calls we
    # extract every figure it produces and render one dedicated slide per
    # figure, placed after the last code-section slide.  Each visual slide
    # gets its own synced caption + TTS audio drawn from visual_narration.
    #
    # When the code has NO plotting statements (_code_has_plots is False)
    # this entire block is skipped so no empty "visual output" frame ever
    # appears in the video.
    if not (visual_narration and visual_narration.strip()):
        visual_narration = "Here is the output from running the code example."
    if _code_has_plots and full_code.strip():
        try:
            log.info("[VISUAL] Extracting visual(s) and appending to timeline...")
        except Exception:
            pass

        try:
            resample_filter = Image.Resampling.LANCZOS
        except AttributeError:
            resample_filter = Image.LANCZOS

        MAX_VISUAL_SLIDES = 5
        MAX_VISUAL_UPSCALE = 2.5

        # Fixed, stacked layout: image band on top, caption band pinned to the
        # bottom. Because they're stacked (not independently centered) a large
        # chart can never end up hidden behind the caption or spilling off-frame.
        vis_top_margin = int(height * 0.04)
        vis_bottom_margin = int(height * 0.05)
        vis_caption_area_h = int(height * 0.22)
        vis_gap = int(height * 0.02)
        vis_image_max_w = int(width * 0.92)
        vis_image_max_h = max(
            200,
            height - vis_top_margin - vis_bottom_margin - vis_caption_area_h - vis_gap
        )

        # 1. Extract EVERY figure the AI code produced (falls back to one debug image).
        visual_img_base = os.path.join(out_dir, "extracted_visual.png")
        try:
            visual_img_paths = extract_and_render_visual(full_code, visual_img_base)
        except Exception as e:
            log.warning("[VISUAL] extract_and_render_visual failed: %s", e)
            visual_img_paths = []

        # 2. Any single figure still too tall to read as one slide (e.g. a tall
        #    multi-subplot figure) gets sliced into sequential horizontal bands
        #    instead of being squeezed or cropped to force it into the box.
        expanded_paths = []
        for p in visual_img_paths:
            try:
                with Image.open(p) as im0:
                    im0 = im0.convert("RGBA")
                    iw, ih = im0.size
                    if iw <= 0 or ih <= 0:
                        continue
                    scaled_h_at_max_w = ih * (vis_image_max_w / iw)
                    if scaled_h_at_max_w > vis_image_max_h * 1.6:
                        n_slices = min(4, max(2, math.ceil(scaled_h_at_max_w / vis_image_max_h)))
                        slice_h_src = math.ceil(ih / n_slices)
                        base_p = os.path.splitext(p)[0]
                        for si in range(n_slices):
                            y0 = si * slice_h_src
                            y1 = min(ih, y0 + slice_h_src)
                            if y1 <= y0:
                                continue
                            crop = im0.crop((0, y0, iw, y1))
                            slice_path = f"{base_p}_part{si + 1}.png"
                            crop.save(slice_path)
                            expanded_paths.append(slice_path)
                    else:
                        expanded_paths.append(p)
            except Exception as e:
                log.debug("[VISUAL] Could not inspect/slice %s: %s", p, e)
                expanded_paths.append(p)

        visual_img_paths = (expanded_paths or visual_img_paths)[:MAX_VISUAL_SLIDES]

        # FIX 3b: Filter out the dark-red error/debug placeholder that
        # extract_and_render_visual produces when the code has no plots.
        def _is_real_plot(p):
            try:
                from PIL import Image as _PILImg
                import numpy as _np2
                with _PILImg.open(p) as _im:
                    _arr = _np2.array(_im.convert("RGB")).astype(float)
                # Debug image is solid dark-red ≈ (139, 0, 0)
                r_m = float(_np2.mean(_arr[:,:,0]))
                g_m = float(_np2.mean(_arr[:,:,1]))
                b_m = float(_np2.mean(_arr[:,:,2]))
                if r_m > 90 and g_m < 25 and b_m < 25:
                    return False
                # Blank/white image has near-zero std
                if float(_np2.std(_arr)) < 8:
                    return False
                return True
            except Exception:
                return True  # if we can't check, assume it's real

        visual_img_paths = [p for p in visual_img_paths if _is_real_plot(p)]

        if visual_img_paths:
            n_slides = len(visual_img_paths)

            # 3. Split narration into n_slides roughly-even word chunks so each
            #    slide gets its own synced caption + audio, advancing together with
            #    the images instead of one long narration playing over a static frame.
            narration_words = re.findall(r"\S+", visual_narration.strip()) or visual_narration.strip().split()
            if n_slides > 1 and len(narration_words) >= n_slides:
                per = math.ceil(len(narration_words) / n_slides)
                narration_chunks = [
                    " ".join(narration_words[i:i + per]).strip()
                    for i in range(0, len(narration_words), per)
                ]
                narration_chunks = [c for c in narration_chunks if c][:n_slides]
                while len(narration_chunks) < n_slides:
                    narration_chunks.append("")
            else:
                narration_chunks = [visual_narration.strip()] + [""] * (n_slides - 1)

            for vi, (img_path, narr_chunk) in enumerate(zip(visual_img_paths, narration_chunks)):
                narr_for_tts = clean_tts_text(narr_chunk) if ("clean_tts_text" in globals() and narr_chunk.strip()) else narr_chunk
                if not narr_for_tts.strip() and vi == 0:
                    narr_for_tts = "Here is the resulting visualization."

                # 3a. Narration audio for this slide only (a silent slide just holds
                #     the image a little longer instead of playing no audio at all).
                visual_audio_clip = None
                vis_dur = None
                if narr_for_tts.strip():
                    visual_audio_path = os.path.join(out_dir, f"practical_visual_audio_{vi}.mp3")
                    try:
                        if not os.path.exists(visual_audio_path) or os.path.getsize(visual_audio_path) < 100:
                            generate_voice_gtts_with_retry(narr_for_tts, visual_audio_path)
                        visual_audio_clip = AudioFileClip(visual_audio_path)
                        vis_dur = float(visual_audio_clip.duration or 0.0) + 0.4
                    except Exception as e:
                        log.warning("[VISUAL] Failed to generate audio for slide %d: %s", vi, e)
                        visual_audio_clip = None
                        vis_dur = max(2.5, len(narr_for_tts.split()) / 2.5)
                else:
                    vis_dur = 2.0

                vis_dur = max(1.2, float(vis_dur))

                # 3b. Contain-fit the chart into the reserved image band with a
                #     single resize pass: never cropped, never larger than the box,
                #     aspect ratio preserved, small charts allowed to upscale a bit
                #     so they still read clearly.
                try:
                    im = Image.open(img_path).convert("RGBA")
                    iw, ih = im.size
                    scale = min(vis_image_max_w / iw, vis_image_max_h / ih, MAX_VISUAL_UPSCALE)
                    new_w = max(1, int(iw * scale))
                    new_h = max(1, int(ih * scale))
                    im_resized = im.resize((new_w, new_h), resample_filter)
                    sized_path = os.path.join(out_dir, f"practical_visual_img_{vi}.png")
                    im_resized.save(sized_path)
                    _add_rounded_margin_panel(sized_path, margin_color=(52, 199, 89, 255), margin=16, radius=28)

                    img_sized = Image.open(sized_path).convert("RGBA")
                    arr_img = np.asarray(img_sized).astype(np.uint8)
                    vis_img_clip = _imageclip_from_array(arr_img, vis_dur)
                    if vis_img_clip is None:
                        raise RuntimeError("Could not build image clip")
                    final_h = int(getattr(vis_img_clip, "h", img_sized.size[1]))
                except Exception as e:
                    log.warning("[VISUAL] Failed to load/scale slide %d (%s): %s", vi, img_path, e)
                    continue

                image_top = vis_top_margin + max(0, (vis_image_max_h - final_h) // 2)
                vis_img_clip = _call_set_position(vis_img_clip, ("center", int(image_top)))
                vis_img_clip = _call_set_duration(vis_img_clip, vis_dur)

                # 3c. Background sampled continuously across the whole visual sequence.
                try:
                    seg_start = base_sample_t + seg_offset
                    seg_end = seg_start + vis_dur
                    if bg_dur and seg_end > bg_dur:
                        seg_start = max(0.0, bg_dur - vis_dur)
                        seg_end = seg_start + vis_dur
                    bg_vis = subclip_compat(bg_master, seg_start, seg_end)
                    bg_vis = _call_set_duration(bg_vis, vis_dur)
                    bg_vis = _resize_exact(bg_vis, width, height)
                except Exception:
                    bg_vis = _solid_imageclip(width, height, color=(20, 20, 20), duration=vis_dur)
                bg_vis = _remove_mask(bg_vis)

                elements_vis = [bg_vis, vis_img_clip]

                # 3d. "n / N" indicator so viewers know the chart continues on the next slide.
                if n_slides > 1:
                    try:
                        indicator_path = os.path.join(out_dir, f"practical_visual_indicator_{vi}.png")
                        render_expl_image_with_highlight(
                            f"{vi + 1} / {n_slides}", indicator_path,
                            width_px=int(width * 0.3),
                            font_size=max(20, int(width * 0.03)),
                            highlight_word_index=-1,
                            padding=12,
                            max_h=int(vis_top_margin * 1.8),
                            crop_to_content=True,
                        )
                        img_ind = Image.open(indicator_path).convert("RGBA")
                        ind_clip = _imageclip_from_array(np.asarray(img_ind).astype(np.uint8), vis_dur)
                        ind_clip = _call_set_duration(ind_clip, vis_dur)
                        ind_clip = _call_set_position(ind_clip, ("center", int(vis_top_margin * 0.15)))
                        elements_vis.append(ind_clip)
                    except Exception:
                        pass

                # 3e. Caption panel pinned to a fixed bottom band so it can never
                #     overlap or hide behind the chart image above it.
                if narr_for_tts.strip():
                    try:
                        vis_text_path = os.path.join(out_dir, f"practical_visual_text_{vi}.png")
                        render_expl_image_with_highlight(
                            narr_for_tts, vis_text_path,
                            width_px=int(width * 0.94),
                            font_size=max(30, int(width * 0.044)),
                            highlight_word_index=-1,  # -1 avoids applying highlight overlays
                            padding=24,
                            max_h=vis_caption_area_h,
                            crop_to_content=True
                        )
                        _add_rounded_margin_panel(vis_text_path, margin_color=_EXPL_PANEL_RGBA, margin=18, radius=34)

                        img_vt = Image.open(vis_text_path).convert("RGBA")
                        vis_text_clip = _imageclip_from_array(np.asarray(img_vt).astype(np.uint8), vis_dur)
                        vis_text_clip = _call_set_duration(vis_text_clip, vis_dur)

                        caption_h = int(getattr(vis_text_clip, "h", vis_caption_area_h))
                        caption_y = height - vis_bottom_margin - caption_h
                        vis_text_clip = _call_set_position(vis_text_clip, ("center", int(caption_y)))
                        elements_vis.append(vis_text_clip)
                    except Exception as e:
                        log.debug("[VISUAL] Could not render caption for slide %d: %s", vi, e)

                # 3f. Compose, attach audio, and push onto the timeline.
                try:
                    final_vis_clip = CompositeVideoClip(elements_vis, size=(width, height))
                    final_vis_clip = _call_set_duration(final_vis_clip, vis_dur)

                    if visual_audio_clip is not None:
                        try:
                            if voice_volume != 1.0:
                                try:
                                    visual_audio_clip = visual_audio_clip.volumex(float(voice_volume))
                                except Exception:
                                    try:
                                        visual_audio_clip = visual_audio_clip.multiply_volume(float(voice_volume))
                                    except Exception:
                                        pass
                            sa = globals().get("set_audio_compat")
                            if callable(sa):
                                final_vis_clip = sa(final_vis_clip, visual_audio_clip)
                            else:
                                final_vis_clip = final_vis_clip.set_audio(visual_audio_clip)
                        except Exception:
                            pass

                    final_playable_vis = _ensure_playable_clip(final_vis_clip, vis_dur)
                    practical_clips.append(final_playable_vis)
                    seg_offset += float(vis_dur)
                except Exception as e:
                    log.warning("[VISUAL] Failed to compose slide %d: %s", vi, e)

    return practical_clips
    
# =========================
# Helper utilities
# =========================

def set_position_compat(clip, pos):
    try:
        return clip.set_position(pos)
    except AttributeError:
        return clip.with_position(pos)

def set_opacity_compat(clip, opacity):
    try:
        return clip.set_opacity(opacity)
    except AttributeError:
        return clip.with_opacity(opacity)

def fit_to_canvas(clip, size=(1080, 1920), bg_color=(0, 0, 0)):
    target_w, target_h = size
    clip_w = getattr(clip, "w", None) or clip.size[0]
    clip_h = getattr(clip, "h", None) or clip.size[1]

    if clip_w <= 0 or clip_h <= 0:
        return clip

    scale = min(target_w / clip_w, target_h / clip_h)

    try:
        clip = clip.resize(scale)
    except Exception:
        try:
            clip = clip.resize(width=int(clip_w * scale))
        except Exception:
            pass

    bg = set_duration_compat(ColorClip(size=size, color=bg_color), clip.duration)

    return set_duration_compat(
        CompositeVideoClip(
            [bg, set_position_compat(clip, ("center", "center"))],
            size=size,
        ),
        clip.duration
    )

# =========================
# Title rendering helpers
# =========================
import re

TITLE_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "could", "did", "do",
    "does", "during", "for", "from", "how", "i", "in", "into", "is", "it", "its",
    "learn", "me", "of", "on", "please", "show", "teach", "the", "their", "them",
    "these", "this", "those", "to", "tutorial", "understand", "use", "using",
    "with", "what", "when", "where", "which", "why", "you", "your", "then", "next",
    "after", "that", "purpose", "illustration", "illustrate", "example", "examples",
    "following", "explain", "explained", "explaining", "guide", "demonstrate",
}

TECH_REWRITES = [
    (r"\bdata frame\b", "dataframe"),
    (r"\brename column\(s\)\b", "rename columns"),
    (r"\brename column\b", "rename columns"),
    (r"\btry except else finally\b", "try except else finally"),
    (r"\btry except else\b", "try except else"),
    (r"\bfinally block\b", "finally block"),
    (r"\bexception handling\b", "exception handling"),
    (r"\bdictionary fromkeys\b", "dictionary fromkeys"),
    (r"\bset default\b", "setdefault"),
]

def _clean_prompt_for_title(prompt: str) -> str:
    if not prompt:
        return ""

    text = str(prompt).lower().strip()
    text = re.sub(r"[_\-]+", " ", text)
    text = re.sub(r"[\"'`“”‘’?.!,:;()\[\]{}]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    text = re.split(
        r"\b(?:then|and then|after that|next|for the purpose of|for illustration|"
        r"for example|to illustrate|so that)\b",
        text,
    )[0].strip()

    for pattern, replacement in TECH_REWRITES:
        text = re.sub(pattern, replacement, text)

    filler_patterns = [
        r"\b(?:explain|describe|show|illustrate|learn|teach|understand|demonstrate)\b",
        r"\b(?:how to|what is|what are|what does|why is|why are)\b",
        r"\b(?:in python|python|with pandas|using pandas|duringpython)\b",
        r"\b(?:the following|following|for the purpose of illustration)\b",
    ]
    for pat in filler_patterns:
        text = re.sub(pat, " ", text)

    text = re.sub(r"\s+", " ", text).strip()

    words = [w for w in text.split() if w not in TITLE_STOPWORDS]
    return " ".join(words).strip()

def _title_from_cleaned(cleaned: str, max_words: int = 6) -> str:
    if not cleaned:
        return "PYTHON TUTORIAL"

    low = cleaned.lower()

    if "dataframe" in low and any(k in low for k in ("rename columns", "rename column")):
        return "DATAFRAME RENAME COLUMNS"
    if "dataframe" in low and any(k in low for k in ("attributes", "methods", "shape", "head", "tail", "info", "describe")):
        return "DATAFRAME ATTRIBUTES AND METHODS"
    if "dataframe" in low and any(k in low for k in ("create", "build", "make", "construct", "load")):
        return "DATAFRAME BASICS"

    if "series" in low and any(k in low for k in ("attributes", "methods", "shape", "head", "tail", "info", "describe")):
        return "SERIES ATTRIBUTES AND METHODS"
    if "series" in low and any(k in low for k in ("create", "build", "make", "construct", "load")):
        return "SERIES BASICS"

    if "try except else" in low and "finally" in low:
        return "PYTHON TRY EXCEPT ELSE FINALLY"
    if "try except else" in low:
        return "PYTHON TRY EXCEPT ELSE"
    if "finally block" in low or low == "finally":
        return "PYTHON FINALLY BLOCK"
    if "exception handling" in low:
        return "PYTHON EXCEPTION HANDLING"
    if "multiple errors" in low:
        return "PYTHON MULTIPLE ERRORS"
    if "split" in low and "splitlines" in low:
        return "PYTHON SPLIT VS SPLITLINES"
    if "fromkeys" in low:
        return "DICTIONARY FROMKEYS"
    if "setdefault" in low and "update" in low:
        return "DICT SETDEFAULT VS UPDATE"

    words = cleaned.split()
    title = " ".join(words[:max_words]).upper()
    title = re.sub(r"[^A-Z0-9\s&/\-]", "", title)
    title = re.sub(r"\s+", " ", title).strip()

    if not title:
        return "PYTHON TUTORIAL"

    if title.startswith(("PYTHON ", "PANDAS ", "DATAFRAME ", "SERIES ", "DICT ", "DICTIONARY ")):
        return title[:50].strip()

    return f"PYTHON {title}"[:50].strip()

def make_display_title(prompt: str) -> str:
    cleaned = _clean_prompt_for_title(prompt)
    return _title_from_cleaned(cleaned, max_words=6)

def generate_display_title_with_gemini(prompt: str) -> str:
    """
    Ask Gemini for a concise, ALL-CAPS lesson title (at most 6 words).
    Falls back to the rule-based make_display_title() on any failure.
    """
    fallback = make_display_title(prompt)

    _override = _env_text("TUTORIAL_DISPLAY_TITLE")
    if _override:
        return _override.upper()[:50]

    try:

        # Instruct Gemini to return ONLY the title text — nothing else.
        instruction = (
            "Return ONLY a lesson title. Nothing else. No explanation.\n"
            "Rules:\n"
            "  - Maximum 6 words\n"
            "  - ALL CAPS\n"
            "  - No punctuation\n"
            "  - No question words (how, what, why, when, where)\n"
            "  - No filler verbs (explain, show, illustrate, learn, understand)\n"
            "  - Prefer a precise technical phrase\n"
            "  - Dataframe column renaming   -> DATAFRAME RENAME COLUMNS\n"
            "  - Dataframe attributes/methods -> DATAFRAME ATTRIBUTES AND METHODS\n"
            "  - Dataframe creation/loading   -> DATAFRAME BASICS\n"
            "  - Pandas Series attributes     -> SERIES ATTRIBUTES AND METHODS\n"
            f"Prompt: {prompt}"
        )

        raw, _title_model = _gemini_generate_text(instruction, label="TITLE", max_rounds=2)
        raw = (raw or "").strip()
        if not raw:
            return fallback

        # Keep only the first output line; strip surrounding quotes / extraneous chars.
        title = raw.splitlines()[0].strip()
        title = re.sub(r"""['"\u2018\u2019\u201c\u201d`]""", "", title)
        title = re.sub(r"[^A-Za-z0-9\s&/\-]", "", title)
        title = re.sub(r"\s+", " ", title).strip().upper()

        if not title:
            return fallback

        noise = {
            "EXPLAIN", "SHOW", "HOW", "WHAT", "WHY", "ILLUSTRATE",
            "LEARN", "UNDERSTAND", "THE", "FOLLOWING", "USING", "WITH",
        }
        words = [w for w in title.split() if w not in noise]
        title = " ".join(words[:6]).strip()

        return title or fallback

    except Exception:
        return fallback

def _find_font_path():
    candidates = [
        os.path.join(os.getcwd(), "DejaVuSans-Bold.ttf"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        "C:\\Windows\\Fonts\\arialbd.ttf",
        "C:\\Windows\\Fonts\\calibrib.ttf",
    ]
    for fp in candidates:
        if os.path.isfile(fp):
            return fp
    try:
        from matplotlib import font_manager
        fp = font_manager.findfont("DejaVu Sans", fallback_to_default=True)
        if fp and os.path.isfile(fp):
            return fp
    except Exception:
        pass
    return None

def _make_font(size: int):
    font_path = _find_font_path()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size=size)
        except Exception:
            pass
    return ImageFont.load_default()

def _word_style(word: str, idx: int, total: int):
    w = word.upper().strip()
    if w == "PYTHON":
        return ("#45E06C", 1.20)
    if w in {"VS", "V/S"}:
        return ("#FFD54A", 0.92)
    if idx == 0 and total > 1:
        return ("#FFD54A", 1.10)
    if len(w) >= 10:
        return ("#FFFFFF", 0.92)
    if len(w) <= 4:
        return ("#FFFFFF", 1.05)
    return ("#FFFFFF", 1.00)

def _measure_word(draw, word: str, font):
    bbox = draw.textbbox((0, 0), word, font=font, stroke_width=0)
    return max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1])

def render_dynamic_title_image(
    title_text: str,
    box_size=(700, 420),
    max_font=104,
    min_font=34,
    line_gap_ratio=0.20,
):
    """
    Render a transparent title image that auto-fits in the given box,
    scales words independently, and adds stroke + glow.
    """
    box_w, box_h = box_size
    words = [w for w in str(title_text).strip().split() if w.strip()]
    if not words:
        words = ["PYTHON"]

    for base_size in range(max_font, min_font - 1, -2):
        word_specs = []
        for idx, word in enumerate(words):
            fill, scale = _word_style(word, idx, len(words))
            fs = max(18, int(base_size * scale))
            font = _make_font(fs)
            word_specs.append({
                "word": word.upper(),
                "fill": fill,
                "font": font,
                "size": fs,
            })

        probe = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(probe)

        lines = []
        current = []
        current_width = 0
        space_width = max(6, int(base_size * 0.28))

        for spec in word_specs:
            ww, wh = _measure_word(d, spec["word"], spec["font"])
            token_w = ww
            if current:
                token_w += space_width

            if current and (current_width + token_w > box_w):
                lines.append(current)
                current = [spec]
                current_width = ww
            else:
                current.append(spec)
                current_width += token_w

        if current:
            lines.append(current)

        line_metrics = []
        total_height = 0
        line_gap = max(4, int(base_size * line_gap_ratio))

        for line in lines:
            widths = []
            heights = []
            for spec in line:
                ww, wh = _measure_word(d, spec["word"], spec["font"])
                widths.append(ww)
                heights.append(wh)
            line_w = sum(widths) + space_width * max(0, len(line) - 1)
            line_h = max(heights) if heights else base_size
            line_metrics.append((line_w, line_h))
            total_height += line_h

        total_height += line_gap * max(0, len(lines) - 1)

        if len(lines) <= 4 and total_height <= box_h:
            img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
            glow_layer = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
            text_layer = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
            glow_draw = ImageDraw.Draw(glow_layer)
            text_draw = ImageDraw.Draw(text_layer)

            stroke_width = max(2, int(base_size * 0.11))
            glow_radius = max(3, int(base_size * 0.10))
            y = max(0, (box_h - total_height) // 2)

            for line_idx, line in enumerate(lines):
                line_w, line_h = line_metrics[line_idx]
                x = max(0, (box_w - line_w) // 2)

                for spec in line:
                    ww, wh = _measure_word(d, spec["word"], spec["font"])

                    glow_fill = (64, 255, 140, 120)
                    if spec["word"] == "PYTHON":
                        glow_fill = (70, 220, 255, 120)
                    elif spec["word"] in {"VS", "V/S"}:
                        glow_fill = (255, 210, 80, 120)

                    offsets = [
                        (-3, -3), (-2, -2), (-1, -1),
                        (1, 1), (2, 2), (3, 3),
                        (-2, 2), (2, -2), (0, 3), (3, 0)
                    ]
                    for ox, oy in offsets:
                        glow_draw.text(
                            (x + ox, y + (line_h - wh) // 2 + oy),
                            spec["word"],
                            font=spec["font"],
                            fill=glow_fill,
                        )

                    text_draw.text(
                        (x, y + (line_h - wh) // 2),
                        spec["word"],
                        font=spec["font"],
                        fill=spec["fill"],
                        stroke_width=stroke_width,
                        stroke_fill=(0, 0, 0, 255),
                    )

                    x += ww + space_width

                y += line_h + line_gap

            glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=glow_radius))
            img = Image.alpha_composite(img, glow_layer)
            img = Image.alpha_composite(img, text_layer)
            return img

    img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    font = _make_font(min_font)
    d.text((0, 0), title_text.upper(), font=font, fill=(255, 255, 255, 255))
    return img

def render_centered_link_image(
    link_text: str,
    box_size=(980, 170),
    max_font=62,
    min_font=24,
):
    """
    Render a centered, bold, auto-fitting link label with stronger stroke + glow.
    """
    box_w, box_h = box_size
    text = (link_text or "").strip() or "youtube.com/@codingforfreedom_098"

    font_path = None
    candidates = [
        os.path.join(os.getcwd(), "DejaVuSans-Bold.ttf"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        "C:\\Windows\\Fonts\\arialbd.ttf",
        "C:\\Windows\\Fonts\\calibrib.ttf",
    ]
    for fp in candidates:
        if os.path.isfile(fp):
            font_path = fp
            break

    def make_font(sz):
        if font_path:
            try:
                return ImageFont.truetype(font_path, sz)
            except Exception:
                pass
        return ImageFont.load_default()

    for size in range(max_font, min_font - 1, -2):
        font = make_font(size)
        probe = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(probe)

        stroke_w = max(3, int(size * 0.14))
        bbox = d.textbbox((0, 0), text, font=font, stroke_width=stroke_w)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]

        if text_w <= box_w - 24 and text_h <= box_h - 18:
            img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
            glow = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
            shadow = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))

            draw_glow = ImageDraw.Draw(glow)
            draw_shadow = ImageDraw.Draw(shadow)
            draw = ImageDraw.Draw(img)

            x = (box_w - text_w) // 2
            y = (box_h - text_h) // 2

            # Strong shadow for depth
            draw_shadow.text(
                (x + 4, y + 4),
                text,
                font=font,
                fill=(0, 0, 0, 200),
                stroke_width=stroke_w,
                stroke_fill=(0, 0, 0, 255),
            )

            # Glow pass
            glow_fill = (70, 220, 255, 140)
            offsets = [(-3, -3), (-2, -2), (-1, -1), (1, 1), (2, 2), (3, 3), (0, 3), (3, 0)]
            for ox, oy in offsets:
                draw_glow.text(
                    (x + ox, y + oy),
                    text,
                    font=font,
                    fill=glow_fill,
                )

            shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(2, int(size * 0.08))))
            glow = glow.filter(ImageFilter.GaussianBlur(radius=max(2, int(size * 0.08))))

            img = Image.alpha_composite(img, shadow)
            img = Image.alpha_composite(img, glow)

            # Main bold text
            draw.text(
                (x, y),
                text,
                font=font,
                fill=(255, 255, 255, 255),
                stroke_width=stroke_w,
                stroke_fill=(0, 0, 0, 255),
            )
            return img

    font = make_font(min_font)
    img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.text((10, 10), text, font=font, fill=(255, 255, 255, 255))
    return img

# =========================
# Intro / Outro template builders
# =========================

def render_code_teaser(code: str, width: int = 960, max_lines: int = 4):
    """A small dark panel with the first few real lines of the lesson code, or None."""
    lines = [l.rstrip() for l in (code or "").splitlines()
             if l.strip() and not l.lstrip().startswith(("#", "import ", "from ", '"""'))][:max_lines]
    if not lines:
        return None
    lines = [l if len(l) <= 44 else l[:41] + "..." for l in lines]
    font = None
    for name in ("consolab.ttf", "consola.ttf", "DejaVuSansMono-Bold.ttf"):
        try:
            font = ImageFont.truetype(name, 36)
            break
        except OSError:
            pass
    font = font or ImageFont.load_default()
    img = Image.new("RGBA", (width, 60 + 56 * len(lines)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((0, 0, width - 1, img.height - 1), radius=28, fill=(13, 17, 23, 235))
    for i, line in enumerate(lines):
        draw.text((40, 30 + 56 * i), line, font=font, fill=(230, 237, 243, 255))
    return img


def build_intro_from_template(template_path: str,
                              display_title: str,
                              duration: float = 4.0,
                              portrait_path: str | None = None,
                              width: int = 1080,
                              height: int = 1920,
                              code_snippet: str = ""):
    """
    Intro frame based on your provided template image.
    """

    base = set_duration_compat(ImageClip(template_path), duration)
    base = fit_to_canvas(base, size=(width, height), bg_color=(0, 0, 0))

    layers = [base]

    # Centered title box tuned for the middle of the frame
    title_box_w = 700
    title_box_h = 420
    title_box_x = (width - title_box_w) // 2
    title_box_y = (height - title_box_h) // 2

    title_bg = ColorClip(size=(title_box_w, title_box_h), color=(0, 0, 0))
    title_bg = set_duration_compat(title_bg, duration)
    title_bg = set_opacity_compat(title_bg, 0.14)
    title_bg = set_position_compat(title_bg, (title_box_x, title_box_y))
    layers.append(title_bg)

    title_img = render_dynamic_title_image(
        display_title,
        box_size=(title_box_w, title_box_h),
        max_font=104,
        min_font=34,
    )
    title_clip = ImageClip(np.array(title_img))
    title_clip = set_duration_compat(title_clip, duration)
    title_clip = set_position_compat(title_clip, (title_box_x, title_box_y))
    layers.append(title_clip)

    teaser = render_code_teaser(code_snippet) if os.getenv("TUTORIAL_INTRO_CODE", "1") != "0" else None
    if teaser is not None:
        teaser_clip = set_duration_compat(ImageClip(np.array(teaser)), duration)
        teaser_clip = set_position_compat(teaser_clip, ((width - teaser.width) // 2, int(height * 0.07)))
        layers.append(teaser_clip)

    if portrait_path and os.path.isfile(portrait_path):
        try:
            portrait = set_duration_compat(ImageClip(portrait_path), duration)
            portrait = fit_to_canvas(portrait, size=(1080, 1920), bg_color=(0, 0, 0))
            portrait = set_opacity_compat(portrait, 0.0)
            layers.append(portrait)
        except Exception:
            pass

    intro = CompositeVideoClip(layers, size=(width, height))
    intro = set_duration_compat(intro, duration)

    try:
        intro = intro.fadein(0.3).fadeout(0.3)
    except Exception:
        pass

    return intro


def build_outro_from_template(template_path: str,
                              duration: float = 5.5,
                              width: int = 1080,
                              height: int = 1920):
    """
    Outro frame based on your provided template image.
    """
    base = set_duration_compat(ImageClip(template_path), duration)
    base = fit_to_canvas(base, size=(width, height), bg_color=(0, 0, 0))

    layers = [base]

    # Centered URL plate
    link_box_w = 920
    link_box_h = 150
    link_box_x = (width - link_box_w) // 2
    link_box_y = (height - link_box_h) // 2

    link_bg = ColorClip(size=(link_box_w, link_box_h), color=(0, 0, 0))
    link_bg = set_duration_compat(link_bg, duration)
    link_bg = set_opacity_compat(link_bg, 0.42)
    link_bg = set_position_compat(link_bg, (link_box_x, link_box_y))
    layers.append(link_bg)

    link_img = render_centered_link_image(
        "youtube.com/@codingforfreedom_098",
        box_size=(link_box_w, link_box_h),
        max_font=62,
        min_font=24,
    )
    link_clip = ImageClip(np.array(link_img))
    link_clip = set_duration_compat(link_clip, duration)
    link_clip = set_position_compat(link_clip, (link_box_x, link_box_y))
    layers.append(link_clip)

    try:
        base = base.fadein(0.3).fadeout(0.3)
    except Exception:
        pass

    outro = CompositeVideoClip(layers, size=(width, height))
    outro = set_duration_compat(outro, duration)

    try:
        outro = outro.fadein(0.3).fadeout(0.3)
    except Exception:
        pass

    return outro
    
# =========================
# Main pipeline
# =========================

def _patch_moviepy_ffmpeg_parser():
    """Delegates to the version-safe wrapper installed at import time."""
    _install_safe_ffmpeg_parse_wrapper()


def _sanitize_video_for_moviepy(video_path: str, log=None) -> str:
    """
    Re-mux a video with ffmpeg to remove the 'Stream group / Track Reference'
    metadata block that breaks MoviePy's ffmpeg_parse_infos regex parser.

    ROOT CAUSE:
    Pexels and Pixabay videos encoded with recent Lavf versions embed a
    'Stream group #0:0[0x2]: Track Reference:' block in the MP4 container
    alongside a tmcd (timecode) data stream.  ffmpeg prints this block in
    its '-i' info output.  MoviePy's parser was written before Stream groups
    existed; it matches '^  Stream #N:M' lines but 'Stream group' appears
    first and returns None from re.search(), causing the crash.

    WHY THE FIRST SANITIZE ATTEMPT DOESN'T HELP:
    '-map 0:v:0 -map 0:a?' removes the tmcd *stream*, but the Stream group
    *metadata reference block* is written into the container header separately.
    ffmpeg still prints it in '-i' output even on the cleaned file.

    THE FIX — three flags that together eliminate the block:
      -map_metadata -1   strip ALL container-level metadata (kills the tref)
      -movflags +faststart  rewrites the moov atom cleanly without tref block
      -fflags +igndts    ignore DTS errors that sometimes appear with tref files
    These are stream-copy (no re-encode) so the operation completes in seconds.
    """
    import subprocess as _sp
    import os as _os

    if not _os.path.isfile(video_path):
        return video_path

    base, ext = _os.path.splitext(video_path)
    clean_path = base + "_clean" + ext

    # Always regenerate the _clean file — a cached version may have been produced
    # by the old sanitize command that still left the Stream group block intact.
    if _os.path.isfile(clean_path):
        try:
            _os.remove(clean_path)
            if log:
                log.debug("[SANITIZE] Removed stale clean file: %s", clean_path)
        except Exception:
            pass

    # Strategy 1: full metadata strip + faststart moov rewrite
    # This removes the tref (track reference) block from the container header.
    try:
        cmd = [
            "ffmpeg", "-y",
            "-fflags", "+igndts",       # tolerate DTS anomalies common in tref files
            "-i", video_path,
            "-map", "0:v:0",            # first video stream only
            "-map", "0:a?",             # audio if present
            "-c", "copy",               # stream-copy — no re-encode
            "-map_metadata", "-1",      # strip ALL container metadata (kills tref block)
            "-movflags", "+faststart",  # rewrite moov atom cleanly, no tref
            "-ignore_unknown",          # silently drop any unrecognised stream types
            clean_path,
        ]
        result = _sp.run(cmd, capture_output=True, timeout=180)
        if result.returncode == 0 and _os.path.isfile(clean_path) and _os.path.getsize(clean_path) > 0:
            # Verify the clean file no longer has the Stream group block
            if _video_has_stream_group_issue(clean_path):
                if log:
                    log.warning("[SANITIZE] Stream group still present after Strategy 1 — will try Strategy 2.")
                # Don't return yet — fall through to Strategy 2 re-encode
            else:
                if log:
                    log.info("[SANITIZE] Stripped Stream group/tref block → %s", clean_path)
                return clean_path
        else:
            if log:
                stderr_tail = (result.stderr or b"")[-600:].decode("utf-8", errors="replace")
                log.warning("[SANITIZE] Strategy 1 failed (exit %d): %s", result.returncode, stderr_tail)
    except FileNotFoundError:
        if log:
            log.warning("[SANITIZE] ffmpeg not found on PATH — cannot sanitize.")
        return video_path
    except Exception as _se:
        if log:
            log.warning("[SANITIZE] Strategy 1 exception: %s", _se)

    # Strategy 2: transcode to a fresh container (slow but guaranteed clean)
    try:
        cmd2 = [
            "ffmpeg", "-y",
            "-i", video_path,
            "-map", "0:v:0",
            "-map", "0:a?",
            "-c:v", "libx264",    # re-encode video — guarantees a clean container
            "-preset", "ultrafast",
            "-crf", "23",
            "-c:a", "aac",
            "-map_metadata", "-1",
            "-movflags", "+faststart",
            clean_path,
        ]
        result2 = _sp.run(cmd2, capture_output=True, timeout=600)
        if result2.returncode == 0 and _os.path.isfile(clean_path) and _os.path.getsize(clean_path) > 0:
            still_bad = _video_has_stream_group_issue(clean_path)
            if log:
                if still_bad:
                    log.warning("[SANITIZE] Stream group STILL present after re-encode — MoviePy may still fail.")
                else:
                    log.info("[SANITIZE] Re-encoded to clean container (no Stream group) → %s", clean_path)
            return clean_path
        else:
            if log:
                stderr_tail2 = (result2.stderr or b"")[-400:].decode("utf-8", errors="replace")
                log.warning("[SANITIZE] Strategy 2 also failed (exit %d): %s", result2.returncode, stderr_tail2)
    except Exception as _se2:
        if log:
            log.warning("[SANITIZE] Strategy 2 exception: %s", _se2)

    return video_path  # both strategies failed — caller handles fallback


def create_video_with_fetched_media(tutorial_topic: str,
                                    temp_dir: str = "tmp_assets",
                                    output_video: str = "final.mp4",
                                    background_music: str = None,
                                    master_volume: float = 2.0,
                                    music_volume: float = 0.1,
                                    voice_volume: float = 2.0) -> str:
    """
    Generate the script (Gemini) for tutorial_topic, create TTS audio for each chunk,
    fetch media, and assemble the final video.

    Intro/outro are driven by a fixed template image and the intro title is
    generated dynamically from tutorial_topic.
    """
    import logging
    import shutil
    import re
    import time

    logging.getLogger("moviepy").setLevel(logging.WARNING)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("create_video")

    os.makedirs(temp_dir, exist_ok=True)

    # -----------------------------
    # TEMPLATES AND BRANDING
    # -----------------------------
    # Replace these with your actual files. The template should be a clean version
    # of your design if you want the dynamic title to look perfect.   
    import random
   # List of available template image paths
    intro_outro_templates = [
    "coding_for_freedom_template.png",
    "coding_for_freedom_template_01.png",
    "coding_for_freedom_template_001.png",
   ]

     # Randomly select one image path from the list
    intro_outro_template_path = random.choice(intro_outro_templates)
    creator_portrait_path = "creator_photo.jpg"
    
    display_title = generate_display_title_with_gemini(tutorial_topic)
    log.info("DISPLAY TITLE: %s", display_title)

    # ── STEP 1: Generate practical code before its section-specific narration ──
    log.info("[PIPELINE] Generating practical code first so each displayed section can get matched narration...")
    _pre_practical = None
    _practical_code_for_script = ""
    try:
        _pre_practical = generate_practical_example(tutorial_topic, language="python")
        _practical_code_for_script = (_pre_practical.get("code") or "").strip()
        log.info("[PIPELINE] Practical code ready (%d lines).", len(_practical_code_for_script.splitlines()))
    except Exception as _pe:
        log.warning("[PIPELINE] Practical pre-generation failed; narrator will cover topic conceptually: %s", _pe)

    # ── STEP 2: Generate a topic-level opening ──
    # Exact code explanations are generated later against each rendered section.
    raw = generate_script(tutorial_topic, code_context=_practical_code_for_script)
    script = clean_script(raw)
    log.info("SCRIPT-CLEANED: %s", (script[:240] + "..." if script and len(script) > 240 else script))

    sentences = split_into_sentences(script)

    # Pack sentences into paragraphs of 2-3 sentences each
    paragraphs = []
    i = 0
    n = len(sentences)
    while i < n:
        remain = n - i
        if remain >= 3:
            pack = 3
        elif remain == 2:
            pack = 2
        else:
            if paragraphs:
                paragraphs[-1] = paragraphs[-1] + " " + sentences[i]
                i += 1
                continue
            pack = 1
        paragraph_text = " ".join(sentences[i:i + pack])
        paragraphs.append(paragraph_text)
        i += pack

    log.info("Built %d paragraphs from %d sentences.", len(paragraphs), len(sentences))

    # ── Wipe stale narration audio and the narration code panel ──────────────
    # aud_para_N.mp3 files from a prior run with more paragraphs can persist
    # and be picked up if the new run produces fewer — leading to a silent
    # mismatch where old narration plays over new visuals.
    # narration_code_panel.png must also be regenerated fresh every run.
    try:
        for fn in os.listdir(temp_dir):
            if fn.startswith("aud_para_") and fn.endswith(".mp3"):
                try:
                    os.remove(os.path.join(temp_dir, fn))
                    log.debug("[CLEANUP] Removed stale narration audio: %s", fn)
                except Exception:
                    pass
            if fn == "narration_code_panel.png":
                try:
                    os.remove(os.path.join(temp_dir, fn))
                    log.debug("[CLEANUP] Removed stale narration code panel.")
                except Exception:
                    pass
    except Exception:
        pass

    # Generate TTS audio for each paragraph
    audio_paths = []
    audio_durations = []
    for idx, para in enumerate(paragraphs):
        para_text = clean_tts_text(para)
        if not para_text:
            audio_paths.append(None)
            audio_durations.append(0.0)
            continue
        aud_fp = os.path.join(temp_dir, f"aud_para_{idx}.mp3")
        generate_voice_gtts_with_retry(para_text, aud_fp)
        audio_paths.append(aud_fp)
        audio_clip = AudioFileClip(aud_fp)
        try:
            if voice_volume != 1.0:
                if hasattr(audio_clip, "multiply_volume"):
                    audio_clip = audio_clip.multiply_volume(float(voice_volume))
                elif hasattr(audio_clip, "volumex"):
                    audio_clip = audio_clip.volumex(float(voice_volume))
        except Exception:
            pass
        dur = audio_clip.duration
        audio_clip.close()
        audio_durations.append(dur)
        log.info("AUDIO: paragraph %d duration %.2fs", idx, dur)

    intro_duration = 3.0
    outro_duration = 3.5
    total_duration = sum(audio_durations) + intro_duration + outro_duration
    log.info("Total narration duration ~ %.2fs", total_duration)

    images_needed = max(1, math.ceil(total_duration / 2.0))
    log.info("Will fetch %d images if images chosen (2s per image).", images_needed)

    media_topics = ["programming", "coding", "computer science", "computing", "technology"]
    media_topic = random.choice(media_topics)
    log.info("Fetching media for topic: %s", media_topic)

    media_temp_dir = os.path.join(temp_dir, "fetched_media")
    fetched = fetch_media_for_topic(media_topic, images_needed, prefer_video_prob=0.5, temp_dir=media_temp_dir)
    log.info("Fetched media result: %s", fetched)

    fps = 24
    clips = []

    # -----------------------------
    # INTRO CLIP
    # -----------------------------
    try:
        intro_clip = build_intro_from_template(
            template_path=intro_outro_template_path,
            display_title=display_title,
            duration=intro_duration,
            portrait_path=creator_portrait_path if os.path.isfile(creator_portrait_path) else None,
            code_snippet=_practical_code_for_script,
        )
        clips.append(intro_clip)
    except Exception as e:
        log.warning("Failed to build intro clip: %s", e)
        clips.append(set_duration_compat(ColorClip(size=(1080, 1920), color=(0, 0, 0)), intro_duration))

    # -----------------------------
    # BACKGROUND MASTER
    # -----------------------------
    if fetched["type"] == "video":
        bg_vid_path = fetched["path"]
        bg_clip = None

        # FAST PATH: one ffmpeg pass -> exactly 1080x1920 @ fps, looped to the
        # video length, clean container.  MoviePy then only decodes small,
        # correctly-sized frames and never has to crop/resize per frame.
        _ready_bg = _prepare_bg_video(bg_vid_path, total_duration, fps, log=log)
        if _ready_bg:
            bg_vid_path = _ready_bg

        # ── Pre-flight: detect and fix Stream group / tref issue BEFORE
        # calling VideoFileClip, so MoviePy's parser never sees the bad output.
        # Files already pre-sanitized at fetch time (ending in _clean.mp4) skip
        # this step.  Any newly-cached file that slipped through gets fixed here.
        if not _ready_bg and not bg_vid_path.endswith("_clean.mp4"):
            if _video_has_stream_group_issue(bg_vid_path):
                log.info("[VIDEO] Stream group / tref detected — sanitizing before load...")
                _presanitized = _sanitize_video_for_moviepy(bg_vid_path, log=log)
                if _presanitized != bg_vid_path and os.path.isfile(_presanitized):
                    bg_vid_path = _presanitized
                    log.info("[VIDEO] Using pre-sanitized path: %s", bg_vid_path)

        # Attempt 1: load the (possibly pre-sanitized) file
        try:
            bg_clip = VideoFileClip(bg_vid_path)
            log.info("[VIDEO] Loaded background video: %s", bg_vid_path)
        except Exception as _vfe1:
            log.warning("[VIDEO] Video load failed (%s) — trying full re-encode sanitize...", _vfe1)

        # Attempt 2: force re-encode to a clean container (Strategy 2).
        # Runs whenever Attempt 1 failed, regardless of whether the path is
        # already a _clean file — stream-copy may have failed but a full
        # re-encode with libx264 guarantees a fresh container with no tref block.
        if bg_clip is None:
            try:
                # Use the original downloaded path as source for the re-encode
                _orig_path = fetched["path"]
                _reenc_path = os.path.splitext(_orig_path)[0] + "_reenc.mp4"
                cmd_reenc = [
                    "ffmpeg", "-y",
                    "-i", _orig_path,
                    "-map", "0:v:0",
                    "-map", "0:a?",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-crf", "23",
                    "-c:a", "aac",
                    "-map_metadata", "-1",
                    "-movflags", "+faststart",
                    _reenc_path,
                ]
                import subprocess as _sp_re
                _r2 = _sp_re.run(cmd_reenc, capture_output=True, timeout=600)
                if _r2.returncode == 0 and os.path.isfile(_reenc_path) and os.path.getsize(_reenc_path) > 0:
                    bg_clip = VideoFileClip(_reenc_path)
                    log.info("[VIDEO] Loaded re-encoded video: %s", _reenc_path)
                else:
                    _tail = (_r2.stderr or b"")[-400:].decode("utf-8", errors="replace")
                    log.warning("[VIDEO] Re-encode failed (exit %d): %s", _r2.returncode, _tail)
            except Exception as _vfe2:
                log.warning("[VIDEO] Re-encode attempt failed (%s) — using solid colour.", _vfe2)

        # Attempt 3: solid colour fallback — pipeline always gets a valid bg_master
        if bg_clip is None:
            log.warning("[VIDEO] Using solid colour background (all video load attempts failed).")
            bg_master = set_duration_compat(
                ColorClip(size=(1080, 1920), color=(20, 20, 30)), total_duration
            )
            bg_master = set_fps_compat(bg_master, fps)
        else:
            w, h = bg_clip.size
            target_ratio = 9 / 16
            if h > 0 and (w / h) > target_ratio:
                new_w = h * target_ratio
                x1 = (w - new_w) / 2
                bg_clip = (bg_clip.crop(x1=x1, y1=0, x2=x1 + new_w, y2=h)
                           if hasattr(bg_clip, "crop")
                           else bg_clip.cropped(x1=x1, y1=0, x2=x1 + new_w, y2=h))
            try:
                bg_master = loop_video_compat(bg_clip, total_duration)
            except Exception as _loop_e:
                log.warning("[VIDEO] loop_video_compat failed (%s) — extending last frame.", _loop_e)
                bg_master = set_duration_compat(bg_clip, total_duration)
            bg_master = set_fps_compat(bg_master, fps)
            if int(getattr(bg_master, "w", 0) or bg_master.size[0]) != OUT_W:   # skip per-frame resize when already 1080 wide
                bg_master = resize_compat(bg_master, width=1080)
    else:
        image_paths = fetched.get("paths", [])
        if not image_paths:
            # All providers failed — the loop below will produce solid-colour clips
            log.warning("[BG-IMAGE] No images fetched — background will be solid colour.")
        elif len(image_paths) < images_needed:
            times = int(math.ceil(images_needed / max(1, len(image_paths))))
            image_paths = (image_paths * times)[:images_needed]
        else:
            image_paths = random.sample(image_paths, images_needed)

        def _make_solid_fallback_clip(duration=2.0):
            """Return a plain dark clip used when an image is unreadable."""
            return set_duration_compat(
                ColorClip(size=(1080, 1920), color=(20, 20, 30)), duration
            )

        image_clips = []
        skipped = 0
        for ip in image_paths:
            # Re-validate at use time — file could have been written incorrectly
            if not _validate_downloaded_image(ip):
                log.warning("[BG-IMAGE] Skipping corrupt/unreadable image: %s", ip)
                skipped += 1
                continue
            try:
                # Crop + resize ONCE with PIL (cached on disk) instead of on every frame.
                ic = ImageClip(_prepare_bg_image(ip))
                ic = set_duration_compat(ic, 2.0)
                if (int(ic.size[0]), int(ic.size[1])) != (OUT_W, OUT_H):   # safety net if prep fell back
                    ic = resize_compat(ic, new_size=(OUT_W, OUT_H))
                image_clips.append(ic)
            except Exception as _ic_e:
                log.warning("[BG-IMAGE] ImageClip failed for %s (%s) — using solid fallback",
                            ip, _ic_e)
                image_clips.append(_make_solid_fallback_clip())
                skipped += 1

        if skipped:
            log.info("[BG-IMAGE] %d/%d images were corrupt or unreadable and were replaced.",
                     skipped, len(image_paths))

        # If every downloaded image was corrupt, build a plain dark background
        if not image_clips:
            log.warning("[BG-IMAGE] No usable images at all — using solid colour background.")
            image_clips = [_make_solid_fallback_clip(duration=total_duration)]

        # All clips are 1080x1920 now, so the cheap "chain" method is enough
        # ("compose" builds a full CompositeVideoClip canvas for every frame).
        try:
            bg_master = concatenate_videoclips(image_clips, method="chain")
        except Exception:
            bg_master = concatenate_videoclips(image_clips, method="compose")
        if bg_master.duration < total_duration:
            last = image_clips[-1]
            extra_needed = total_duration - bg_master.duration
            last_ext = set_duration_compat(last, extra_needed)
            try:
                bg_master = concatenate_videoclips([bg_master, last_ext], method="chain")
            except Exception:
                bg_master = concatenate_videoclips([bg_master, last_ext], method="compose")
        bg_master = set_fps_compat(bg_master, fps)

    try:
        if int(getattr(bg_master, "w", 0) or bg_master.size[0]) != OUT_W:
            bg_master = resize_compat(bg_master, width=1080)
        bm_h = getattr(bg_master, "h", None) or bg_master.size[1]
        if int(bm_h) != 1920:
            canvas = set_duration_compat(ColorClip(size=(1080, 1920), color=(0, 0, 0)), bg_master.duration)
            bg_master = CompositeVideoClip( [canvas, set_position_compat(bg_master,                                        ("center","center"))], size=(1080, 1920))
    except Exception:
        pass

    # -----------------------------
    # NARRATION + OVERLAYS
    # -----------------------------
    # Keep a fallback attempt for the practical example. The opening narration
    # no longer shows code, because its paragraphs are not section-aligned.
    _pre_code_arr = None
    _pre_code_img_path = os.path.join(temp_dir, "narration_code_panel.png")
    try:
        if _pre_practical is None:
            log.info("[NARRATION-CODE] Re-attempting practical example generation...")
            _pre_practical = generate_practical_example(tutorial_topic, language="python")
        _pre_code_text = (_pre_practical.get("code") or "").strip()
        if _pre_code_text:
            # Use near-full frame width so the panel is easy to read on any screen.
            _narr_frame_w    = 1080       # TikTok vertical frame width
            _narr_margin     = 8          # tiny side margin
            _narr_code_max_w = _narr_frame_w - _narr_margin * 2          # 1064
            _narr_code_max_h = int(_narr_frame_w * 1.920 * 0.60)         # 60% of 1920 ≈ 1152 px
            # Auto-size font: aim for readable text on a phone screen
            _narr_line_count = max(1, _pre_code_text.count('\n') + 1)
            _narr_pref_fs    = min(MAX_CODE_FONT_SIZE,
                                   max(MIN_CODE_FONT_SIZE,
                                       int(_narr_code_max_h / (_narr_line_count * 1.30))))
            render_code_to_image(
                _pre_code_text,
                _pre_code_img_path,
                width=_narr_code_max_w,
                padding=22,
                max_w=_narr_code_max_w,
                max_h=_narr_code_max_h,
                base_font_size=_narr_pref_fs,
                bg_color=(16, 16, 24, 220),
                allow_wrap=True,
            )
            # Add a subtle gold border around the code panel
            try:
                from PIL import Image as _PILI2, ImageDraw as _PILID2
                import numpy as _np_pre
                _cimg = _PILI2.open(_pre_code_img_path).convert("RGBA")
                _cw, _ch = _cimg.size
                _m = 14
                _panel = _PILI2.new("RGBA", (_cw + _m * 2, _ch + _m * 2), (0, 0, 0, 0))
                _pd = _PILID2.Draw(_panel)
                try:
                    _pd.rounded_rectangle([0, 0, _cw + _m*2 - 1, _ch + _m*2 - 1], radius=24, fill=(255, 215, 0, 255))
                except Exception:
                    _pd.rectangle([0, 0, _cw + _m*2 - 1, _ch + _m*2 - 1], fill=(255, 215, 0, 255))
                _panel.paste(_cimg, (_m, _m), _cimg)
                # FIX 4: Resize panel to exactly target width so centering
                # math is always exact regardless of rendered text width.
                _target_pw = _narr_code_max_w + _m * 2
                if _panel.size[0] != _target_pw:
                    try:
                        _rfilter_n = _PILI2.Resampling.LANCZOS
                    except AttributeError:
                        _rfilter_n = _PILI2.LANCZOS
                    _pnh = int(_panel.size[1] * _target_pw / max(1, _panel.size[0]))
                    _panel = _panel.resize((_target_pw, _pnh), _rfilter_n)
                _panel.save(_pre_code_img_path)
                _pre_code_arr = _np_pre.asarray(
                    _PILI2.open(_pre_code_img_path).convert("RGBA")
                ).astype(_np_pre.uint8)
            except Exception as _border_e:
                log.debug("[NARRATION-CODE] Border pass failed: %s", _border_e)
                try:
                    import numpy as _np_pre2
                    from PIL import Image as _PILI3
                    _pre_code_arr = _np_pre2.asarray(
                        _PILI3.open(_pre_code_img_path).convert("RGBA")
                    ).astype(_np_pre2.uint8)
                except Exception:
                    _pre_code_arr = None
            log.info("[NARRATION-CODE] Code panel ready: %s", _pre_code_img_path)
        else:
            log.info("[NARRATION-CODE] No code from practical example; no code overlay on narration.")
    except Exception as _pre_e:
        log.warning("[NARRATION-CODE] Pre-generation failed (no code overlay on narration): %s", _pre_e)
        _pre_practical = None
        _pre_code_arr = None

    current_time = intro_duration
    for idx, para in enumerate(paragraphs):
        para_text = clean_tts_text(para)
        aud_fp = audio_paths[idx] if idx < len(audio_paths) else None
        aud_dur = audio_durations[idx] if idx < len(audio_durations) else 0.0
        if not aud_fp or aud_dur <= 0.01:
            continue

        start_t = current_time
        end_t = current_time + aud_dur
        if end_t > getattr(bg_master, "duration", 0.0):
            start_t = max(0, getattr(bg_master, "duration", 0.0) - aud_dur)
            end_t = start_t + aud_dur

        try:
            bg_segment = subclip_compat(bg_master, start_t, end_t)
        except Exception:
            bg_segment = subclip_compat(bg_master, max(0, getattr(bg_master, "duration", 0.0) - aud_dur), getattr(bg_master, "duration", 0.0))

        try:
            frame = bg_master.get_frame(min(max(0.0, start_t + aud_dur / 3.0), max(0.0, bg_master.duration - 0.01)))
            arr = np.array(frame).astype(np.float32)
            if arr.ndim == 3 and arr.shape[2] >= 3:
                r_avg = float(np.mean(arr[:, :, 0]))
                g_avg = float(np.mean(arr[:, :, 1]))
                b_avg = float(np.mean(arr[:, :, 2]))
                box_color = (int(r_avg), int(g_avg), int(b_avg), 180)
                luma = 0.2126 * r_avg + 0.7152 * g_avg + 0.0722 * b_avg
                base_text_color = (255, 255, 255) if luma < 140 else (0, 0, 0)
                highlight_color = (255, 215, 0) if luma < 140 else (0, 120, 215)
            else:
                box_color = (0, 0, 0, 180)
                base_text_color = (255, 255, 255)
                highlight_color = (255, 215, 0)
        except Exception:
            box_color = (0, 0, 0, 180)
            base_text_color = (255, 255, 255)
            highlight_color = (255, 215, 0)

        words = re.findall(r"\S+", para_text)
        num_words = max(1, len(words))
        word_dur = aud_dur / num_words

        seg_w = int(bg_segment.w) if hasattr(bg_segment, "w") else 1080
        seg_h = int(bg_segment.h) if hasattr(bg_segment, "h") else 1920
        desired_box_width = min(int(seg_w * 0.98), seg_w - 32)
        box_padding = 28
        bottom_margin = 100
        font_size_for_overlay = 75

        try:
            bg_segment = set_duration_compat(bg_segment, aud_dur)
        except Exception:
            pass

        word_clips = []
        _ov_xy = None
        phrases = short_phrases(words)
        for w_idx in range(len(phrases)):
            try:
                ov = create_paragraph_overlay_fullframe(
                    paragraph=phrases[w_idx][0],
                    highlight_word_index=phrases[w_idx][1],
                    min_lines=2,
                    width=seg_w,
                    height=seg_h,
                    box_width=desired_box_width,
                    box_padding=box_padding,
                    fontsize=font_size_for_overlay,
                    base_text_color=base_text_color,
                    highlight_color=highlight_color,
                    box_color=box_color,
                    bottom_margin=int(seg_h * 0.25),      # above the app's own buttons and caption
                    crop_to_box=True,
                )
                if _ov_xy is None:
                    _ov_xy = getattr(ov, "box_xy", None)
                ov = set_duration_compat(ov, word_dur)
                try:
                    ov = ov.set_start(0)
                except Exception:
                    pass
                word_clips.append(ov)
            except Exception as e:
                log.warning("failed to build overlay for paragraph %d word %d: %s", idx, w_idx, e)
                try:
                    ov = create_paragraph_overlay_fullframe(
                        paragraph=para_text,
                        highlight_word_index=-1,
                        width=seg_w,
                        height=seg_h,
                        box_width=desired_box_width,
                        box_padding=box_padding,
                        fontsize=font_size_for_overlay,
                        base_text_color=base_text_color,
                        highlight_color=highlight_color,
                        box_color=box_color,
                        bottom_margin=bottom_margin,
                        crop_to_box=True,
                    )
                    _ov_xy = getattr(ov, "box_xy", None)
                    ov = set_duration_compat(ov, aud_dur)
                    try:
                        ov = ov.set_start(0)
                    except Exception:
                        pass
                    word_clips = [ov]
                    break
                except Exception:
                    word_clips = []
                    break

        if len(word_clips) == 0:
            overlay_seq = None
        elif len(word_clips) == 1:
            overlay_seq = word_clips[0]
            try:
                overlay_seq = set_duration_compat(overlay_seq, aud_dur)
            except Exception:
                pass
            try:
                overlay_seq = overlay_seq.set_start(0)
            except Exception:
                pass
        else:
            try:
                overlay_seq = concatenate_videoclips(word_clips, method="chain")   # same-size clips -> cheap path
            except Exception:
                overlay_seq = concatenate_videoclips(word_clips, method="compose")
            try:
                overlay_seq = set_duration_compat(overlay_seq, aud_dur)
            except Exception:
                pass
            try:
                overlay_seq = overlay_seq.set_start(0)
            except Exception:
                pass

        # Overlays are now box-sized: place them where the full-frame version drew the box.
        if overlay_seq is not None and _ov_xy is not None:
            overlay_seq = set_position_compat(overlay_seq, _ov_xy)

        # The opening narration is topic-level only. Code appears later with
        # the section-specific narration generated for each exact code chunk.
        try:
            _seg_w = int(bg_segment.w) if hasattr(bg_segment, "w") else 1080
            _seg_h = int(bg_segment.h) if hasattr(bg_segment, "h") else 1920

            _elements = [bg_segment]

            if overlay_seq is not None:
                _elements.append(overlay_seq)

            composite = CompositeVideoClip(_elements, size=(_seg_w, _seg_h))
            composite = set_duration_compat(composite, aud_dur)
        except Exception:
            composite = bg_segment

        audio_clip = AudioFileClip(aud_fp)
        try:
            if voice_volume != 1.0:
                if hasattr(audio_clip, "multiply_volume"):
                    audio_clip = audio_clip.multiply_volume(float(voice_volume))
                elif hasattr(audio_clip, "volumex"):
                    audio_clip = audio_clip.volumex(float(voice_volume))
        except Exception:
            pass
        composite = set_audio_compat(composite, audio_clip)
        try:
            composite = composite.fadein(0.2).fadeout(0.2)
        except Exception:
            pass

        clips.append(composite)
        current_time += aud_dur

    # -----------------------------
    # PRACTICAL SECTION
    # FIX 5: Reuse the practical example already generated for the narration
    # code overlay (FIX 4). If that failed for some reason, generate fresh.
    # -----------------------------
    try:
        log.info("Generating practical section clips...")
        practical = _pre_practical if _pre_practical is not None else generate_practical_example(tutorial_topic, language="python")
        code_text = practical.get("code", "").strip()
        explanations = practical.get("explanations", [])
        if code_text and explanations:
            log.info("Code extracted, rendering practical section...")
            p_temp = os.path.join(temp_dir, "practical")
            # Use rmtree + recreate for a guaranteed clean slate — file-by-file
            # deletion fails silently on Windows when files are still locked by
            # a previous MoviePy render thread, leaving stale assets that cause
            # narrator/code mismatches on the next run.
            try:
                if os.path.isdir(p_temp):
                    shutil.rmtree(p_temp, ignore_errors=False)
                    log.debug("[CLEANUP] Wiped stale practical temp folder: %s", p_temp)
            except Exception as _rm_e:
                # rmtree failed (e.g. locked files on Windows) — fall back to
                # item-by-item deletion and log each failure so we can diagnose.
                log.warning("[CLEANUP] rmtree failed (%s); falling back to per-file delete.", _rm_e)
                try:
                    for fn in os.listdir(p_temp):
                        fp = os.path.join(p_temp, fn)
                        try:
                            if os.path.isfile(fp) or os.path.islink(fp):
                                os.unlink(fp)
                            elif os.path.isdir(fp):
                                shutil.rmtree(fp, ignore_errors=True)
                        except Exception as _fe:
                            log.warning("[CLEANUP] Could not remove %s: %s", fp, _fe)
                except Exception:
                    pass
            try:
                os.makedirs(p_temp, exist_ok=True)
            except Exception as e:
                log.warning("Could not create practical temp folder %s: %s", p_temp, e)

            bg_dur = getattr(bg_master, "duration", 0.0)
            base_sample_t = min(max(0.0, current_time - 0.5), max(0.0, bg_dur - 1.0))
            practical_clips = create_practical_section_clips(
                code_text,
                explanations,
                bg_master,
                p_temp,
                base_sample_t,
                width=1080,
                height=1920,
                language="python",
                voice_volume=voice_volume,
                music_volume=music_volume,
                visual_narration=practical.get("visual_narration"),
                prebuilt_sections=practical.get("sections"),
            )

            normalized_practical = []
            for pc_idx, pc in enumerate(practical_clips):
                try:
                    dur_pc = getattr(pc, "duration", None) or pc.duration
                    try:
                        pc = safe_resize_width(pc, width=1080)
                    except Exception:
                        pass
                    canvas = set_duration_compat(ColorClip(size=(1080, 1920), color=(0, 0, 0)),                                 dur_pc)
                    pc_centered = CompositeVideoClip([canvas, set_position_compat(pc, ("center",                                     "center"))], size=(1080, 1920))
                    pc_centered = set_duration_compat(pc_centered, dur_pc)
                    normalized_practical.append(pc_centered)
                    log.info("Normalized practical clip %d -> 1080x1920 dur %.2fs", pc_idx, dur_pc)
                except Exception as e:
                    log.warning("Failed to normalize practical clip %d: %s", pc_idx, e)
                    normalized_practical.append(pc)

            for pc in normalized_practical:
                clips.append(pc)

            practical_total = 0.0
            for i in range(len(explanations)):
                aud_path = os.path.join(p_temp, f"practical_aud_{i}.mp3")
                try:
                    if os.path.isfile(aud_path):
                        practical_total += AudioFileClip(aud_path).duration
                except Exception:
                    pass
            current_time += practical_total
            log.info("Appended %d practical clips (%.1fs).", len(normalized_practical), practical_total)
        else:
            log.info("No practical example produced by Gemini.")
    except Exception as e:
        log.warning("Practical section generation failed: %s", e)

        # -----------------------------
    # OPTIONAL PDF BLOCK (kept intact)
    # -----------------------------
    try:
        log.info("[PDF] PDF block start: attempting to import tutorial_pdf helper...")
        try:
            from tutorial_pdf import generate_pdf_for_tutorial, export_pdf_pages_to_pngs, cleanup_generated_resources, cleanup_matching_prefix_folders
            log.info("[PDF] Imported tutorial_pdf via regular import.")
        except Exception as imp_e:
            log.warning("[PDF] tutorial_pdf helper not available: %s", imp_e)
            generate_pdf_for_tutorial = None
            export_pdf_pages_to_pngs = None
            cleanup_generated_resources = None
            cleanup_matching_prefix_folders = None

        if generate_pdf_for_tutorial and export_pdf_pages_to_pngs:
            try:
                project_root = os.getcwd()
                # Truncate to 50 chars: Windows MAX_PATH is 260; the base
                # project path (~70 chars) + slug + '_pages' suffix would
                # overflow for long prompts → WinError 123 at os.makedirs.
                slug = (
                    (re.sub(r'[^a-z0-9]+', '_', tutorial_topic.lower()).strip('_'))
                    or "tutorial"
)[:50].rstrip('_')
                pdf_filename = f"{slug}.pdf"
                pdf_path = os.path.join(project_root, pdf_filename)

                code_image_dir = locals().get('p_temp', os.path.join(temp_dir, "practical"))
                if not os.path.isdir(code_image_dir):
                    os.makedirs(code_image_dir, exist_ok=True)

                # --- SAFETY: ensure images exist BEFORE generating PDF ---
                try:
                    img_files = [
                        fn for fn in sorted(os.listdir(code_image_dir))
                        if fn.lower().endswith((".png", ".jpg", ".jpeg", ".svg"))
                    ]
                    if not img_files:
                        log.warning("[PDF] No code images found in %s — PDF may miss practical sections!", code_image_dir)
                    else:
                        log.info("[PDF] Found %d code images in %s; all will be kept for PDF insertion.", len(img_files), code_image_dir)
                except Exception as e:
                    log.debug("Could not inspect code_image_dir %s: %s", code_image_dir, e)

                # --- PREPARE PNG EXPORT DIR ---
                _slug50 = slug[:50].rstrip('_')  # safety cap for MAX_PATH
                png_out_dir = os.path.join(project_root, f"{_slug50}_pages")
                if os.path.isdir(png_out_dir):
                    try:
                        shutil.rmtree(png_out_dir)
                    except Exception as e:
                        log.warning("Could not clear previous PDF pages folder %s: %s", png_out_dir, e)
                os.makedirs(png_out_dir, exist_ok=True)

                # --- GENERATE PDF (NO CLEANUP YET) ---
                log.info("[PDF] Generating PDF at: %s using code images in: %s", pdf_path, code_image_dir)

                openai_key = os.environ.get("OPENAI_API_KEY")
                pdf_explanations = locals().get('explanations', None)
                if not isinstance(pdf_explanations, list) or pdf_explanations is None:
                    pdf_explanations = paragraphs

                # Exact code of every displayed section, so the carousel can redraw it cleanly.
                _pdf_code_sections = None
                try:
                    _prac = locals().get("practical") or {}
                    _pdf_code_sections = [str(sec.get("code") or "") for sec in (_prac.get("sections") or [])] or None
                except Exception:
                    _pdf_code_sections = None

                _pdf_ret = generate_pdf_for_tutorial(
                    topic=tutorial_topic,
                    out_pdf=pdf_path,
                    code_image_dir=code_image_dir,
                    explanations=pdf_explanations,
                    cover_image=None,
                    include_practice_card=True,
                    openai_prompt=None,
                    openai_api_key=openai_key,
                    openai_model="gpt-4o-mini",
                    code_sections=_pdf_code_sections,
                    page_size=(1080, 1350),
                    fonts={"title": "DejaVuSans-Bold.ttf", "body": "DejaVuSans.ttf", "mono": "DejaVuSansMono.ttf"},
                    remove_old_images=False,     # keep images available for PDF insertion
                    clear_code_image_dir=False,   # never wipe before build
                    delete_assets_after=False     # cleanup happens after export
                )

                # ── Resolve the actual PDF path ───────────────────────────────
                # generate_pdf_for_tutorial may save the file to a 'PDFS/' subdir
                # instead of project_root. Detect the real location so the export
                # step doesn't fail with FileNotFoundError.
                _actual_pdf_path = pdf_path   # default: where we asked it to save
                if isinstance(_pdf_ret, str) and os.path.isfile(_pdf_ret):
                    # Function returned the real saved path
                    _actual_pdf_path = _pdf_ret
                elif not os.path.isfile(_actual_pdf_path):
                    # Search common alternative locations
                    _search_dirs = [
                        os.path.join(project_root, "PDFS"),
                        os.path.join(project_root, "pdfs"),
                        os.path.join(project_root, "output"),
                        project_root,
                    ]
                    for _sd in _search_dirs:
                        _candidate = os.path.join(_sd, pdf_filename)
                        if os.path.isfile(_candidate):
                            _actual_pdf_path = _candidate
                            log.info("[PDF] Found actual PDF at: %s", _actual_pdf_path)
                            break
                    else:
                        log.warning("[PDF] Could not locate saved PDF — tried %s", _search_dirs)

                log.info("[PDF] Created: %s", _actual_pdf_path)

                # --- EXPORT PNGs ---
                if os.path.isfile(_actual_pdf_path):
                    try:
                        exported = export_pdf_pages_to_pngs(
                            _actual_pdf_path,
                            out_dir=png_out_dir,
                            target_size=(1080, 1350),
                            dpi=200,
                        )
                        log.info("[PDF] Exported %d pages into: %s", len(exported), png_out_dir)
                    except Exception as e:
                        log.warning("[PDF] Failed to export PDF pages to PNGs: %s", e)
                else:
                    log.warning("[PDF] Skipping PNG export — PDF file not found at %s", _actual_pdf_path)

                # --- FINAL CLEANUP ---
                try:
                    cleanup_targets = [
                        code_image_dir,
                        png_out_dir,
                    ]
                    cleanup_generated_resources(cleanup_targets)

                    # Remove the long backup folder created by older runs, if any
                    if cleanup_matching_prefix_folders:
                        cleanup_matching_prefix_folders(project_root, f"{slug}_old_images_backup_")

                except Exception as e:
                    log.debug("[PDF] Final cleanup skipped or failed: %s", e)

            except Exception as e:
                log.warning("[PDF] Error while generating/exporting PDF: %s", e)

        else:
            log.info("[PDF] tutorial_pdf helper not available; skipping PDF generation.")

    except Exception as e:
        log.warning("[PDF] Unexpected error while generating/exporting PDF: %s", e)
        
    # -----------------------------
    # OUTRO CLIP
    # -----------------------------
    try:
        outro_clip = build_outro_from_template(
            template_path=intro_outro_template_path,
            duration=outro_duration,
        )
        clips.append(outro_clip)
    except Exception as e:
        log.warning("Failed to build outro clip: %s", e)
        clips.append(set_duration_compat(ColorClip(size=(1080, 1920), color=(0, 0, 0)),                                 outro_duration))

    # -----------------------------
    # ASSEMBLE + NORMALIZE CLIPS
    # -----------------------------
    log.info("ASSEMBLE: Combining %d clips into final video...", len(clips))

    normalized_clips = []
    for idx, c in enumerate(clips):
        try:
            dur_c = getattr(c, "duration", None) or c.duration
            try:
                c = safe_resize_width(c, width=1080)
            except Exception:
                pass
            try:
                h_c = getattr(c, "h", None) or c.size[1]
                if int(h_c) != 1920:
                    canvas = set_duration_compat(ColorClip(size=(1080, 1920), color=(0, 0, 0)),                                 dur_c)
                    c = CompositeVideoClip([canvas, set_position_compat(c, ("center", "center"))],
                                           size=(1080, 1920))
                    c = set_duration_compat(c, dur_c)
            except Exception:
                pass
            normalized_clips.append(c)
            log.info("NORMALIZE: clip %d normalized -> size 1080x1920 dur %.2fs", idx, dur_c)
        except Exception as e:
            log.warning("NORMALIZE: Warning normalizing clip %d: %s", idx, e)
            normalized_clips.append(c)

    # Every clip was normalised to 1080x1920 above, so the cheap "chain" method
    # applies; "compose" would build a full-frame canvas for every output frame.
    try:
        final = concatenate_videoclips(normalized_clips, method="chain")
    except Exception as _chain_e:
        log.warning("chain concat failed (%s) - falling back to compose.", _chain_e)
        final = concatenate_videoclips(normalized_clips, method="compose")

    if background_music and os.path.isfile(background_music):
        try:
            bg = AudioFileClip(background_music)
            try:
                if music_volume != 1.0:
                    if hasattr(bg, "multiply_volume"):
                        bg = bg.multiply_volume(float(music_volume))
                    elif hasattr(bg, "volumex"):
                        bg = bg.volumex(float(music_volume))
            except Exception:
                pass

            if bg.duration < final.duration:
                from moviepy.audio.AudioClip import concatenate_audioclips
                n_loops = int(final.duration // bg.duration) + 1
                bg = concatenate_audioclips([bg] * n_loops).subclip(0, final.duration)
            else:
                bg = bg.subclip(0, final.duration)
            from moviepy.audio.AudioClip import CompositeAudioClip
            voice_audio = final.audio
            try:
                composite = CompositeAudioClip([voice_audio, bg])
                if master_volume != 1.0:
                    if hasattr(composite, "multiply_volume"):
                        composite = composite.multiply_volume(float(master_volume))
                    elif hasattr(composite, "volumex"):
                        composite = composite.volumex(float(master_volume))
                final = set_audio_compat(final, composite)
            except Exception as e:
                log.warning("Failed to mix background music and voice: %s", e)
        except Exception as e:
            log.warning("Background music could not be added: %s", e)
    else:
        try:
            if master_volume != 1.0 and hasattr(final, "audio") and final.audio is not None:
                if hasattr(final.audio, "multiply_volume"):
                    new_audio = final.audio.multiply_volume(float(master_volume))
                elif hasattr(final.audio, "volumex"):
                    new_audio = final.audio.volumex(float(master_volume))
                final = set_audio_compat(final, new_audio)
        except Exception:
            pass

    def _wrap_pos_callable(clip):
        try:
            if hasattr(clip, "pos"):
                try:
                    curp = getattr(clip, "pos")
                    if curp is not None and not callable(curp):
                        p = curp
                        try:
                            setattr(clip, "pos", (lambda _t, _p=p: _p))
                        except Exception:
                            try:
                                clip.pos = (lambda _t, _p=p: _p)
                            except Exception:
                                pass
                except Exception:
                    pass

            for attr in ("clips", "subclips", "children", "inner_clips", "iter_clips"):
                try:
                    coll = getattr(clip, attr, None)
                    if coll:
                        try:
                            for c in list(coll):
                                _wrap_pos_callable(c)
                        except Exception:
                            try:
                                for c in coll:
                                    _wrap_pos_callable(c)
                            except Exception:
                                pass
                except Exception:
                    pass

            try:
                child = getattr(clip, "clip", None)
                if child is not None:
                    _wrap_pos_callable(child)
            except Exception:
                pass
            try:
                mask = getattr(clip, "mask", None)
                if mask is not None:
                    _wrap_pos_callable(mask)
            except Exception:
                pass
        except Exception:
            pass

    try:
        _wrap_pos_callable(final)
    except Exception:
        pass

    final.write_videofile(
        output_video,
        fps=fps,
        codec="libx264",
        audio_codec="aac",
        preset=RENDER_PRESET,                         # MoviePy default is "medium" (much slower)
        threads=max(2, (os.cpu_count() or 4)),        # was hard-coded to 4
        ffmpeg_params=["-crf", RENDER_CRF, "-pix_fmt", "yuv420p", "-movflags", "+faststart"],
    )
    cleanup_attached_audio_from_clip(final)
    log.info("DONE: Video saved to %s", output_video)

    return output_video

def append_prompt_history(prompts_json_path: str, entry: dict) -> None:
    """
    Append one prompt record to a JSON list stored in prompts_json_path.
    Creates the file if it does not exist.
    """
    path = Path(prompts_json_path)

    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                data = []
        except Exception:
            data = []
    else:
        data = []

    data.append(entry)

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    tmp_path.replace(path)

# =========================
# Wrapper + CLI
# =========================

def create_video_random_topic(temp_dir: str = "tmp_assets",
                              output_video: str = "final.mp4",
                              background_music: str = None,
                              tutorial_topic: str | None = None,
                              prompts_json_path: str = "pro_prompts.json") -> str:
    if tutorial_topic is None:
        tutorial_topic = "What is typecasting in python and what are their examples and use cases?"
    print(f"[TUTORIAL TOPIC] Using tutorial topic: {tutorial_topic!r}")
    append_prompt_history(prompts_json_path, {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "tutorial_topic": tutorial_topic,
        "temp_dir": temp_dir,
        "output_video": output_video,
        "background_music": background_music,
        "function": "create_video_random_topic",
    })

    return create_video_with_fetched_media(
        tutorial_topic,
        temp_dir=temp_dir,
        output_video=output_video,
        background_music=background_music,
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        prog="advanced_tutorial.py",
        description="Generate a tutorial video (and optional PDF) for a given topic."
    )
    parser.add_argument(
        "topic",
        nargs="?",
        default=None,
        help="(optional) Tutorial topic text. If omitted the default topic will be used."
    )
    parser.add_argument(
        "-o", "--output",
        default="tiktok_tutorial.mp4",
        help="Output video filename (default: tiktok_tutorial.mp4)."
    )
    parser.add_argument(
        "-t", "--temp-dir",
        default="assets",
        help="Temporary/assets directory to use (default: assets)."
    )
    parser.add_argument(
        "-m", "--music",
        default=None,
        help="Path to background music file (optional)."
    )
    parser.add_argument(
        "--caption-file",
        default=None,
        help="Use this text file as the caption/description instead of asking Gemini for one."
    )
    parser.add_argument(
        "--meta-file",
        default=None,
        help="JSON with the YouTube title/description/tags; written next to the video as a sidecar .json."
    )
    parser.add_argument(
        "--no-pdf",
        action="store_true",
        help="If provided, skip generating the PDF (if your pipeline includes that)."
    )

    args = parser.parse_args()

    if args.no_pdf:
        os.environ["GENERATE_PDF"] = "0"

    output = create_video_random_topic(
        temp_dir=args.temp_dir,
        output_video=args.output,
        background_music=args.music,
        tutorial_topic=args.topic,
    )

    print(f"[DONE] Video ready: {output}")

    # ------------------------------------------------------------------
    # Caption export
    # Mirrors the default topic inside create_video_random_topic so the
    # caption always matches the video that was just produced.
    # ------------------------------------------------------------------
    _DEFAULT_TOPIC = "What is typecasting in python and what are their examples and use cases?"
    effective_topic = args.topic or _DEFAULT_TOPIC

    # YouTube metadata sidecar (<video>.json): the uploader prefers it over its generic defaults.
    if args.meta_file:
        try:
            _meta = json.loads(Path(args.meta_file).read_text(encoding="utf-8"))
            _sidecar = Path(output).resolve().with_suffix(".json")
            _sidecar.write_text(json.dumps(_meta, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"[META] YouTube metadata saved to {str(_sidecar)!r}")
        except Exception as _meta_err:
            print(f"[WARN] Could not write the YouTube metadata sidecar: {_meta_err!r}")

    _prepared_caption = ""
    if args.caption_file:
        try:
            _prepared_caption = Path(args.caption_file).read_text(encoding="utf-8").strip()
        except Exception as _cf_err:
            print(f"[WARN] Could not read --caption-file: {_cf_err!r}; falling back to Gemini caption.")

    if (generate_share_caption_gemini is not None or _prepared_caption) and save_caption_record is not None:
        try:
            if _prepared_caption:
                print("[CAPTION] Using the prepared caption (title + description + hashtags).")
                caption_text, caption_model = _prepared_caption, "prepared"
            else:
                print("[CAPTION] Generating social-media caption via Gemini ...")
                caption_text, caption_model = generate_share_caption_gemini(
                    topic=effective_topic,
                    explanations=[],   # topic alone gives sufficient prompt context
                )

            # Save as a .txt file alongside the video (same stem)
            video_path   = Path(output).resolve()
            caption_path = video_path.with_suffix(".txt")
            caption_path.write_text(caption_text, encoding="utf-8")
            print(f"[CAPTION] Saved to {str(caption_path)!r}")

            # Append structured record to captions.json in same folder
            captions_json = str(video_path.parent / "captions.json")
            save_caption_record(captions_json, {
                "topic":        effective_topic,
                "video_name":   video_path.name,
                "created_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "caption":      caption_text,
                "model":        caption_model,
            })
            print(f"[CAPTION] Record appended to {captions_json!r}")
            print(f"[CAPTION] Preview:")
            print("-" * 60)
            print(caption_text)
            print("-" * 60)

        except Exception as _cap_err:
            print(f"[WARN] Caption generation failed: {_cap_err!r}. Skipping caption file.")
    else:
        print("[WARN] tutorial_pdf not available - caption generation skipped.")

    print("Finished:", output)