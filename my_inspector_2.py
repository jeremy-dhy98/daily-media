import os
import json
import shutil
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter, ImageOps

# ------------------------------
# MoviePy / FFmpeg setup
# ------------------------------
try:
    import moviepy.config as _mpcfg
    try:
        _mpcfg.IMAGEMAGICK_BINARY = r"C:\Program Files\ImageMagick-7.1.1-Q16-HDRI\magick.exe"
    except Exception:
        os.environ["IMAGEMAGICK_BINARY"] = r"C:\Program Files\ImageMagick-7.1.1-Q16-HDRI\magick.exe"
except Exception:
    os.environ["IMAGEMAGICK_BINARY"] = r"C:\Program Files\ImageMagick-7.1.1-Q16-HDRI\magick.exe"

try:
    from moviepy import (
        AudioFileClip,
        ColorClip,
        CompositeVideoClip,
        VideoFileClip,
        ImageSequenceClip,
    )
except ImportError:
    from moviepy.video.VideoClip import ColorClip, VideoFileClip, ImageSequenceClip
    from moviepy.audio.io.AudioFileClip import AudioFileClip
    from moviepy.video.compositing.CompositeVideoClip import CompositeVideoClip


# ------------------------------
# Helpers
# ------------------------------
def _crop_to_aspect(clip, target_size):
    tw, th = target_size
    target_ratio = tw / th
    w, h = clip.size
    current_ratio = w / h

    if current_ratio > target_ratio:
        # Too wide -> crop left/right
        new_w = h * target_ratio
        x1 = (w - new_w) / 2
        x2 = x1 + new_w
        y1, y2 = 0, h
    else:
        # Too tall -> crop top/bottom
        new_h = w / target_ratio
        y1 = (h - new_h) / 2
        y2 = y1 + new_h
        x1, x2 = 0, w

    if hasattr(clip, "cropped"):
        clip = clip.cropped(x1=x1, y1=y1, x2=x2, y2=y2)
    else:
        clip = clip.crop(x1=x1, y1=y1, x2=x2, y2=y2)

    if hasattr(clip, "resized"):
        return clip.resized((tw, th))
    return clip.resize(newsize=(tw, th))


def _pad_to_aspect(clip, target_size, bg_color=(0, 0, 0)):
    tw, th = target_size
    scale = min(tw / clip.w, th / clip.h)

    if hasattr(clip, "resized"):
        content = clip.resized(scale)
    else:
        content = clip.resize(scale)

    bg = ColorClip(size=target_size, color=bg_color, duration=clip.duration)

    if hasattr(content, "with_position"):
        content = content.with_position("center")
    else:
        content = content.set_position("center")

    return CompositeVideoClip([bg, content])


def _fit_to_aspect(clip, target_size, bg_color=(0, 0, 0)):
    """
    Keep the entire source video visible inside the target frame.
    This is the correct choice when the source already contains important
    explanations/text near the edges and cropping would hide content.
    """
    tw, th = target_size
    scale = min(tw / clip.w, th / clip.h)

    if hasattr(clip, "resized"):
        content = clip.resized(scale)
    else:
        content = clip.resize(scale)

    bg = ColorClip(size=target_size, color=bg_color, duration=clip.duration)

    if hasattr(content, "with_position"):
        content = content.with_position("center")
    else:
        content = content.set_position("center")

    return CompositeVideoClip([bg, content])


