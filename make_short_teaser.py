#!/usr/bin/env python3
"""
make_short_teaser.py
====================
Cuts a short teaser (about 50 seconds + a 3 second end card) from a rendered
tutorial video, so every long lesson gets a matching YouTube Short that points
viewers to the full lesson.

Output (written to --out-dir, which is the folder verse_canvas_updated.py watches):
    <number>_youtube_short_teaser.mp4
    <number>_youtube_short_teaser.json   (title ending in #Shorts, description, tags, kind="short")
    <number>_youtube_short_teaser.txt    (description, read by the uploader as the caption)

Usage:
    python make_short_teaser.py tiktok_tutorial.mp4 --out-dir C:\\...\\Yt_Outputs --number 7 --meta-file youtube_meta_current.json

Exit codes: 0 = created, 2 = error, 3 = source too short for a teaser (skipped on purpose).
Requires ffmpeg + ffprobe on PATH and Pillow.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

W, H = 1080, 1920
CHANNEL_NAME = "CODINGFORFREEDOM"


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def probe(video: Path) -> tuple[float, bool]:
    """Return (duration_seconds, has_audio)."""
    r = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
              "-of", "json", str(video)])
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {r.stderr.strip()[:300]}")
    info = json.loads(r.stdout or "{}")
    duration = float(info.get("format", {}).get("duration", 0) or 0)
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    return duration, has_audio


def _font(size: int):
    from PIL import ImageFont
    for name in ("arialbd.ttf", "Arial Bold.ttf", "DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeuib.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=font) <= max_width:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def make_end_card(path: Path, title: str) -> None:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (W, H), (14, 18, 36))
    d = ImageDraw.Draw(img)
    for y in range(H):                                   # simple vertical gradient
        shade = int(14 + 40 * (y / H))
        d.line([(0, y), (W, y)], fill=(shade, shade + 6, shade + 30))

    big, mid, small = _font(92), _font(64), _font(48)
    y = 520
    for line in _wrap(d, "WATCH THE FULL LESSON", big, W - 160):
        d.text((W // 2, y), line, font=big, fill=(255, 214, 10), anchor="mm")
        y += 110
    y += 40
    for line in _wrap(d, title, mid, W - 200)[:5]:
        d.text((W // 2, y), line, font=mid, fill=(255, 255, 255), anchor="mm")
        y += 82
    d.text((W // 2, H - 380), f"on {CHANNEL_NAME}", font=small, fill=(180, 200, 255), anchor="mm")
    y2 = H - 300
    for line in _wrap(d, "Subscribe for a new Python lesson every day", small, W - 200):
        d.text((W // 2, y2), line, font=small, fill=(180, 200, 255), anchor="mm")
        y2 += 64
    img.save(path)


def build_teaser(src: Path, out: Path, seconds: float, title: str, has_audio: bool) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        card = Path(tmp) / "end_card.png"
        make_end_card(card, title)

        fade_start = max(0.0, seconds - 1.0)
        vf = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,"
              f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps=30,format=yuv420p[v0];"
              f"[1:v]scale={W}:{H},setsar=1,fps=30,format=yuv420p[v1];")
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-t", f"{seconds}", "-i", str(src),
               "-loop", "1", "-t", "3", "-i", str(card)]
        if has_audio:
            af = (f"[0:a]aresample=44100,aformat=channel_layouts=stereo,"
                  f"afade=t=out:st={fade_start}:d=1[a0];")
        else:
            cmd += ["-f", "lavfi", "-t", f"{seconds}", "-i", "anullsrc=r=44100:cl=stereo"]
            af = "[2:a]aresample=44100,aformat=channel_layouts=stereo[a0];"
        cmd += ["-f", "lavfi", "-t", "3", "-i", "anullsrc=r=44100:cl=stereo"]
        tail_audio_index = 2 if has_audio else 3
        af += f"[{tail_audio_index}:a]aresample=44100,aformat=channel_layouts=stereo[a1];"
        graph = vf + af + "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]"
        cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)]
        r = _run(cmd)
        if r.returncode != 0 or not out.exists():
            raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[-600:]}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Create a Short teaser from a tutorial video.")
    ap.add_argument("video")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--number", type=int, required=True, help="counter used in the file name")
    ap.add_argument("--meta-file", default=None, help="youtube_meta_current.json written by daily_workflow.py")
    ap.add_argument("--seconds", type=float, default=50.0, help="length of the teaser clip (default 50)")
    ap.add_argument("--min-source-seconds", type=float, default=90.0,
                    help="skip when the source is shorter than this (it is already short-form)")
    args = ap.parse_args()

    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("[TEASER] ffmpeg/ffprobe not found on PATH.", file=sys.stderr)
        return 2
    try:
        import PIL  # noqa: F401
    except ImportError:
        print("[TEASER] Pillow is not installed (pip install pillow).", file=sys.stderr)
        return 2

    src = Path(args.video)
    out_dir = Path(args.out_dir)
    if not src.exists():
        print(f"[TEASER] Source video not found: {src}", file=sys.stderr)
        return 2

    meta = {}
    if args.meta_file and Path(args.meta_file).exists():
        meta = json.loads(Path(args.meta_file).read_text(encoding="utf-8"))
    title = (meta.get("title") or src.stem.replace("_", " ")).strip()

    try:
        duration, has_audio = probe(src)
        if duration < args.min_source_seconds:
            print(f"[TEASER] Source is {duration:.0f}s (< {args.min_source_seconds:.0f}s): skipping teaser.")
            return 3

        seconds = min(args.seconds, duration - 5)
        stem = f"{args.number}_youtube_short_teaser"
        out_dir.mkdir(parents=True, exist_ok=True)
        part = out_dir / f"{stem}.part.mp4"          # not matched by the uploader until renamed
        final = out_dir / f"{stem}.mp4"

        print(f"[TEASER] Cutting {seconds:.0f}s from {src.name} ({duration:.0f}s total) ...")
        build_teaser(src, part, seconds, title, has_audio)

        hook = (meta.get("hook") or "").strip()
        hashtags = "#shorts #codingforfreedom #python #pythontutorial"
        short_title = title[:90].rstrip() + " #Shorts"
        parts = [short_title, ""]
        if hook:
            parts += [hook, ""]
        parts += [
            f"Watch the full lesson on {CHANNEL_NAME}: {title}", "",
            "A new Python lesson every day. Subscribe so you never miss one.", "",
            hashtags,
        ]
        description = "\n".join(parts) + "\n"

        sidecar = {
            "channel": "python",
            "title": short_title[:100],
            "description": description,
            "tags": (meta.get("tags") or [])[:15] + ["shorts", "python shorts"],
            "playlist": "Python Shorts",
            "kind": "short",
        }
        (out_dir / f"{stem}.json").write_text(json.dumps(sidecar, indent=2, ensure_ascii=False), encoding="utf-8")
        (out_dir / f"{stem}.txt").write_text(description, encoding="utf-8")
        if final.exists():
            final.unlink()
        part.rename(final)                           # the uploader only sees complete files
        print(f"[TEASER] Created {final}")
        return 0
    except Exception as exc:
        print(f"[TEASER] Failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
