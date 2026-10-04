"""2.5D "parallax" motion for still pictures: a small depth model (Depth Anything V2 small, ONNX, CPU) estimates
what is near and far, then the camera glides into the picture so the foreground moves more than the background.
Looks much more like video than a flat zoom. Any failure returns None and the caller falls back to Ken Burns."""
from __future__ import annotations

import logging
import os
import random
import subprocess
import threading
from pathlib import Path

log = logging.getLogger("purffle")

MODEL_URLS = [
    "https://huggingface.co/onnx-community/depth-anything-v2-small/resolve/main/onnx/model_quantized.onnx",
    "https://huggingface.co/onnx-community/depth-anything-v2-small/resolve/main/onnx/model.onnx",
]
CACHE = Path(os.getenv("PURFFLE_MODEL_CACHE", Path.home() / ".cache" / "purffle-depth"))
_lock = threading.Lock()
_session = None
_failed = False


def _model():
    """Load (downloading once) the depth model; None if unavailable."""
    global _session, _failed
    with _lock:
        if _session is not None or _failed:
            return _session
        try:
            import onnxruntime as ort
            from .utils import download
            CACHE.mkdir(parents=True, exist_ok=True)
            path = None
            for url in MODEL_URLS:
                p = CACHE / url.rsplit("/", 1)[-1]
                if not p.exists():
                    try:
                        download(url, p, timeout=60, max_bytes=200 * 1024 * 1024)
                    except Exception as e:
                        log.warning("Depth model download failed (%s): %s", p.name, str(e)[:120])
                        continue
                path = p
                break
            if not path:
                raise RuntimeError("no depth model available")
            so = ort.SessionOptions()
            so.intra_op_num_threads = 2
            _session = ort.InferenceSession(str(path), so, providers=["CPUExecutionProvider"])
            log.info("Parallax: depth model ready (%s)", path.name)
        except Exception as e:
            _failed = True
            log.warning("Parallax disabled (%s); using normal zoom", str(e)[:160])
        return _session


def depth_map(img_rgb):
    """img_rgb: HxWx3 uint8 -> HxW float32 in 0..1, 1 = nearest. None on failure."""
    import cv2
    import numpy as np
    sess = _model()
    if sess is None:
        return None
    inp = sess.get_inputs()[0]
    size = 518
    x = cv2.resize(img_rgb, (size, size), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    x = (x - np.array([0.485, 0.456, 0.406], np.float32)) / np.array([0.229, 0.224, 0.225], np.float32)
    x = x.transpose(2, 0, 1)[None]
    with _lock:  # one inference at a time (the runner has few cores)
        out = sess.run(None, {inp.name: x})[0]
    d = np.squeeze(out).astype(np.float32)
    d = cv2.resize(d, (img_rgb.shape[1], img_rgb.shape[0]), interpolation=cv2.INTER_CUBIC)
    lo, hi = np.percentile(d, 2), np.percentile(d, 98)
    if hi - lo < 1e-6:
        return None
    d = np.clip((d - lo) / (hi - lo), 0, 1)  # Depth Anything outputs relative inverse depth: larger = nearer
    return cv2.GaussianBlur(d, (0, 0), sigmaX=max(3, img_rgb.shape[1] / 200))


def render(image: Path, out: Path, W: int, H: int, fps: int, seconds: float, enc_args: list[str],
           ffmpeg_bin: str, grade_vf: str = "", depth=None) -> Path | None:
    """Write an MP4 segment with a parallax camera move over `image`. Returns None if parallax isn't possible."""
    try:
        import cv2
        import numpy as np
        from PIL import Image, ImageOps
        frames = max(2, round(seconds * fps))
        m = 1.18  # margin so the move never shows edges
        big = ImageOps.fit(Image.open(image).convert("RGB"), (int(W * m), int(H * m)), Image.LANCZOS)
        src = np.asarray(big)
        d = depth if depth is not None else depth_map(src)
        if d is None:
            return None
        h, w = src.shape[:2]
        cx, cy = w / 2, h / 2
        ys, xs = np.mgrid[0:H, 0:W].astype(np.float32)
        ox, oy = (w - W) / 2, (h - H) / 2
        # random gentle move: push-in plus a small sideways/vertical drift
        dirx, diry = random.choice([(-1, 0), (1, 0), (0, -1), (-0.6, -0.6), (0.6, -0.6)])
        amp = 0.035 * W
        zoom = random.uniform(0.05, 0.09)
        bgr = cv2.cvtColor(src, cv2.COLOR_RGB2BGR)
        cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
               "-s", f"{W}x{H}", "-r", str(fps), "-i", "-"]
        if grade_vf:
            cmd += ["-vf", grade_vf.lstrip(",")]
        cmd += [*enc_args, "-frames:v", str(frames), str(out)]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        for i in range(frames):
            t = i / (frames - 1)
            e = t * t * (3 - 2 * t)  # ease in/out
            s = 1 + zoom * e
            # sample position in the big image for each output pixel; near pixels (d~1) shift more
            bx = (xs + ox - cx) / s + cx
            by = (ys + oy - cy) / s + cy
            dd = cv2.remap(d, bx, by, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
            shift = (e - 0.5) * amp
            mapx = bx - dirx * shift * (0.25 + dd)
            mapy = by - diry * shift * (0.25 + dd)
            frame = cv2.remap(bgr, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="ignore")
        if proc.wait() != 0:
            raise RuntimeError(err[-300:])
        return out
    except Exception as e:
        log.warning("Parallax failed for %s (%s); using normal zoom", Path(image).name, str(e)[:160])
        return None