def _youtube_blur_fill(clip, target_size, blur_radius=28, bg_color=(0, 0, 0)):
    """
    Build a YouTube-friendly frame:
    1) Make a blurred full-frame background from the source video
    2) Put the full source video on top, fit to the frame without cropping
    """
    tw, th = target_size

    # Background: scale to cover the whole frame, then center-crop to target size
    scale = max(tw / clip.w, th / clip.h)

    if hasattr(clip, "resized"):
        bg = clip.resized(scale)
    else:
        bg = clip.resize(scale)

    w, h = bg.size
    x1 = max(0, int((w - tw) / 2))
    y1 = max(0, int((h - th) / 2))
    x2 = x1 + tw
    y2 = y1 + th

    if hasattr(bg, "cropped"):
        bg = bg.cropped(x1=x1, y1=y1, x2=x2, y2=y2)
    else:
        bg = bg.crop(x1=x1, y1=y1, x2=x2, y2=y2)

    def _blur_frame(frame):
        img = Image.fromarray(frame)
        img = img.filter(ImageFilter.GaussianBlur(radius=blur_radius))
        return np.array(img)

    # Apply blur frame-by-frame inside MoviePy's pipeline
    if hasattr(bg, "image_transform"):
        bg = bg.image_transform(_blur_frame)
    else:
        # fallback for older builds if needed
        bg = bg.fl_image(_blur_frame)

    # Foreground: full source video visible, aspect preserved
    fg = _fit_to_aspect(clip, target_size, bg_color=bg_color)

    return CompositeVideoClip([bg, fg], size=target_size)


def _resample_method():
    return Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS


def _resize_frame_to_youtube_canvas(frame, target_size, mode="crop"):
    """
    Resize one frame to a standard YouTube canvas without stretching.

    mode:
      - "crop": fill the frame completely by center-cropping while preserving aspect ratio
      - "fit": keep the entire frame visible with black padding
      - "youtube_blur": keep the entire frame visible over a blurred background
    """
    target_w, target_h = target_size
    img = Image.fromarray(frame).convert("RGB")
    resample = _resample_method()

    if mode == "crop":
        # Preserves aspect ratio, then crops edges to fill the exact YouTube canvas.
        out = ImageOps.fit(img, (target_w, target_h), method=resample, centering=(0.5, 0.5))
        return np.array(out)

    if mode == "youtube_blur":
        # Background is scaled to fill the canvas, foreground is kept fully visible.
        bg = ImageOps.fit(img, (target_w, target_h), method=resample, centering=(0.5, 0.5))
        blur_radius = max(16, int(min(target_w, target_h) * 0.02))
        bg = bg.filter(ImageFilter.GaussianBlur(radius=blur_radius))

        fg_max_w = int(target_w * 0.97)
        fg_max_h = int(target_h * 0.97)
        fg = ImageOps.contain(img, (fg_max_w, fg_max_h), method=resample)

        canvas = bg.copy()
        x = (target_w - fg.size[0]) // 2
        y = (target_h - fg.size[1]) // 2
        canvas.paste(fg, (x, y))
        return np.array(canvas)

    # "fit" or any other mode: preserve the full frame with padding.
    fg = ImageOps.contain(img, (target_w, target_h), method=resample)
    canvas = Image.new("RGB", (target_w, target_h), (0, 0, 0))
    x = (target_w - fg.size[0]) // 2
    y = (target_h - fg.size[1]) // 2
    canvas.paste(fg, (x, y))
    return np.array(canvas)


def _with_duration_compat(clip, duration):
    if hasattr(clip, "with_duration"):
        return clip.with_duration(duration)
    if hasattr(clip, "set_duration"):
        return clip.set_duration(duration)
    return clip


def _with_audio_compat(clip, audio_clip):
    if hasattr(clip, "with_audio"):
        return clip.with_audio(audio_clip)
    if hasattr(clip, "set_audio"):
        return clip.set_audio(audio_clip)
    return clip


