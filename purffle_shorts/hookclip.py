"""AI "living photo" for the first scene: the real (Wikimedia Commons) photo of scene 1 is animated into a 3-5 s clip
by the free Wan 2.2 image-to-video demo on Hugging Face (ZeroGPU: a free HF account gets ~5 GPU-minutes a day, so
we use it for HOOK_CLIPS_PER_RUN Shorts per run, default 1). The picture stays the real place - only gentle camera and
natural motion is added. Needs HF_TOKEN (a free read token). Any failure returns None and the normal punch-in is used.
Videos that use it get a disclosure line and YouTube's "altered or synthetic content" flag."""
from __future__ import annotations

import logging
import os
import shutil
import threading
from pathlib import Path

log = logging.getLogger("purffle")
SPACE = os.getenv("HOOK_SPACE") or "zerogpu-aoti/wan2-2-fp8da-aoti-faster"
PROMPT = ("dynamic cinematic drone shot: the camera moves forward and slightly rises toward the subject, clear "
          "visible parallax, with natural motion (drifting clouds, moving sunlight and shadows, birds, mist). The "
          "buildings, carvings and landscape stay exactly the same, no new objects, no people appearing, no text")
DISCLOSURE = "Opening shot: AI-animated from a real photo (Wan 2.2)."
_lock = threading.Lock()
_used = 0
_disabled = False


def available() -> bool:
    from datetime import date
    if date.today().isoformat() < (os.getenv("HOOK_CLIP_FROM") or "2026-11-01"):  # paused to save October's minutes
        return False
    return (os.getenv("HOOK_CLIP") or "false").lower() == "true" and bool(os.getenv("HF_TOKEN")) and not _disabled \
        and _used < int(os.getenv("HOOK_CLIPS_PER_RUN") or 1)


def animate(image: Path, work: Path, seconds: float) -> Path | None:
    """-> path of a short MP4 animated from `image`, or None."""
    global _used, _disabled
    with _lock:
        if not available():
            return None
        _used += 1  # count attempts: the free GPU quota is spent even when a call fails
    try:
        from gradio_client import Client, handle_file
        from PIL import Image, ImageOps
        src = work / "hook_src.jpg"
        ImageOps.fit(Image.open(image).convert("RGB"), (720, 1280), Image.LANCZOS).save(src, quality=92)
        client = Client(SPACE, token=os.getenv("HF_TOKEN"), verbose=False)
        result = client.predict(input_image=handle_file(str(src)), prompt=PROMPT,
                                duration_seconds=float(max(2.0, min(5.0, seconds))), randomize_seed=True,
                                api_name="/generate_video")
        vid = result[0] if isinstance(result, (list, tuple)) else result
        vid = vid.get("video") or vid.get("path") if isinstance(vid, dict) else vid
        if not vid or not Path(vid).exists():
            raise RuntimeError(f"no video returned ({str(result)[:120]})")
        out = work / "hook_clip.mp4"
        shutil.copy(vid, out)
        log.info("Hook clip: scene 1 animated with %s (%.1fs)", SPACE, seconds)
        return out
    except Exception as e:
        msg = str(e)
        if "quota" in msg.lower() or "exceeded" in msg.lower():
            _disabled = True
        log.warning("Hook clip skipped (%s); using the normal punch-in", msg[:200])
        return None
