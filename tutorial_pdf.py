"""
Creates a professional tutorial PDF from:
 - a topic (title)
 - a set of explanation paragraphs
 - a directory that contains code image files (practical_code_*.png)
 - an optional cover image
 - an optional OpenAI prompt integration to produce a practice question
 - an optional Gemini integration to produce a professional share caption

Enhancements:
 - Optionally clear code image folder at start (conservative image-only delete)
 - Improved, proportional fonts and layout for title/explanation/practical pages
 - Robust Pillow text-measure helpers to avoid attribute errors across versions
 - Compatible OpenAI usage attempts (tries several invocation styles) with model fallback on quota
 - Export pages -> PNGs for LinkedIn carousel
 - TikTok-friendly 9:16 PDF page size default (1080x1920)
 - Optional cleanup to delete the asset folder after the PDF is generated
 - Optional cleanup to delete exported resource folders after successful PNG export
 - Gemini-based caption generation stored in captions.json
"""
from __future__ import annotations

import json
import keyword
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.colors import Color, black, white
from reportlab.pdfgen import canvas

# Optional OpenAI import - only used if user supplies API key
try:
    import openai
except Exception:
    openai = None

# Optional Gemini import - only used for social caption generation
try:
    from google import genai
except Exception:
    genai = None

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


# --- Helpers ---

def slugify(text: str) -> str:
    """Simple slugify for file names."""
    s = re.sub(r"[^\w\s-]", "", text).strip().lower()
    s = re.sub(r"[-\s]+", "_", s)
    # Cap at 50 chars: Windows MAX_PATH is 260; a base path of ~70 chars
    # + '_pages' suffix + '.pdf' extension leaves only ~184 chars for the
    # slug — but long prompts can fill all 200, pushing the total past 260
    # and triggering WinError 123. 50 chars keeps every derived path safe.
    return s[:50]


def derive_topic_from_prompt(prompt: str) -> str:
    """
    Derive a short topic string from a longer prompt.
    Heuristic: use explicit 'topic:' / 'title:' lines if present, otherwise first 6-10 words.
    """
    if not prompt:
        return "Tutorial"
    m = re.search(r"(?:topic|title)\s*[:\-]\s*(.+)", prompt, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip().strip('"').strip("'")[:120]
    first_sentence = re.split(r"[\.!\?\n]", prompt.strip())[0]
    words = first_sentence.split()
    if len(words) <= 2:
        return (prompt.strip().splitlines()[0])[:120]
    return " ".join(words[:8]).strip()[:120]


def _pil_fit_image(path_or_img, max_w, max_h, bg=(0, 0, 0, 0)):
    """Open image path or use PIL.Image and scale it to fit inside (max_w,max_h) preserving aspect ratio."""
    try:
        if isinstance(path_or_img, Image.Image):
            img = path_or_img
        else:
            img = Image.open(path_or_img)
        img = img.convert("RGBA")
        w, h = img.size
        scale = min(max_w / max(1, w), max_h / max(1, h), 1.0)
        new_size = (max(1, int(w * scale)), max(1, int(h * scale)))
        img = img.resize(new_size, Image.LANCZOS)
        canvas_img = Image.new("RGBA", (int(max_w), int(max_h)), bg)
        paste_x = (int(max_w) - img.size[0]) // 2
        paste_y = (int(max_h) - img.size[1]) // 2
        canvas_img.paste(img, (paste_x, paste_y), img)
        return canvas_img
    except Exception as e:
        logger.debug("pil_fit_image failed for %s: %s", getattr(path_or_img, "name", str(path_or_img)), e)
        raise


def _text_size(text: str, font: ImageFont.ImageFont, draw: Optional[ImageDraw.ImageDraw] = None) -> tuple[int, int]:
    """
    Cross-version text measurement. Prefer textbbox, fall back to textsize or font.getbbox/getsize.
    Returns (w,h).
    """
    try:
        if draw is None:
            draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
        try:
            bbox = draw.textbbox((0, 0), text, font=font)
            return (int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1]))
        except Exception:
            try:
                return draw.textsize(text, font=font)
            except Exception:
                pass
        try:
            if hasattr(font, "getbbox"):
                bb = font.getbbox(text)
                return (int(bb[2] - bb[0]), int(bb[3] - bb[1]))
            if hasattr(font, "getsize"):
                return font.getsize(text)
        except Exception:
            pass
    except Exception:
        pass
    fs = getattr(font, "size", 12) or 12
    return (max(1, int(len(text) * (fs * 0.5))), int(fs + 6))


def _wrap_text_lines_for_width(text: str, font: ImageFont.ImageFont, max_w: int) -> list[str]:
    """Greedy wrap that preserves spaces and indents."""
    draw_tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    tokens = re.findall(r"\S+|\s+", text)
    lines = []
    cur = ""
    for tk in tokens:
        test = cur + tk
        w, _ = _text_size(test, font, draw_tmp)
        if w <= max_w or not cur:
            cur = test
        else:
            lines.append(cur.rstrip())
            cur = tk.lstrip()
    if cur:
        lines.append(cur.rstrip())
    return lines


def _wrap_code_lines_for_width(code_text: str, font: ImageFont.ImageFont, max_w: int) -> list[str]:
    """
    Wrap code while preserving indentation as much as possible.
    This is safer for code panels than the generic prose wrapper.
    """
    draw_tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    out_lines = []

    for raw_line in (code_text or "").splitlines():
        if raw_line.strip() == "":
            out_lines.append("")
            continue

        indent = re.match(r"^\s*", raw_line).group(0)
        tokens = re.findall(r'\S+|\s+', raw_line.lstrip())

        cur = indent
        for tk in tokens:
            test = cur + tk
            w, _ = _text_size(test, font, draw_tmp)

            if w <= max_w or cur == indent:
                cur = test
            else:
                out_lines.append(cur.rstrip())
                cur = indent + tk.lstrip()

        if cur:
            out_lines.append(cur.rstrip())

    return out_lines


def safe_truetype(fontname: Optional[str], size: int) -> ImageFont.ImageFont:
    """Try to load a TTF font; fall back to default."""
    try:
        if fontname:
            return ImageFont.truetype(fontname, size=size)
    except Exception as e:
        logger.debug("Could not load font %r size=%d: %s", fontname, size, e)
    for candidate in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def choose_font_size_for_box(
    text: str,
    fontname: str | None,
    max_w: int,
    max_h: int,
    start_size: int | None = None,
    min_size: int = 12,
    line_spacing: int = 6,
    wrap_fn=None,
) -> tuple[ImageFont.ImageFont, int, list[str]]:
    """
    Find the largest font size that allows wrapped text to fit within (max_w x max_h).
    """
    draw_tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    wrap_fn = wrap_fn or _wrap_text_lines_for_width
    if start_size is None:
        start_size = max(36, int(min(max_w, max_h) * 0.2))

    lo = min_size
    hi = max(min_size, int(start_size))
    best = min_size
    best_lines = wrap_fn(text or "", safe_truetype(fontname or "DejaVuSans.ttf", size=min_size), max_w)

    while lo <= hi:
        mid = (lo + hi) // 2
        font = safe_truetype(fontname or "DejaVuSans.ttf", size=mid)
        lines = wrap_fn(text or "", font, max_w)
        total_h = 0
        for ln in lines:
            _, h = _text_size(ln or "Ay", font, draw_tmp)
            total_h += h + line_spacing
        total_h = total_h - line_spacing if len(lines) > 0 else 0

        if total_h <= max_h:
            best = mid
            best_lines = lines
            lo = mid + 1
        else:
            hi = mid - 1

    final_font = safe_truetype(fontname or "DejaVuSans.ttf", size=best)
    return final_font, best, best_lines


def clear_matching_files(folder: str, patterns: list[str], exts: tuple = (".png", ".jpg", ".jpeg", ".svg")) -> None:
    """Remove files in folder whose filename starts with any of patterns and ends with exts."""
    if not folder or not os.path.isdir(folder):
        return
    for fn in os.listdir(folder):
        low = fn.lower()
        for p in patterns:
            if low.startswith(p.lower()) and low.endswith(exts):
                try:
                    os.unlink(os.path.join(folder, fn))
                except Exception as e:
                    logger.debug("Failed to remove old file %s: %s", fn, e)