def _load_latest_caption(captions_file: Path) -> str:
    """
    Read captions.json from the script folder and return the caption field
    from the most recently added item.

    Expected format:
      [
        {
          "topic": "...",
          "pdf_name": "...",
          "created_time": "...",
          "caption": "...",
          "model": "..."
        },
        ...
      ]
    """
    try:
        data = json.loads(captions_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Failed to read captions file: {captions_file}") from exc

    if not isinstance(data, list) or not data:
        raise ValueError("captions.json must contain a non-empty JSON array")

    latest_item = data[-1]
    if not isinstance(latest_item, dict):
        raise ValueError("Latest captions item is not a JSON object")

    caption = str(latest_item.get("caption", "")).strip()
    if not caption:
        raise ValueError("Latest item in captions.json has an empty 'caption' field")

    return caption


def _export_caption_file(caption_text: str, media_path: Path, dest_dir: Path = None) -> Path:
    """
    Save the caption beside the rendered media using the same numbered stem.
    Example:
      12_tiktok_ready_tutorial.mp4
      12_tiktok_ready_tutorial.txt
    """
    if dest_dir is None:
        dest_dir = YT_OUTPUTS_DIR

    dest_dir.mkdir(parents=True, exist_ok=True)
    caption_path = dest_dir / f"{media_path.stem}.txt"
    caption_path.write_text(caption_text + "\n", encoding="utf-8")
    return caption_path


# ------------------------------
# Desktop output numbering
# ------------------------------
YT_OUTPUTS_DIR = Path(r"C:\Users\Jeremy\Desktop\Yt_Outputs")
YT_COUNTER_FILE = YT_OUTPUTS_DIR / "yt_output_counter.txt"


def _read_output_counter(counter_file: Path = YT_COUNTER_FILE) -> int:
    try:
        return int(counter_file.read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def _write_output_counter(value: int, counter_file: Path = YT_COUNTER_FILE) -> None:
    counter_file.parent.mkdir(parents=True, exist_ok=True)
    counter_file.write_text(str(value), encoding="utf-8")


def _reserve_next_batch_number(counter_file: Path = YT_COUNTER_FILE) -> int:
    """
    Reserve the next batch number once, so both outputs from the same run
    share the same prefix.
    """
    current = _read_output_counter(counter_file)
    next_num = current + 1
    _write_output_counter(next_num, counter_file)
    return next_num


def _move_rendered_output(rendered_path: Path, base_name: str, batch_num: int, dest_dir: Path = YT_OUTPUTS_DIR) -> Path:
    """
    Move the rendered file to the desktop outputs folder using the same
    batch number for both outputs from one run.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)

    safe_name = Path(base_name).stem.replace(" ", "_").replace("-", "_")
    final_path = dest_dir / f"{batch_num}_{safe_name}{rendered_path.suffix}"

    # If a file with this exact name already exists, add a suffix instead of overwriting.
    if final_path.exists():
        suffix = 1
        while True:
            candidate = dest_dir / f"{batch_num}_{safe_name}_{suffix}{rendered_path.suffix}"
            if not candidate.exists():
                final_path = candidate
                break
            suffix += 1

    shutil.move(str(rendered_path), str(final_path))
    return final_path


def make_variant(
    source_path,
    out_path,
    target_size=(1920, 1080),
    mode="crop",
    fps=30,
    preset="slow",
    crf=16,
    bitrate=None,
    audio_bitrate="192k",
    h264_level=None,
    volume_factor=5.0,
    batch_num=None,
    caption_text="",
):
    clip = VideoFileClip(source_path)

    video = None
    try:
        render_fps = int(fps or round(getattr(clip, "fps", None) or 30))

        # Stream-process frames instead of storing the whole video in memory.
        frame_fn = lambda frame: _resize_frame_to_youtube_canvas(frame, target_size, mode=mode)

        if hasattr(clip, "image_transform"):
            video = clip.image_transform(frame_fn)
        else:
            # Older MoviePy builds
            video = clip.fl_image(frame_fn)

        # Preserve the original duration.
        if hasattr(video, "with_duration"):
            video = video.with_duration(clip.duration)
        elif hasattr(video, "set_duration"):
            video = video.set_duration(clip.duration)

        # Attach original audio if present.
        if clip.audio is not None:
            if hasattr(video, "with_audio"):
                video = video.with_audio(clip.audio)
            else:
                video = video.set_audio(clip.audio)

        # Volume boost if needed
        if hasattr(video, "multiply_volume"):
            video = video.multiply_volume(volume_factor)
        elif hasattr(video, "volumex"):
            video = video.volumex(volume_factor)

        out_path = Path(out_path)
        ffmpeg_params = [
            "-crf", str(crf),
            "-movflags", "+faststart",
            "-pix_fmt", "yuv420p",
            "-profile:v", "high",
        ]
        if h264_level:
            ffmpeg_params.extend(["-level", str(h264_level)])

        video.write_videofile(
            str(out_path),
            codec="libx264",
            fps=render_fps,
            preset=preset,
            bitrate=bitrate,
            audio_codec="aac",
            audio_bitrate=audio_bitrate,
            audio_fps=48000,
            ffmpeg_params=ffmpeg_params,
            threads=os.cpu_count() or 4,
            logger="bar",
        )

        if batch_num is None:
            batch_num = _reserve_next_batch_number()

        final_path = _move_rendered_output(out_path, out_path.stem, batch_num, YT_OUTPUTS_DIR)
        caption_path = _export_caption_file(caption_text, final_path, YT_OUTPUTS_DIR)

        print(f"[SAVED] {final_path}")
        print(f"[CAPTION] {caption_path}")

    finally:
        try:
            if video is not None:
                video.close()
        except Exception:
            pass
        clip.close()


# ----
# Paths / settings
# ----
SCRIPT_DIR = Path(__file__).resolve().parent
CAPTIONS_JSON = SCRIPT_DIR / "captions.json"

# Keep the source video path relative to this script folder.
vid_path = SCRIPT_DIR / "tiktok_tutorial.mp4"
# vid_path = SCRIPT_DIR / "tiktok_tutorial_exlanatory.mp4"

# High-quality export canvases
VERTICAL_TARGET = (1440, 2560)    # 9:16
LANDSCAPE_TARGET = (3840, 2160)   # 16:9, 4K master for YouTube
SQUARE_TARGET = (1440, 1440)       # 1:1
INSTA_TARGET = (1440, 1800)       # 4:5

# Export both variants
EXPORT_PRESETS = {
    "vertical": {
        "target_size": VERTICAL_TARGET,
        "mode": "crop",       # use "youtube_blur" if there is important text near edges
        "out_path": "tiktok_ready_tutorial.mp4",
        "fps": 30,
        "preset": "slow",
        "crf": 16,
        "bitrate": "16M",
        "audio_bitrate": "192k",
        "h264_level": "5.0",
    },
    "landscape": {
        "target_size": LANDSCAPE_TARGET,
        "mode": "youtube_blur",  # full content visible + blurred background fill
        "out_path": "youtube_ready_tutorial.mp4",
        "fps": 30,
        "preset": "slow",
        "crf": 14,
        "bitrate": "25M",
        "audio_bitrate": "192k",
        "h264_level": "5.1",
    },
}


# ----
# Exports
# ----
if not CAPTIONS_JSON.exists():
    raise FileNotFoundError(f"Could not find captions.json at: {CAPTIONS_JSON}")

latest_caption = _load_latest_caption(CAPTIONS_JSON)
batch_num = _reserve_next_batch_number()

for variant_name, settings in EXPORT_PRESETS.items():
    print(f"[INFO] Rendering {variant_name} variant as batch #{batch_num}...")
    make_variant(
        source_path=vid_path,
        out_path=settings["out_path"],
        target_size=settings["target_size"],
        mode=settings["mode"],
        fps=settings.get("fps", 30),
        preset=settings.get("preset", "slow"),
        crf=settings.get("crf", 16),
        bitrate=settings.get("bitrate"),
        audio_bitrate=settings.get("audio_bitrate", "192k"),
        h264_level=settings.get("h264_level"),
        volume_factor=5.0,
        batch_num=batch_num,
        caption_text=latest_caption,
    )

print("[DONE] All exports completed.")
