"""Nudity check for every picture and clip that goes into a video, and for the finished video before upload.

Dec 2026: a Wikimedia Commons photo titled just "Mega Man (...)" was a nude photo; it became the opening frame of a
Short (and was animated by the moving-opening feature). Keyword filters cannot catch a harmless file name, so every
image is checked with NudeNet (open-source, runs on the CPU in ~0.02 s, model shipped with the package).

is_unsafe(path) -> (True, reason) for a picture/frame showing exposed nudity (or underwear-level coverage, which a
general-audience channel should not show either). If NudeNet is not installed the check is skipped with a warning,
except for the final pre-upload check, which then refuses to call the video safe unless SAFETY_REQUIRED=false.
"""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("purffle")

EXPOSED = {"FEMALE_BREAST_EXPOSED", "FEMALE_GENITALIA_EXPOSED", "MALE_GENITALIA_EXPOSED", "BUTTOCKS_EXPOSED",
           "ANUS_EXPOSED"}
UNDERWEAR = {"FEMALE_GENITALIA_COVERED", "ANUS_COVERED"}  # bikini / underwear level: not for this channel either
_detector = None
_lock = threading.Lock()
_missing = False


def _get():
    global _detector, _missing
    with _lock:
        if _detector is None and not _missing:
            try:
                from nudenet import NudeDetector
                _detector = NudeDetector()
            except Exception as e:  # not installed / model problem
                _missing = True
                log.warning("Nudity check unavailable (%s) - install nudenet", str(e)[:120])
        return _detector


def available() -> bool:
    return _get() is not None


def _hits(path: Path | str) -> list[tuple[str, float]]:
    """(class, score) of every exposed / underwear-level detection in one picture."""
    det = _get()
    if det is None:
        return []
    try:
        with _lock:  # the ONNX session is shared between scene threads
            found = det.detect(str(path))
    except Exception as e:
        log.warning("Nudity check failed on %s (%s)", Path(path).name, str(e)[:100])
        return []
    return [(f.get("class", ""), float(f.get("score") or 0)) for f in found
            if f.get("class", "") in EXPOSED | UNDERWEAR]


def is_unsafe(path: Path | str) -> tuple[bool, str]:
    """Strict check for source pictures/clips: a false alarm only means another picture is used."""
    thr = float(os.getenv("NSFW_THRESHOLD") or 0.35)
    for cls, score in _hits(path):
        if (cls in EXPOSED and score >= thr) or (cls in UNDERWEAR and score >= max(thr, 0.5)):
            return True, f"{cls} {score:.2f}"
    return False, ""


def frames(video: Path, every: float, ffmpeg_bin: str = "ffmpeg") -> list[Path]:
    """Frames of a video, one every `every` seconds, as JPEGs in a temp folder."""
    out = Path(tempfile.mkdtemp(prefix="safety_"))
    subprocess.run([ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video),
                    "-vf", f"fps=1/{every},scale=480:-2", str(out / "f%04d.jpg")], check=False)
    return sorted(out.glob("f*.jpg"))


def media_unsafe(path: Path, kind: str, ffmpeg_bin: str = "ffmpeg") -> tuple[bool, str]:
    """One scene's picture or clip (clips: a frame every second)."""
    if kind == "video":
        for fr in frames(path, 1.0, ffmpeg_bin):
            bad, why = is_unsafe(fr)
            if bad:
                return True, f"{why} at {fr.stem}"
        return False, ""
    return is_unsafe(path)


def video_unsafe(video: Path, ffmpeg_bin: str = "ffmpeg") -> tuple[bool, str]:
    """Final check of the rendered video before upload: a frame every 0.5 s (the opening is animated)."""
    if not available():
        if (os.getenv("SAFETY_REQUIRED") or "true").lower() == "true":
            return True, "nudity check not installed (pip install nudenet)"
        return False, ""
    # A failure here cancels the upload, so one weak hit on a single frame (cosplay, a game pad, temple
    # carvings scored 0.4-0.6 in the Dec 2026 scan) must not block it. Real nudity scores high (the Mega Man
    # photo: 0.67) or shows on several frames (an animated opening lasts 2-3 s = 4-6 frames).
    strong = float(os.getenv("NSFW_FINAL_STRONG") or 0.6)
    thr = float(os.getenv("NSFW_THRESHOLD") or 0.35)
    weak = []
    for fr in frames(video, 0.5, ffmpeg_bin):
        for cls, score in _hits(fr):
            if cls in EXPOSED and score >= strong:
                return True, f"{cls} {score:.2f} in frame {fr.stem}"
            if (cls in EXPOSED and score >= thr) or (cls in UNDERWEAR and score >= 0.75):
                weak.append(f"{cls} {score:.2f} in frame {fr.stem}")
                break
    if len(weak) >= 2:
        return True, "; ".join(weak[:3])
    if weak:
        log.warning("Single weak nudity hit ignored: %s", weak[0])
    return False, ""