def empty_image_folder(folder: str, exts: tuple = (".png", ".jpg", ".jpeg", ".svg")) -> None:
    """Delete all image files in folder matching exts."""
    if not folder or not os.path.isdir(folder):
        return
    for fn in os.listdir(folder):
        if fn.lower().endswith(exts):
            fp = os.path.join(folder, fn)
            try:
                os.unlink(fp)
                logger.debug("Removed file during empty_image_folder: %s", fp)
            except Exception as e:
                logger.warning("Failed to remove %s while emptying folder: %s", fp, e)


def cleanup_generated_resources(paths: list[str] | None) -> None:
    """Remove generated files or folders after export."""
    if not paths:
        return
    for p in paths:
        if not p:
            continue
        try:
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
                logger.info("Deleted generated folder: %s", p)
            elif os.path.isfile(p):
                os.unlink(p)
                logger.info("Deleted generated file: %s", p)
        except Exception as e:
            logger.warning("Failed to delete generated resource %s: %s", p, e)


def cleanup_matching_prefix_folders(root_dir: str, prefix: str) -> None:
    """
    Delete folders inside root_dir whose names start with prefix.
    Useful for removing old *_old_images_backup_* folders after export.
    """
    if not root_dir or not os.path.isdir(root_dir):
        return
    try:
        for name in os.listdir(root_dir):
            full = os.path.join(root_dir, name)
            if os.path.isdir(full) and name.startswith(prefix):
                try:
                    shutil.rmtree(full, ignore_errors=True)
                    logger.info("Deleted matching backup folder: %s", full)
                except Exception as e:
                    logger.warning("Failed to delete matching backup folder %s: %s", full, e)
    except Exception as e:
        logger.warning("Could not scan root_dir %s for prefix %s: %s", root_dir, prefix, e)


def _draw_wrapped_text_pil(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    x: int,
    y: int,
    max_w: int,
    line_spacing: int = 6,
    fill=(255, 255, 255),
):
    """Draw text with greedy wrapping into a PIL image starting at (x,y)."""
    lines = _wrap_text_lines_for_width(text, font, max_w)
    yy = y
    for ln in lines:
        draw.text((x, yy), ln, font=font, fill=fill)
        _, th = _text_size(ln or "Ay", font, draw)
        yy += th + line_spacing
    return yy


def _save_pil_to_tempfile(img: Image.Image, suffix: str = ".png") -> str:
    """Save a PIL image to a temp file safely."""
    fd, path = tempfile.mkstemp(suffix=suffix)
    try:
        os.close(fd)
    except Exception:
        pass
    img.save(path, format="PNG")
    return path


def _make_practice_card_image(question_text: str, out_path: str, size=(1080, 680), title="Practice", subtitle="Try this:", fontname=None):
    """Create a visually appealing practice card image."""
    w, h = size
    base = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(base)

    grad = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    for i in range(h):
        t = i / (h - 1) if h > 1 else 0
        r = int(30 + t * 80)
        g = int(60 + t * 120)
        b = int(120 + t * 80)
        gdraw.line([(0, i), (w, i)], fill=(r, g, b, 255))
    mask = Image.new("L", (w, h), 0)
    mdraw = ImageDraw.Draw(mask)
    corner = max(12, int(min(w, h) * 0.06))
    try:
        mdraw.rounded_rectangle([0, 0, w, h], radius=corner, fill=255)
    except Exception:
        mdraw.rectangle([0, 0, w, h], fill=255)
    grad.putalpha(mask)
    base.paste(grad, (0, 0), grad)

    overlay = Image.new("RGBA", (w, h), (255, 255, 255, 12))
    base = Image.alpha_composite(base, overlay)

    f_title = safe_truetype(fontname or "DejaVuSans-Bold.ttf", 48)
    f_sub = safe_truetype(fontname or "DejaVuSans.ttf", 28)
    f_body = safe_truetype(fontname or "DejaVuSansMono.ttf", 28)

    pad = 36
    tx = pad
    ty = pad
    draw.text((tx, ty), title, font=f_title, fill=(255, 255, 255, 255))
    _, title_h = _text_size(title, f_title, draw)
    ty += title_h + 8
    draw.text((tx, ty), subtitle, font=f_sub, fill=(230, 230, 230, 230))
    _, sub_h = _text_size(subtitle, f_sub, draw)
    ty += sub_h + 18

    box_w = w - pad * 2
    box_h = h - ty - pad
    box = Image.new("RGBA", (box_w, box_h), (255, 255, 255, 200))
    bdraw = ImageDraw.Draw(box)
    inner_pad = 16
    _draw_wrapped_text_pil(bdraw, question_text, f_body, inner_pad, inner_pad, box_w - inner_pad * 2, line_spacing=6, fill=(20, 20, 20))
    box_mask = Image.new("L", (box_w, box_h), 0)
    mask_draw = ImageDraw.Draw(box_mask)
    try:
        mask_draw.rounded_rectangle([0, 0, box_w, box_h], radius=16, fill=255)
    except Exception:
        mask_draw.rectangle([0, 0, box_w, box_h], fill=255)
    box.putalpha(box_mask)

    base.paste(box, (pad, ty), box)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    base.save(out_path)
    return out_path


