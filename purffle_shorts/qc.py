"""Automatic quality check of a rendered video before it is uploaded.

One ffmpeg pass measures black frames, frozen picture, brightness and silent gaps in the voiceover. A video that
fails is skipped (never uploaded) and the reason is written to the run log and the GitHub run summary."""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import ffmpeg

log = logging.getLogger("purffle")


class QualityError(RuntimeError):
    pass


@dataclass
class Report:
    duration: float = 0.0
    black: list[tuple[float, float]] = field(default_factory=list)   # (start, length)
    freezes: list[float] = field(default_factory=list)               # lengths
    silences: list[tuple[float, float]] = field(default_factory=list)
    brightness: list[float] = field(default_factory=list)            # mean luma per sampled frame (0-255)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def summary(self) -> str:
        avg = sum(self.brightness) / len(self.brightness) if self.brightness else 0
        return (f"{self.duration:.1f}s, brightness {avg:.0f}/255, black {sum(b for _, b in self.black):.1f}s, "
                f"longest freeze {max(self.freezes, default=0):.1f}s, "
                f"longest silence {max((d for _, d in self.silences), default=0):.1f}s")


def measure(video: Path) -> Report:
    vf = ("fps=6,blackdetect=d=0.5:pix_th=0.10,freezedetect=n=0.003:d=2.5,signalstats,"
          "metadata=print:key=lavfi.signalstats.YAVG")
    cmd = [ffmpeg.ffmpeg_bin(), "-hide_banner", "-nostats", "-i", str(video), "-vf", vf,
           "-af", "silencedetect=n=-45dB:d=2.5", "-f", "null", "-"]
    err = subprocess.run(cmd, capture_output=True, text=True, timeout=600).stderr
    r = Report(duration=ffmpeg.duration(video))
    r.black = [(float(a), float(c)) for a, c in
               re.findall(r"black_start:([\d.]+) black_end:[\d.]+ black_duration:([\d.]+)", err)]
    fstarts = [float(x) for x in re.findall(r"freeze_start: ?([\d.]+)", err)]
    r.freezes = [float(x) for x in re.findall(r"freeze_duration: ?([\d.]+)", err)]
    if len(fstarts) > len(r.freezes):  # frozen until the very end: ffmpeg never prints the end
        r.freezes.append(r.duration - fstarts[-1])
    starts = [float(x) for x in re.findall(r"silence_start: ?(-?[\d.]+)", err)]
    lens = [float(x) for x in re.findall(r"silence_duration: ?([\d.]+)", err)]
    r.silences = list(zip(starts, lens))
    r.brightness = [float(x) for x in re.findall(r"lavfi\.signalstats\.YAVG=([\d.]+)", err)]
    return r


def check(video: Path, *, min_seconds: float = 0, max_seconds: float = 0, scene_kinds: list[str] | None = None,
          end_pad: float = 2.0) -> Report:
    """Raise QualityError if the video should not be uploaded; return the measurements otherwise."""
    r = measure(video)
    p = r.problems
    if min_seconds and r.duration < min_seconds:
        p.append(f"too short ({r.duration:.1f}s < {min_seconds:.0f}s)")
    if max_seconds and r.duration > max_seconds:
        p.append(f"too long ({r.duration:.1f}s > {max_seconds:.0f}s)")
    if any(start < 0.3 and length >= 0.4 for start, length in r.black):
        p.append("starts on a black screen")
    total_black = sum(length for _, length in r.black)
    if total_black > 1.5:
        p.append(f"{total_black:.1f}s of black screen")
    if max(r.freezes, default=0) >= 3.0:
        p.append(f"picture frozen for {max(r.freezes):.1f}s")
    if r.brightness:
        avg = sum(r.brightness) / len(r.brightness)
        dark = sum(1 for y in r.brightness if y < 22) / len(r.brightness)
        if avg < 35:
            p.append(f"too dark overall (brightness {avg:.0f}/255)")
        elif dark > 0.25:
            p.append(f"{dark:.0%} of the video is nearly black")
    # a silent gap inside the voiceover (the last seconds are the end card)
    gaps = [d for s, d in r.silences if s < r.duration - end_pad - 0.5 and d >= 3.0]
    if gaps:
        p.append(f"{max(gaps):.1f}s gap with no voice")
    if scene_kinds:
        gen = sum(1 for k in scene_kinds if k == "generated")
        if gen / len(scene_kinds) > 0.25:
            p.append(f"{gen}/{len(scene_kinds)} scenes had no real picture (plain background)")
    if p:
        raise QualityError("Quality check failed: " + "; ".join(p) + f" [{r.summary()}]")
    log.info("Quality check passed: %s", r.summary())
    return r
