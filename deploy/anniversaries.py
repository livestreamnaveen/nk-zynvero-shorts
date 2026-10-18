"""Gaming anniversaries: on a famous game's or console's release day, that subject goes out as a Short.

Interest in a subject peaks around its anniversary (people search it, news sites and bigger channels post about it),
so a Short published ON that day rides the wave. The dates below are well-documented first releases; every Short is
still checked against its Wikipedia article by the normal accuracy checks before it is uploaded.
Runs daily from gh_actions_run.py: an anniversary 0-2 days away gets a dated line in topics.txt for that exact day
(placed at the top, so it is made first), unless the subject was already made in the last 90 days."""
from __future__ import annotations

import logging
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402

log = logging.getLogger("purffle")

# (month, day, year, subject + hook). Keep the subject first - it is how the Wikipedia article is found.
ANNIVERSARIES = [
    (7, 15, 1983, "Famicom: how Nintendo's first home console launched in Japan and later became the NES"),
    (10, 18, 1985, "Nintendo Entertainment System: the 1985 New York test launch that rescued home video games"),
    (9, 13, 1985, "Super Mario Bros.: the 1985 game that saved the home console business"),
    (2, 21, 1986, "The Legend of Zelda: the 1986 game that let players save their adventure"),
    (4, 21, 1989, "Game Boy: how a black-and-green handheld beat colour rivals"),
    (11, 21, 1990, "Super Famicom: the console war that followed its 1990 launch in Japan"),
    (6, 23, 1991, "Sonic the Hedgehog: why Sega created a mascot to beat Mario"),
    (12, 3, 1994, "PlayStation: how Sony's first console was born from a broken Nintendo deal"),
    (2, 27, 1996, "Pokemon Red and Green: the 1996 games that started Pokemon"),
    (6, 23, 1996, "Nintendo 64: the console with the strange three-handled controller"),
    (11, 21, 1998, "The Legend of Zelda: Ocarina of Time: why it is called one of the greatest games ever made"),
    (11, 27, 1998, "Dreamcast: Sega's last console and why it was discontinued so soon"),
    (3, 4, 2000, "PlayStation 2: how it became the best-selling console of all time"),
    (11, 15, 2001, "Xbox: why Microsoft entered the console business"),
    (10, 26, 2004, "Grand Theft Auto: San Andreas: how it became the best-selling PlayStation 2 game"),
    (11, 19, 2006, "Wii: how motion controls brought non-gamers to video games"),
    (11, 18, 2011, "Minecraft: how a one-person project became the best-selling video game"),
    (3, 3, 2017, "Nintendo Switch: the hybrid console that rescued Nintendo after the Wii U"),
    (5, 22, 1980, "Pac-Man: how a pizza with a slice missing became gaming's first mascot"),
    (7, 9, 1981, "Donkey Kong: the 1981 arcade game where Mario first appeared"),
    (12, 10, 1993, "Doom: the 1993 game that made first-person shooters famous"),
    (9, 23, 1889, "Nintendo: how a Kyoto playing-card company founded in 1889 became a video game giant"),
]


def norm(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", s.split(":")[0].lower()))


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    os.chdir(ROOT)
    load_env()
    s = Settings.from_env()
    today = datetime.now(ZoneInfo(s.timezone or "Asia/Kolkata")).date()
    p = Path(s.topics_file)
    lines = p.read_text(encoding="utf-8").splitlines()
    present = {norm(l.split(" ", 1)[1]) for l in lines if l.startswith("@") and " " in l}
    recent = " || ".join((r.get("title") or "") + " " + (r.get("subject") or "")
                         for r in History(s.data_path / "history.db").recent(270)).lower()  # ~90 days at 3/day
    added = []
    for month, day, year, line in ANNIVERSARIES:
        for ahead in range(0, 3):
            d = today + timedelta(days=ahead)
            if (d.month, d.day) != (month, day):
                continue
            years = d.year - year
            subject = norm(line)
            if subject in present or subject in recent:
                log.info("Anniversary: %s (%d years) - already planned or made recently", line.split(":")[0], years)
                continue
            added.append(f"@{d.isoformat()} {line} - {years} years ago this week (gaming history)")
    if not added:
        return 0
    at = 0
    while at < len(lines) and (lines[at].startswith("#") or not lines[at].strip()):
        at += 1
    lines[at:at] = ["# anniversary (made on the day itself):"] + added
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for a in added:
        log.info("Anniversary planned: %s", a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