def _make_title_page_image(topic: str, page_w: int, page_h: int, fontname: str, cover_image: Optional[str] = None) -> str:
    """Build a title page as a full-page PNG so the title stays within bounds."""
    if cover_image and os.path.isfile(cover_image):
        try:
            img = Image.open(cover_image).convert("RGBA")
            bg = _pil_fit_image(img, page_w, page_h, bg=(10, 10, 20, 255))
        except Exception:
            bg = Image.new("RGBA", (page_w, page_h), (18, 18, 40, 255))
    else:
        bg = Image.new("RGBA", (page_w, page_h), (18, 18, 40, 255))
        gdraw = ImageDraw.Draw(bg)
        for i in range(page_h):
            t = i / (page_h - 1) if page_h > 1 else 0
            r = int(18 + t * 40)
            g = int(18 + t * 60)
            b = int(40 + t * 100)
            gdraw.line([(0, i), (page_w, i)], fill=(r, g, b, 255))

    overlay = Image.new("RGBA", (page_w, page_h), (0, 0, 0, 64))
    bg = Image.alpha_composite(bg, overlay)
    draw = ImageDraw.Draw(bg)

    side_pad = max(36, int(page_w * 0.05))
    top_pad = max(60, int(page_h * 0.10))
    content_w = page_w - side_pad * 2

    title_text = (topic or "Tutorial").strip().upper()
    title_font, _, title_lines = choose_font_size_for_box(
        title_text,
        fontname,
        max_w=content_w,
        max_h=int(page_h * 0.34),
        start_size=max(52, int(page_w * 0.11)),
        min_size=max(24, int(page_w * 0.035)),
        line_spacing=10,
    )
    subtitle = "Tutorial"
    sub_font = safe_truetype(fontname, max(18, int(page_w * 0.032)))

    current_y = top_pad
    for ln in title_lines:
        w, h = _text_size(ln or "Ay", title_font, draw)
        x = (page_w - w) // 2
        draw.text((x, current_y), ln, font=title_font, fill=(255, 255, 255, 255))
        current_y += h + 10

    underline_w = min(content_w, max(240, int(page_w * 0.7)))
    underline_x1 = (page_w - underline_w) // 2
    underline_y = current_y + 12
    draw.line((underline_x1, underline_y, underline_x1 + underline_w, underline_y), fill=(255, 255, 255, 220), width=max(2, int(page_w * 0.006)))

    sub_y = underline_y + max(20, int(page_h * 0.03))
    sw, sh = _text_size(subtitle, sub_font, draw)
    draw.text(((page_w - sw) // 2, sub_y), subtitle, font=sub_font, fill=(235, 235, 235, 235))

    footer = "Created as a printable vertical tutorial PDF"
    footer_font = safe_truetype(fontname, max(14, int(page_w * 0.018)))
    fw, fh = _text_size(footer, footer_font, draw)
    draw.text(((page_w - fw) // 2, page_h - fh - max(40, int(page_h * 0.045))), footer, font=footer_font, fill=(220, 220, 220, 180))

    return _save_pil_to_tempfile(bg, suffix=".png")


# --- OpenAI helpers (model fallback on quota/errors) ---

def _is_quota_or_rate_error(exc: Exception) -> bool:
    """Detect quota/rate-limit style errors."""
    try:
        msg = str(exc).lower()
        if "quota" in msg or "insufficient_quota" in msg or "rate limit" in msg or "429" in msg or "exceeded" in msg:
            return True
        for attr in ("error_code", "code", "status", "http_status", "status_code", "error_type", "message"):
            if hasattr(exc, attr):
                try:
                    val = getattr(exc, attr)
                    if val is None:
                        continue
                    sval = str(val).lower()
                    if "quota" in sval or "insufficient_quota" in sval or "429" in sval or "rate_limit" in sval or "exceeded" in sval:
                        return True
                except Exception:
                    pass
        try:
            if openai is not None and hasattr(openai, "error"):
                RateLimit = getattr(openai.error, "RateLimitError", None)
                if RateLimit and isinstance(exc, RateLimit):
                    return True
        except Exception:
            pass
    except Exception:
        pass
    return False


def _is_model_not_found(exc: Exception) -> bool:
    """Detect model-not-found / model access errors so they are skipped."""
    try:
        msg = str(exc).lower()
        if "model not found" in msg or "does not exist" in msg or ("model" in msg and ("not found" in msg or "do not have access" in msg or "deprecated" in msg)):
            return True
        for attr in ("error_code", "code", "error_type", "status", "status_code"):
            if hasattr(exc, attr):
                try:
                    val = getattr(exc, attr)
                    if val is None:
                        continue
                    sval = str(val).lower()
                    if "model_not_found" in sval or "deprecated" in sval:
                        return True
                except Exception:
                    pass
    except Exception:
        pass
    return False


def try_openai_models(
    prompt: str,
    api_key: str,
    model_candidates: List[str],
    max_output_tokens: int = 300,
    temperature: float = 0.2,
) -> Tuple[Optional[str], Optional[str]]:
    """Try candidate models until one returns text."""
    if openai is None or not api_key:
        logger.info("OpenAI client not available or api_key missing.")
        return None, None

    last_exc = None

    try:
        from openai import OpenAI
        client = OpenAI(api_key=api_key, max_retries=0)
    except Exception as e:
        logger.warning("Failed to initialize OpenAI client: %s", e)
        return None, None

    for model in model_candidates:
        logger.info("Trying OpenAI model: %s", model)
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max_output_tokens,
                temperature=temperature,
            )
            text = resp.choices[0].message.content.strip()
            if text:
                return text, model
        except Exception as e:
            last_exc = e
            if _is_quota_or_rate_error(e):
                logger.warning("Quota/rate error on model %s; stopping OpenAI fallback chain.", model)
                break
            if _is_model_not_found(e):
                logger.warning("Model %s not available, skipping...", model)
                continue
            logger.warning("Error with model %s: %s", model, e)
            continue

    logger.warning("All candidate models failed for prompt. last error: %s", last_exc)
    return None, None


def generate_share_caption_gemini(
    topic: str,
    explanations: List[str],
    gemini_api_key: Optional[str] = None,
    gemini_model: str = "gemini-4-hydrogen",
) -> Tuple[str, str]:
    """
    Generate a polished social caption for Facebook and YouTube using Gemini.
    Returns (caption_text, used_model).  Walks the model fallback chain, so a retired or
    overloaded model never breaks the pipeline.
    """
    fallback = (
        "A practical tutorial with clear examples and step-by-step guidance aimed at improving and refreshing your "
        "PYTHON skills. Learn Python your way to freedom with practical examples. "
        "#Codingforfreedom #Python #Tutorial #Learning #Programming #Coding"
    )
    context_summary = " ".join((explanations or [])[:3]).strip()
    if len(context_summary) > 1200:
        context_summary = context_summary[:1200]

    prompt = f"""
Write one polished social media caption for Facebook and YouTube about this tutorial topic.

Topic: {topic}

Requirements:
- professional and engaging
- sound natural for an audience
- include a strong hook
- keep it concise but useful
- mention the value of the tutorial
- include 3 to 6 relevant hashtags
- end with a gentle call to action
- return caption only, with no markdown, no headings, no bullets, and no quotation marks

Context summary:
{context_summary}
""".strip()

    text, used = _gemini_text(prompt, preferred=gemini_model)
    if text:
        return text, used
    return fallback, "fallback"


def save_caption_record(captions_json_path: str, record: dict) -> None:
    """
    Append a caption record to captions.json.
    """
    try:
        existing = []
        if os.path.isfile(captions_json_path):
            try:
                with open(captions_json_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, list):
                        existing = loaded
            except Exception:
                existing = []

        existing.append(record)

        with open(captions_json_path, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning("Failed to save caption record to %s: %s", captions_json_path, e)


# --- Carousel design (LinkedIn / Instagram swipe posts) ---------------------------------------
#
# Every PDF page is one 4:5 slide (1080 x 1350 by default):
#   cover      : the title fills the whole page
#   per step   : syntax-highlighted code card on top, the matching explanation card below
#   last slide : the viewer's challenge, "comment your answer" and what comes next
# Slides are drawn at 2x and placed in the PDF, so exported PNGs stay sharp.

_SS = 2                                    # supersampling factor
_BRAND = "CODINGFORFREEDOM"
_WEBSITE_URL = "https://jeremy-dhy98.github.io/"
_WEBSITE_LABEL = "https://jeremy-dhy98.github.io/"

_PAL = {
    "bg_top": (10, 14, 30), "bg_bottom": (30, 48, 96),
    "accent": (255, 214, 10), "blue": (92, 170, 255), "green": (74, 222, 128),
    "card": (245, 247, 252), "card_text": (22, 28, 48), "card_code": (28, 92, 190),
    "code_bg": (14, 21, 40), "code_text": (226, 232, 240), "code_dim": (112, 128, 158),
    "kw": (199, 146, 234), "fn": (130, 200, 255), "str": (163, 230, 150),
    "num": (247, 178, 103), "com": (112, 128, 158), "new_bg": (26, 54, 46),
    "muted": (170, 186, 220), "white": (255, 255, 255),
}

_FONT_FILES = {
    "sans": ["segoeui.ttf", "arial.ttf", "DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"],
    "bold": ["segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
    "mono": ["consola.ttf", "CascadiaMono.ttf", "cour.ttf", "DejaVuSansMono.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"],
    "monob": ["consolab.ttf", "courbd.ttf", "DejaVuSansMono-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"],
}
_font_cache: dict = {}


def _fnt(kind: str, size: float) -> ImageFont.ImageFont:
    size = max(8, int(round(size)))
    key = (kind, size)
    if key in _font_cache:
        return _font_cache[key]
    font = None
    for name in _FONT_FILES.get(kind, []):
        try:
            font = ImageFont.truetype(name, size)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    _font_cache[key] = font
    return font


def _tw(draw, text: str, font) -> float:
    try:
        return draw.textlength(text, font=font)
    except Exception:
        return float(_text_size(text, font, draw)[0])


def _gradient(w: int, h: int, top, bottom) -> Image.Image:
    img = Image.new("RGB", (w, h), top)
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        d.line([(0, y), (w, y)], fill=tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    return img


def _rounded(draw, box, radius, fill=None, outline=None, width=0):
    try:
        draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)
    except Exception:
        draw.rectangle(box, fill=fill, outline=outline, width=width)


def _shadow_card(base: Image.Image, box, radius, fill, blur=26, offset=10, alpha=120):
    """Soft drop shadow + solid rounded card on an RGB image."""
    from PIL import ImageFilter
    x0, y0, x1, y1 = box
    layer = Image.new("L", base.size, 0)
    _rounded(ImageDraw.Draw(layer), (x0, y0 + offset, x1, y1 + offset), radius, fill=alpha)
    layer = layer.filter(ImageFilter.GaussianBlur(blur))
    base.paste(Image.new("RGB", base.size, (0, 0, 0)), (0, 0), layer)
    _rounded(ImageDraw.Draw(base), box, radius, fill=tuple(fill[:3]))


def _wrap_words(draw, text: str, font, max_w: float) -> list:
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if _tw(draw, trial, font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _fit_text(draw, text: str, kind: str, max_w: float, max_h: float, start: int, minimum: int, spacing: float = 1.18):
    """Largest font size (start..minimum) whose wrapped text fits the box. Returns (font, lines, line_h)."""
    size = start
    while True:
        font = _fnt(kind, size)
        lines = _wrap_words(draw, text, font, max_w)
        line_h = size * spacing
        if len(lines) * line_h <= max_h or size <= minimum:
            return font, lines, line_h
        size -= 2


# ---- explanation text helpers ---------------------------------------------------------------

_CODEISH = re.compile(r"""^(?:[A-Za-z_][A-Za-z_0-9.]*\([^\s()]*\)|[A-Za-z_][A-Za-z_0-9]*\(\)|[A-Za-z]+_[A-Za-z_0-9]+|["'][^"']+["']|[A-Za-z_][A-Za-z_0-9]*\.[A-Za-z_][A-Za-z_0-9.]*(?:\(\))?)$""")


def _sentences(text: str) -> list:
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if not text:
        return []
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", text) if s.strip()]


def _clean_explanation(text: str, challenge: str = "") -> str:
    """Drop the spoken closing (subscribe line and the challenge) - the last slide carries it."""
    ch_tokens = set(re.findall(r"[a-z0-9]+", (challenge or "").lower()))
    kept = []
    for s in _sentences(text):
        low = s.lower()
        if "subscribe" in low:
            continue
        toks = set(re.findall(r"[a-z0-9]+", low))
        if ch_tokens and toks and len(toks & ch_tokens) / max(1, len(toks)) >= 0.6:
            continue
        if re.match(r"^(part \d+ (tomorrow|comes tomorrow)|tomorrow)", low):
            continue
        kept.append(s)
    return " ".join(kept) if kept else re.sub(r"\s+", " ", text or "").strip()


def _paragraphs(text: str) -> list:
    sents = _sentences(text)
    if len(sents) <= 3:
        return [" ".join(sents)] if sents else []
    out, i = [], 0
    while i < len(sents):
        take = 2 if len(sents) - i != 3 else 3
        out.append(" ".join(sents[i:i + take]))
        i += take
    return out


_VOCAB_STOP = set(keyword.kwlist) | {"self", "cls", "the", "and", "for", "all", "any", "list", "dict", "set"}


def _code_vocab(code: str) -> set:
    """Names that the slide's code defines or calls, so the explanation can show them as code."""
    names = set()
    for raw in (code or "").splitlines():
        line = raw.split("#")[0]
        for m in re.finditer(r"^\s*([A-Za-z_]\w*)\s*(?:[-+*/%]|//|\*\*)?=(?!=)", line):
            names.add(m.group(1))
        for m in re.finditer(r"\bdef\s+([A-Za-z_]\w*)|\bclass\s+([A-Za-z_]\w*)", line):
            names.update(g for g in m.groups() if g)
        for m in re.finditer(r"([A-Za-z_]\w*)\(", line):
            names.add(m.group(1))
        for m in re.finditer(r"\bfor\s+([A-Za-z_]\w*)\s+in\b", line):
            names.add(m.group(1))
        for m in re.finditer(r"\bimport\s+([A-Za-z_]\w*)", line):
            names.add(m.group(1))
    return {n for n in names if len(n) >= 3 and n not in _VOCAB_STOP}


def _carry_tags(codes: list) -> list:
    """RECAP / NEW TODAY / UPDATED tag for every section; a tag carries on until the next marker."""
    cur, out = None, []
    for code in codes:
        kinds = []
        for raw in (code or "").splitlines():
            st = raw.strip()
            if st.startswith("# ====="):
                up = st.upper()
                if "RECAP" in up:
                    kinds.append("RECAP")
                elif "UPDATED IN PART" in up:
                    kinds.append("UPDATED")
                elif "NEW IN PART" in up:
                    kinds.append("NEW TODAY")
        if kinds:
            cur = kinds[-1]
            out.append("NEW TODAY" if "NEW TODAY" in kinds else kinds[0] if "UPDATED" not in kinds else "UPDATED")
        else:
            out.append(cur)
    return out


def _layout_rich(draw, paragraphs: list, size: int, max_w: float, para_gap: float, vocab: Optional[set] = None):
    """Word-wrap paragraphs; code-like words use the mono font. Returns (rows, total_height)."""
    sans, mono = _fnt("sans", size), _fnt("monob", size * 0.92)
    line_h = size * 1.42
    rows, y = [], 0.0
    for pi, para in enumerate(paragraphs):
        x, row = 0.0, []
        for word in para.split():
            core = word.rstrip(".,;:!?")
            tail = word[len(core):]
            bare = re.sub(r"^[\(\[\"']+|[\)\]\"']+$", "", core)
            is_code = bool(core) and (bool(_CODEISH.match(core.strip("()") if core.endswith(")") and "(" not in core else core))
                                      or (vocab is not None and bare in vocab))
            segs = [(core, mono, True), (tail, sans, False)] if is_code and core else [(word, sans, False)]
            wlen = sum(_tw(draw, s, f) for s, f, _ in segs if s)
            space = _tw(draw, " ", sans)
            if row and x + wlen > max_w:
                rows.append((y, row))
                y += line_h
                x, row = 0.0, []
            for s, f, c in segs:
                if s:
                    row.append((x, s, f, c))
                    x += _tw(draw, s, f)
            x += space
        if row:
            rows.append((y, row))
            y += line_h
        if pi < len(paragraphs) - 1:
            y += para_gap
    return rows, y


# ---- code card helpers ----------------------------------------------------------------------

_KEYWORDS = set(keyword.kwlist) if "keyword" in globals() else set()
_BUILTINS = {"print", "len", "range", "int", "float", "str", "list", "dict", "set", "tuple", "input", "sum", "min",
             "max", "sorted", "enumerate", "zip", "open", "round", "abs", "type", "isinstance", "super", "bool"}
_TOKEN_RE = re.compile(
    r"(?P<com>#.*$)|(?P<str>[rRbBfFuU]{0,2}(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'))|(?P<num>\b\d+(?:\.\d+)?\b)|(?P<id>[A-Za-z_][A-Za-z_0-9]*)"
)


def _color_line(line: str) -> list:
    """Return [(char, color)] for one code line."""
    colors = [_PAL["code_text"]] * len(line)
    for m in _TOKEN_RE.finditer(line):
        kind = m.lastgroup
        col = None
        if kind == "com":
            col = _PAL["com"]
        elif kind == "str":
            col = _PAL["str"]
        elif kind == "num":
            col = _PAL["num"]
        else:
            word = m.group()
            nxt = line[m.end():m.end() + 1]
            if word in _KEYWORDS:
                col = _PAL["kw"]
            elif word in _BUILTINS or nxt == "(":
                col = _PAL["fn"]
        if col:
            for i in range(m.start(), m.end()):
                colors[i] = col
    return list(zip(line, colors))


def _prepare_code(code: str) -> tuple:
    """Strip the project markers; return (lines, flags, tag) where flags marks today's new lines."""
    lines, flags, tag = [], [], None
    for raw in (code or "").replace("\t", "    ").splitlines():
        s = raw.rstrip()
        stripped = s.strip()
        if stripped.startswith("# =====") or stripped.startswith("# ====="):
            up = stripped.upper()
            if "RECAP" in up:
                tag = "RECAP"
            elif "UPDATED IN PART" in up:
                tag = "UPDATED"
            elif "NEW IN PART" in up:
                tag = "NEW TODAY"
            continue
        if re.match(r"^#\s.*(cumulative code|code up to part)\b", stripped, flags=re.I):
            continue
        is_new = s.endswith("# NEW")
        if is_new:
            s = s[: -len("# NEW")].rstrip()
        lines.append(s)
        flags.append(is_new)
    while lines and not lines[0].strip():
        lines.pop(0), flags.pop(0)
    while lines and not lines[-1].strip():
        lines.pop(), flags.pop()
    return lines, flags, tag


def _wrap_code(lines: list, flags: list, max_chars: int) -> list:
    """Wrap long lines at a space when possible (continuation lines are indented).
    Returns [(pairs, is_new, is_cont)]."""
    out = []
    for line, is_new in zip(lines, flags):
        pairs = _color_line(line)
        if len(pairs) <= max_chars:
            out.append((pairs, is_new, False))
            continue
        indent = len(line) - len(line.lstrip(" "))
        cont_prefix = [(" ", _PAL["code_text"])] * (indent + 4)
        width = max(8, max_chars - len(cont_prefix))
        rest, first = pairs, True
        while rest:
            limit = max_chars if first else width
            if len(rest) <= limit:
                chunk, rest = rest, []
            else:
                cut = limit
                for k in range(limit, max(indent + 8, limit // 2), -1):
                    if rest[k - 1][0] == " ":
                        cut = k
                        break
                chunk, rest = rest[:cut], rest[cut:]
                while rest and rest[0][0] == " ":
                    rest = rest[1:]
            out.append((chunk if first else cont_prefix + chunk, is_new, not first))
            first = False
    return out


def _plan_code(code: str, inner_w: float, max_h: float, u: float):
    """Pick the biggest readable font that fits the card. Returns plan dict (lines, wrapped, font, lh, need_h)."""
    lines, flags, tag = _prepare_code(code)
    if not lines:
        return {"lines": [], "tag": tag, "need_h": 0}
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    size = 38 * u
    best = None
    while size >= 18 * u:
        font = _fnt("mono", size)
        cw = _tw(probe, "M", font)
        max_chars = max(10, int(inner_w // cw))
        wrapped = _wrap_code(lines, flags, max_chars)
        lh = size * 1.5
        need = len(wrapped) * lh + 74 * u + 26 * u
        extra_wraps = len(wrapped) - len(lines)
        ok_height = need <= max_h
        ok_wrap = extra_wraps <= max(1, len(lines) // 4) or size <= 30 * u
        if ok_height and ok_wrap:
            best = dict(lines=lines, flags=flags, tag=tag, wrapped=wrapped, font=font, lh=lh, need_h=need, cw=cw, size=size)
            break
        size -= 2 * u
    if best is None:                                     # smallest size, trimmed to fit
        font = _fnt("mono", 18 * u)
        cw = _tw(probe, "M", font)
        wrapped = _wrap_code(lines, flags, max(10, int(inner_w // cw)))
        lh = 18 * u * 1.5
        keep = max(1, int((max_h - 100 * u) // lh))
        wrapped = wrapped[:keep]
        best = dict(lines=lines, flags=flags, tag=tag, wrapped=wrapped, font=font, lh=lh,
                    need_h=len(wrapped) * lh + 100 * u, cw=cw, size=18 * u)
    return best


def _draw_code_card(base: Image.Image, box, plan: dict, u: float, fallback_img: Optional[str] = None):
    """Draw a dark rounded code card inside box (pixels) from a plan made by _plan_code."""
    x0, y0, x1, y1 = [int(v) for v in box]
    draw = ImageDraw.Draw(base, "RGBA")
    _shadow_card(base, (x0, y0, x1, y1), int(26 * u), _PAL["code_bg"])
    _rounded(draw, (x0, y0, x1, y1), int(26 * u), outline=_PAL["blue"], width=max(2, int(3 * u)))

    for i, col in enumerate(((255, 95, 86), (255, 189, 46), (39, 201, 63))):
        cx, cy, r = x0 + int((34 + i * 30) * u), y0 + int(34 * u), int(9 * u)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)

    tag = plan.get("tag")
    if tag:
        f_tag = _fnt("bold", 22 * u)
        tw = _tw(draw, tag, f_tag)
        bx1 = x1 - int(28 * u)
        bx0 = bx1 - int(tw + 36 * u)
        by0, by1 = y0 + int(18 * u), y0 + int(52 * u)
        recap = tag == "RECAP"
        _rounded(draw, (bx0, by0, bx1, by1), int(17 * u),
                 fill=(70, 84, 120) if recap else (_PAL["blue"] if tag == "UPDATED" else _PAL["accent"]))
        draw.text(((bx0 + bx1) / 2, (by0 + by1) / 2), tag, font=f_tag,
                  fill=(225, 232, 250) if recap else (20, 20, 20), anchor="mm")

    top = y0 + int(74 * u)
    pad = int(30 * u)
    if not plan.get("lines"):
        if fallback_img and os.path.isfile(fallback_img):
            try:
                fit = _pil_fit_image(fallback_img, (x1 - x0) - 2 * pad, (y1 - top) - int(26 * u), bg=(14, 21, 40, 255)).convert("RGB")
                base.paste(fit, (x0 + pad, top))
            except Exception:
                pass
        return

    font, lh, cw = plan["font"], plan["lh"], plan["cw"]
    y = top
    for pairs, is_new, _cont in plan["wrapped"]:
        if is_new:
            _rounded(draw, (x0 + int(12 * u), int(y - lh * 0.1), x1 - int(12 * u), int(y + lh * 0.92)), int(8 * u), fill=_PAL["new_bg"])
        x = x0 + pad
        for ch, col in pairs:
            if ch != " ":
                draw.text((x, y), ch, font=font, fill=col)
            x += cw
        y += lh


def _text_block_height(rows: list, total: float) -> float:
    return total


def _draw_header(base, draw, u, W, step: Optional[tuple], handle: str, label: str = ""):
    m = int(56 * u)
    draw.text((m, int(40 * u)), handle, font=_fnt("bold", 26 * u), fill=_PAL["accent"])
    if label:
        draw.text((m, int(78 * u)), label, font=_fnt("sans", 22 * u), fill=_PAL["muted"])
    if step:
        label = f"STEP {step[0]} / {step[1]}"
        f = _fnt("bold", 24 * u)
        tw = _tw(draw, label, f)
        x1 = W - m
        x0 = x1 - int(tw + 40 * u)
        _rounded(draw, (x0, int(36 * u), x1, int(82 * u)), int(23 * u), fill=(255, 255, 255, 28), outline=_PAL["muted"], width=max(1, int(2 * u)))
        draw.text(((x0 + x1) / 2, int(59 * u)), label, font=f, fill=_PAL["white"], anchor="mm")


def _draw_footer(base, draw, u, W, H, index: int, total: int, show_swipe: bool):
    y = H - int(52 * u)
    gap = int(20 * u)
    r = int(6 * u)
    total_w = total * 2 * r + (total - 1) * gap
    x = int(56 * u)
    for i in range(total):
        cx = x + r + i * (2 * r + gap)
        on = i == index
        rr = r + (int(2 * u) if on else 0)
        draw.ellipse((cx - rr, y - rr, cx + rr, y + rr), fill=_PAL["accent"] if on else (88, 104, 146))
    if show_swipe:
        draw.text((W / 2, y), _WEBSITE_LABEL, font=_fnt("sans", 23 * u), fill=_PAL["muted"], anchor="mm")
        f = _fnt("bold", 24 * u)
        label = "SWIPE"
        tw = _tw(draw, label, f)
        xr = W - int(56 * u)
        ax = xr - int(26 * u)
        draw.text((ax - int(14 * u) - tw, y), label, font=f, fill=_PAL["muted"], anchor="lm")
        draw.polygon([(ax - int(4 * u), y - int(13 * u)), (ax + int(18 * u), y), (ax - int(4 * u), y + int(13 * u))], fill=_PAL["accent"])


def _new_slide(W: int, H: int) -> Image.Image:
    return _gradient(W, H, _PAL["bg_top"], _PAL["bg_bottom"])


def _render_cover(page_w, page_h, title, kicker, subtitle, total_slides, handle) -> Image.Image:
    u = page_w / 1080.0 * _SS
    W, H = int(page_w * _SS), int(page_h * _SS)
    base = _new_slide(W, H)
    draw = ImageDraw.Draw(base, "RGBA")

    # faint </> motif
    motif = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(motif).text((W - int(50 * u), int(H * 0.80)), "</>", font=_fnt("monob", 230 * u),
                               fill=(255, 255, 255, 26), anchor="rm")
    base.paste(motif, (0, 0), motif)
    draw = ImageDraw.Draw(base, "RGBA")

    m = int(72 * u)
    # kicker pill
    if kicker:
        f_k = _fnt("bold", 30 * u)
        kw = _tw(draw, kicker.upper(), f_k)
        _rounded(draw, (m, int(120 * u), m + int(kw + 52 * u), int(176 * u)), int(28 * u), fill=_PAL["accent"])
        draw.text((m + int(26 * u), int(148 * u)), kicker.upper(), font=f_k, fill=(18, 18, 18), anchor="lm")

    # title block fills the page
    box_top, box_bot = int(240 * u), int(H * 0.70)
    f_title, lines, lh = _fit_text(draw, title or "Tutorial", "bold", W - 2 * m, box_bot - box_top, int(190 * u), int(64 * u), 1.1)
    block_h = len(lines) * lh
    y = box_top + max(0, (box_bot - box_top - block_h) / 2)
    for ln in lines:
        draw.text((m, y), ln, font=f_title, fill=_PAL["white"])
        y += lh
    y += int(24 * u) + int(getattr(f_title, "size", 100) * 0.18)
    draw.rectangle((m, int(y), m + int(200 * u), int(y) + int(14 * u)), fill=_PAL["accent"])

    if subtitle:
        f_sub, sub_lines, sub_lh = _fit_text(draw, subtitle, "sans", W - 2 * m, int(H * 0.17), int(46 * u), int(30 * u), 1.32)
        ys = int(y) + int(52 * u)
        for ln in sub_lines[:4]:
            draw.text((m, ys), ln, font=f_sub, fill=_PAL["muted"])
            ys += sub_lh

    draw.text((m, H - int(122 * u)), handle, font=_fnt("bold", 34 * u), fill=_PAL["accent"], anchor="lm")
    draw.text((m, H - int(84 * u)), "A new Python lesson every day", font=_fnt("sans", 25 * u), fill=_PAL["muted"], anchor="lm")
    draw.text((m, H - int(46 * u)), _WEBSITE_LABEL, font=_fnt("bold", 27 * u), fill=_PAL["white"], anchor="lm")
    f = _fnt("bold", 26 * u)
    xr = W - m
    ax = xr - int(30 * u)
    yy = H - int(76 * u)
    label = "SWIPE"
    draw.text((ax - int(16 * u), yy), label, font=f, fill=_PAL["white"], anchor="rm")
    draw.polygon([(ax - int(6 * u), yy - int(15 * u)), (ax + int(20 * u), yy), (ax - int(6 * u), yy + int(15 * u))], fill=_PAL["accent"])
    return base.convert("RGB")


def _render_step(page_w, page_h, index, total, step, code, expl, handle, fallback_img=None, force_size=None, tag=None, label="", deck_code=""):
    """Returns (image, explanation font size used)."""
    u = page_w / 1080.0 * _SS
    W, H = int(page_w * _SS), int(page_h * _SS)
    base = _new_slide(W, H)
    draw = ImageDraw.Draw(base, "RGBA")
    _draw_header(base, draw, u, W, step, handle, label)
    _draw_footer(base, draw, u, W, H, index, total, show_swipe=True)

    m = int(48 * u)
    top = int(112 * u)
    bottom = H - int(104 * u)
    gap = int(26 * u)
    avail = bottom - top

    plan = _plan_code(code, (W - 2 * m) - 2 * int(30 * u), 0.58 * avail, u)
    if tag:
        plan["tag"] = tag
    vocab = _code_vocab(deck_code if deck_code else code)
    if plan["lines"]:
        code_h = int(max(0.22 * avail, min(0.58 * avail, plan["need_h"])))
    elif fallback_img:
        code_h = int(0.40 * avail)
    else:
        code_h = 0

    pad = int(40 * u)
    inner_w = (W - 2 * m) - 2 * pad - int(14 * u)
    expl_max_h = avail - (code_h + gap if code_h else 0)
    inner_max = expl_max_h - 2 * pad
    paras = _paragraphs(expl) or [" "]

    def fits(sz):
        rows_, th_ = _layout_rich(draw, paras, int(sz * u), inner_w, int(sz * u * 0.5), vocab)
        return th_ <= inner_max, rows_, th_

    if force_size:
        size = force_size
        ok, rows, total_h = fits(size)
    else:
        size = 40
        while size > 24:
            ok, rows, total_h = fits(size)
            if ok:
                break
            size -= 2
        else:
            ok, rows, total_h = fits(24)
            size = 24
    if total_h > inner_max:                          # still too long: drop trailing lines
        rows = [r for r in rows if r[0] + size * u * 1.42 <= inner_max]
        total_h = inner_max

    # card hugs its text (with a sensible minimum); the code + explanation pair is centred vertically
    card_h = int(min(expl_max_h, max(0.26 * avail, total_h + 2 * pad)))
    pair_h = (code_h + gap if code_h else 0) + card_h
    y_top = top + max(0, int((avail - pair_h) * 0.4))

    if code_h:
        _draw_code_card(base, (m, y_top, W - m, y_top + code_h), plan, u, fallback_img=fallback_img)
    box = (m, y_top + (code_h + gap if code_h else 0), W - m, y_top + pair_h)
    _shadow_card(base, box, int(26 * u), _PAL["card"])
    inner_h = (box[3] - box[1]) - 2 * pad
    bar_x = box[0] + int(14 * u)
    draw.rectangle((bar_x, box[1] + pad, bar_x + int(8 * u), box[3] - pad), fill=_PAL["accent"])
    y0 = box[1] + pad + max(0, (inner_h - total_h) / 2)
    ascent = _fnt("sans", int(size * u)).getmetrics()[0]
    for ry, row in rows:
        for rx, s_, f, is_code in row:                       # one shared baseline per line
            draw.text((box[0] + pad + int(14 * u) + rx, y0 + ry + ascent), s_, font=f, anchor="ls",
                      fill=_PAL["card_code"] if is_code else _PAL["card_text"])
    return base, size


def _render_challenge(page_w, page_h, index, total, challenge, next_line, handle) -> Image.Image:
    u = page_w / 1080.0 * _SS
    W, H = int(page_w * _SS), int(page_h * _SS)
    base = _new_slide(W, H)
    draw = ImageDraw.Draw(base, "RGBA")
    _draw_header(base, draw, u, W, None, handle)
    _draw_footer(base, draw, u, W, H, index, total, show_swipe=False)

    m = int(56 * u)
    f_k = _fnt("bold", 30 * u)
    _rounded(draw, (m, int(130 * u), m + int(_tw(draw, "YOUR TURN", f_k) + 52 * u), int(186 * u)), int(28 * u), fill=_PAL["accent"])
    draw.text((m + int(26 * u), int(158 * u)), "YOUR TURN", font=f_k, fill=(18, 18, 18), anchor="lm")

    card = (m, int(230 * u), W - m, int(H * 0.60))
    _shadow_card(base, card, int(28 * u), _PAL["card"])
    pad = int(48 * u)
    text = challenge or "Change one value in today's example and predict the output before you run it."
    f, lines, lh = _fit_text(draw, text, "bold", card[2] - card[0] - 2 * pad, card[3] - card[1] - 2 * pad, int(54 * u), int(30 * u), 1.3)
    y = card[1] + pad + max(0, (card[3] - card[1] - 2 * pad - len(lines) * lh) / 2)
    for ln in lines:
        draw.text((card[0] + pad, y), ln, font=f, fill=_PAL["card_text"])
        y += lh

    y = int(H * 0.60) + int(44 * u)
    draw.text((m, y), "Comment your answer below", font=_fnt("bold", 40 * u), fill=_PAL["white"])
    draw.text((m, y + int(58 * u)), "Save this post and share it with a friend who is learning Python.",
              font=_fnt("sans", 28 * u), fill=_PAL["muted"])

    if next_line:
        by0, by1 = int(H - 318 * u), int(H - 206 * u)
        _rounded(draw, (m, by0, W - m, by1), int(26 * u), fill=(255, 255, 255, 26), outline=_PAL["accent"], width=max(2, int(3 * u)))
        f_n = _fnt("bold", 30 * u)
        fn, nlines, nlh = _fit_text(draw, next_line, "bold", W - 2 * m - int(60 * u), by1 - by0 - int(30 * u), int(32 * u), int(22 * u), 1.2)
        yy = by0 + ((by1 - by0) - len(nlines) * nlh) / 2
        for ln in nlines[:3]:
            draw.text((m + int(30 * u), yy), ln, font=fn, fill=_PAL["white"])
            yy += nlh
    draw.text((m, H - int(156 * u)), f"Follow {handle} for a new Python lesson every day.", font=_fnt("bold", 26 * u), fill=_PAL["accent"], anchor="lm")
    draw.text((m, H - int(112 * u)), "More lessons and projects:", font=_fnt("sans", 24 * u), fill=_PAL["muted"], anchor="lm")
    draw.text((m + int(_tw(draw, "More lessons and projects:  ", _fnt("sans", 24 * u))), H - int(112 * u)), _WEBSITE_LABEL,
              font=_fnt("bold", 26 * u), fill=_PAL["white"], anchor="lm")
    return base.convert("RGB")


# ---- Gemini (model chain) for the practice question ----------------------------------------------

_PDF_MODELS = ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-4-neon", "gemini-3.6-flash",
               "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-4-carbon")


def _gemini_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_APIKEY")
            or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GOOGLE_APIKEY") or "").strip()


def _gemini_text(prompt: str, preferred: Optional[str] = None) -> Tuple[str, str]:
    """Ask Gemini, walking a fallback chain (retired/overloaded models are skipped). Returns (text, model)."""
    key = _gemini_key()
    if not key or genai is None:
        return "", "none"
    env = [m.strip() for m in (os.environ.get("GEMINI_MODELS") or "").split(",") if m.strip()]
    chain = ([preferred] if preferred else []) + (env or list(_PDF_MODELS))
    try:
        cli = genai.Client(api_key=key)
    except Exception as exc:
        logger.warning("Gemini client could not be created: %s", exc)
        return "", "none"
    last = None
    for model in dict.fromkeys(chain):
        try:
            resp = cli.models.generate_content(model=model, contents=prompt)
            text = (resp.text or "").strip()
            if text:
                return text, model
        except Exception as exc:
            last = exc
            logger.warning("Gemini request failed on %s: %s", model, str(exc)[:160])
    logger.warning("All Gemini models failed for the PDF text: %s", last)
    return "", "none"


# --- Core PDF builder ---

# --- Export the finished PDF + its caption to the poster's source folder (Yt_Outputs) -------------------

YT_OUTPUT_DIR = Path(os.environ.get("YT_OUTPUT_DIR", r"C:\Users\Jeremy\Desktop\Yt_Outputs"))


def export_pdf_with_caption(pdf_path: str, caption: str, export_dir: Optional[str] = None) -> Optional[str]:
    """
    Copy `pdf_path` into the source folder together with its post caption (<same name>.txt).
    tutorial_poster_advanced.py posts the pair as an Instagram carousel and deletes both afterwards.
    The caption is written first and the PDF appears last (via a .part file), so the poster can never see a
    PDF without its caption. The original in PDFS/ is left untouched.
    """
    try:
        dest_dir = Path(export_dir) if export_dir else YT_OUTPUT_DIR
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_pdf = dest_dir / Path(pdf_path).name
        dest_txt = dest_pdf.with_suffix(".txt")
        dest_txt.write_text((caption or "").strip() + "\n", encoding="utf-8")
        part = dest_pdf.with_name(dest_pdf.name + ".part")
        shutil.copyfile(pdf_path, part)
        os.replace(part, dest_pdf)
        logger.info("Exported carousel PDF + caption to %s (%s, %s)", dest_dir, dest_pdf.name, dest_txt.name)
        return str(dest_pdf)
    except Exception as e:
        logger.error("Could not export %s to the source folder: %s", pdf_path, e)
        return None


def generate_pdf_for_tutorial(
    topic: str,
    out_pdf: str,
    code_image_dir: str,
    explanations: List[str],
    cover_image: Optional[str] = None,
    include_practice_card: bool = True,
    openai_prompt: Optional[str] = None,
    openai_api_key: Optional[str] = None,
    openai_model: str = "gpt-4o-mini",
    gemini_api_key: Optional[str] = None,
    gemini_model: str = "gemini-4-hydrogen",
    captions_json_path: Optional[str] = None,
    page_size: Tuple[int, int] = (1080, 1350),
    fonts: Optional[dict] = None,
    remove_old_images: bool = False,
    clear_code_image_dir: bool = False,
    delete_assets_after: bool = False,
    # --- carousel options (all optional; the old call still works) ---
    code_sections: Optional[List[str]] = None,
    pdf_title: Optional[str] = None,
    kicker: Optional[str] = None,
    subtitle: Optional[str] = None,
    challenge: Optional[str] = None,
    next_line: Optional[str] = None,
    handle: str = _BRAND,
    caption: Optional[str] = None,        # post caption; if omitted the Gemini/fallback caption is used
    export_dir: Optional[str] = None,     # default: Yt_Outputs (env YT_OUTPUT_DIR)
    export_to_source_dir: bool = True,    # copy PDF + caption .txt into Yt_Outputs for the poster
) -> str:
    """
    Build a swipeable carousel PDF (cover, one slide per code step, challenge slide) and return its path.
    The same cleanup options as before are kept.
    """
    try:
        script_dir = Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd()
        pdfs_dir = script_dir / "PDFS"
        pdfs_dir.mkdir(exist_ok=True)
        if not out_pdf:
            out_pdf = f"{slugify(topic)}.pdf"
        out_pdf = str(pdfs_dir / Path(out_pdf).name)
    except Exception:
        out_pdf = str(Path.cwd() / "PDFS" / (slugify(topic) + ".pdf"))
        Path(out_pdf).parent.mkdir(exist_ok=True)

    page_w, page_h = int(page_size[0]), int(page_size[1])
    logger.info("Carousel PDF build starting: topic=%s out_pdf=%s page_size=%sx%s", topic, out_pdf, page_w, page_h)

    if clear_code_image_dir and code_image_dir and os.path.isdir(code_image_dir):
        try:
            empty_image_folder(code_image_dir)
        except Exception as e:
            logger.warning("Failed to clear code image folder: %s", e)

    matching_image_paths: list = []
    if remove_old_images and code_image_dir and os.path.isdir(code_image_dir):
        try:
            for fn in os.listdir(code_image_dir):
                low = fn.lower()
                if low.startswith(("practical_code", "code_")) and low.endswith((".png", ".jpg", ".jpeg", ".svg")):
                    matching_image_paths.append(os.path.join(code_image_dir, fn))
        except Exception as e:
            logger.warning("Failed to inspect old images in %s: %s", code_image_dir, e)

    # frames rendered by the video step: only used when a section has no code text
    imgs: list = []
    if code_image_dir and os.path.isdir(code_image_dir):
        for fn in sorted(os.listdir(code_image_dir)):
            low = fn.lower()
            if low.startswith("practical_code") and low.endswith((".png", ".jpg", ".jpeg")) and "shared" not in low:
                imgs.append(os.path.join(code_image_dir, fn))

    explanations = list(explanations or [])
    codes = [c for c in (code_sections or [])]
    n_steps = max(len(codes), len(explanations), 0)
    if n_steps == 0:
        n_steps = len(imgs)
    while len(explanations) < n_steps:
        explanations.append("")
    while len(codes) < n_steps:
        codes.append("")
    while len(imgs) < n_steps:
        imgs.append(None)

    challenge = (challenge or os.environ.get("TUTORIAL_CHALLENGE") or "").strip()
    cover_title = (pdf_title or os.environ.get("TUTORIAL_PDF_TITLE") or derive_topic_from_prompt(topic)).strip()
    kicker = kicker if kicker is not None else os.environ.get("TUTORIAL_PDF_KICKER", "Python tutorial")
    subtitle = subtitle if subtitle is not None else os.environ.get("TUTORIAL_PDF_SUBTITLE", "")
    next_line = next_line if next_line is not None else os.environ.get("TUTORIAL_NEXT", "")

    # practice / challenge text
    final_text = challenge
    if include_practice_card and not final_text:
        prompt = (
            f"Write ONE short practice challenge (at most 25 words) for a beginner who just learned: {topic}. "
            "Make it concrete and doable in two minutes. Return only the challenge sentence."
        )
        text, used = _gemini_text(prompt, preferred=gemini_model)
        if text:
            final_text = re.sub(r"\s+", " ", text).strip().strip('"')
            logger.info("Practice challenge written by %s", used)
    if include_practice_card and not final_text:
        final_text = "Change one value in today's example, predict the output, then run it to check."

    slides: list = []
    kinds: list = []
    total_slides = 1 + n_steps + (1 if include_practice_card else 0)
    try:
        slides.append(_render_cover(page_w, page_h, cover_title, kicker, subtitle, total_slides, handle))
        kinds.append("cover")
    except Exception as e:
        logger.warning("Cover slide failed: %s", e)

    tags = _carry_tags(codes)
    deck_code = "\n".join(codes)
    deck_label = cover_title if len(cover_title) <= 48 else cover_title[:45] + "..."
    if kicker and "part" in kicker.lower():
        deck_label = f"{cover_title} - {kicker.split('-')[-1].strip()}".replace("PART", "Part")
    step_args = []
    for i in range(n_steps):
        step_args.append((i, _clean_explanation(explanations[i], challenge)))
    sizes = []
    for i, expl in step_args:
        try:
            _img, sz = _render_step(page_w, page_h, 1 + i, total_slides, (i + 1, n_steps), codes[i], expl, handle, fallback_img=imgs[i], tag=tags[i], label=deck_label, deck_code=deck_code)
            sizes.append(sz)
        except Exception as e:
            logger.warning("Step slide %d sizing failed: %s", i + 1, e)
    uniform = min(sizes) if sizes else None          # one explanation size across the whole deck
    for i, expl in step_args:
        try:
            img, _sz = _render_step(page_w, page_h, len(slides), total_slides, (i + 1, n_steps), codes[i], expl, handle,
                                    fallback_img=imgs[i], force_size=uniform, tag=tags[i], label=deck_label, deck_code=deck_code)
            slides.append(img)
            kinds.append("step")
        except Exception as e:
            logger.warning("Step slide %d failed: %s", i + 1, e)

    if include_practice_card:
        try:
            slides.append(_render_challenge(page_w, page_h, len(slides), total_slides, final_text, next_line, handle))
            kinds.append("final")
        except Exception as e:
            logger.warning("Challenge slide failed: %s", e)

    if not slides:
        raise RuntimeError("No PDF slides could be rendered")

    c = canvas.Canvas(out_pdf, pagesize=(page_w, page_h))
    k = page_w / 1080.0
    link_rects = {                                    # (x0, y0, x1, y1) in PDF points, origin bottom-left
        "cover": (72 * k, 22 * k, 700 * k, 70 * k),
        "step": (300 * k, 30 * k, 780 * k, 74 * k),
        "final": (56 * k, 88 * k, 1000 * k, 134 * k),
    }
    for img, kind in zip(slides, kinds):
        tmp = _save_pil_to_tempfile(img, suffix=".png")
        try:
            c.drawImage(tmp, 0, 0, width=page_w, height=page_h)
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass
        try:
            c.linkURL(_WEBSITE_URL, link_rects[kind], relative=0)    # the website text is clickable in the PDF
        except Exception:
            pass
        c.showPage()

    caption_text: Optional[str] = caption
    # --- social caption record (skipped when daily_workflow.py already prepared the caption) ---
    if os.environ.get("TUTORIAL_PREPARED_CAPTION") != "1":
        try:
            generated_caption, caption_model = generate_share_caption_gemini(
                topic=topic, explanations=explanations, gemini_api_key=gemini_api_key, gemini_model=gemini_model)
            caption_text = caption or generated_caption
        except Exception as e:
            logger.warning("Caption generation failed: %s", e)
            caption_text = caption or (f"{topic} | A practical tutorial with clear examples and step-by-step guidance. "
                                       f"#Python #Tutorial #Learning #Programming #Coding")
            caption_model = "fallback"
        try:
            captions_path = captions_json_path or str((Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd()) / "captions.json")
            save_caption_record(captions_path, {
                "topic": topic, "pdf_name": Path(out_pdf).name,
                "created_time": datetime.now().isoformat(timespec="seconds"),
                "caption": caption_text, "model": caption_model})
            logger.info("Caption saved to %s", captions_path)
        except Exception as e:
            logger.warning("Failed to write caption JSON: %s", e)
    else:
        logger.info("Prepared caption in use: skipping the Gemini caption inside the PDF step.")

    try:
        c.save()
        logger.info("PDF saved: %s (%d slides)", out_pdf, len(slides))
    except Exception as e:
        logger.error("Error saving PDF %s: %s", out_pdf, e)
        raise

    # daily_workflow.py (TUTORIAL_PREPARED_CAPTION=1) exports <N>_pdf_ready_tutorial.pdf + .txt itself after the
    # inspector, so exporting here as well would put a second copy in Yt_Outputs and post the carousel twice.
    if export_to_source_dir and os.environ.get("TUTORIAL_PREPARED_CAPTION") != "1":
        export_caption = (caption_text
                          or os.environ.get("TUTORIAL_CAPTION_TEXT", "").strip()
                          or f"{topic} | A practical tutorial with clear examples and step-by-step guidance. "
                             f"#Python #Tutorial #Learning #Programming #Coding")
        export_pdf_with_caption(out_pdf, export_caption, export_dir)

    if matching_image_paths:
        try:
            cleanup_generated_resources(matching_image_paths)
        except Exception as e:
            logger.warning("Failed to remove matching old images after export: %s", e)

    if delete_assets_after:
        try:
            if code_image_dir and os.path.isdir(code_image_dir):
                shutil.rmtree(code_image_dir, ignore_errors=True)
        except Exception as e:
            logger.warning("Failed to delete asset folder %s: %s", code_image_dir, e)

    try:
        cleanup_matching_prefix_folders(str(Path(out_pdf).resolve().parent), f"{slugify(topic)}_old_images_backup_")
    except Exception as e:
        logger.warning("Failed to clean backup folders for %s: %s", topic, e)

    return out_pdf


# --- Export PDF pages to PNGs ---

def export_pdf_pages_to_pngs(
    pdf_path: str,
    out_dir: str,
    target_size: Tuple[int, int] = (1080, 1920),
    dpi: int = 200,
    poppler_path: Optional[str] = None,
    cleanup_after_export_paths: Optional[List[str]] = None,
) -> List[str]:
    """
    Export each PDF page to a PNG file sized near target_size.
    Tries pdf2image first, otherwise falls back to PyMuPDF.
    """
    os.makedirs(out_dir, exist_ok=True)
    out_files = []
    logger.info("Exporting PDF to PNGs: %s -> %s (target %s)", pdf_path, out_dir, target_size)

    e_pdf2 = None
    try:
        from pdf2image import convert_from_path
        pil_pages = convert_from_path(pdf_path, dpi=dpi, poppler_path=poppler_path)
        for i, pg in enumerate(pil_pages):
            target_w, target_h = target_size
            pg = pg.convert("RGBA")
            scale = min(target_w / max(1, pg.size[0]), target_h / max(1, pg.size[1]))
            new_w = int(pg.size[0] * scale)
            new_h = int(pg.size[1] * scale)
            pg = pg.resize((new_w, new_h), Image.LANCZOS)
            canvas_img = Image.new("RGBA", (target_w, target_h), (255, 255, 255, 255))
            canvas_img.paste(pg, ((target_w - new_w) // 2, (target_h - new_h) // 2), pg)
            out_fp = os.path.join(out_dir, f"page_{i + 1:03d}.png")
            canvas_img.convert("RGB").save(out_fp, format="PNG")
            out_files.append(out_fp)
        logger.info("Exported %d PNGs via pdf2image", len(out_files))
        cleanup_generated_resources(cleanup_after_export_paths)
        try:
            pdf_root = str(Path(pdf_path).resolve().parent)
            pdf_stem = Path(pdf_path).stem
            cleanup_matching_prefix_folders(pdf_root, f"{pdf_stem}_old_images_backup_")
        except Exception as e:
            logger.warning("Failed to clean backup folders after export for %s: %s", pdf_path, e)
        return out_files
    except Exception as e_pdf2_exc:
        e_pdf2 = e_pdf2_exc
        logger.debug("pdf2image conversion failed or not available: %s", e_pdf2)

    try:
        import fitz  # PyMuPDF
        doc = fitz.open(pdf_path)
        for i in range(len(doc)):
            page = doc.load_page(i)
            rect = page.rect
            page_w, page_h = rect.width, rect.height
            zoom_x = target_size[0] / max(1, page_w)
            zoom_y = target_size[1] / max(1, page_h)
            zoom = min(zoom_x, zoom_y)
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            canvas_img = Image.new("RGB", (target_size[0], target_size[1]), (255, 255, 255))
            x = (target_size[0] - img.width) // 2
            y = (target_size[1] - img.height) // 2
            canvas_img.paste(img, (x, y))
            out_fp = os.path.join(out_dir, f"page_{i + 1:03d}.png")
            canvas_img.save(out_fp)
            out_files.append(out_fp)
        doc.close()
        logger.info("Exported %d PNGs via PyMuPDF", len(out_files))
        cleanup_generated_resources(cleanup_after_export_paths)
        try:
            pdf_root = str(Path(pdf_path).resolve().parent)
            pdf_stem = Path(pdf_path).stem
            cleanup_matching_prefix_folders(pdf_root, f"{pdf_stem}_old_images_backup_")
        except Exception as e:
            logger.warning("Failed to clean backup folders after export for %s: %s", pdf_path, e)
        return out_files
    except Exception as e_fitz:
        logger.error(
            "Failed to export PDF pages to PNGs: pdf2image error: %s; pymupdf error: %s",
            e_pdf2 if 'e_pdf2' in locals() else None,
            e_fitz,
        )
        raise RuntimeError(f"Failed to export PDF pages to PNGs: {e_fitz!r}")