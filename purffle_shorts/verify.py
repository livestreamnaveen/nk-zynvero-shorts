"""Plain-code accuracy check: every number/year and proper name in a script should appear in the research notes.

AI fact-checkers can miss invented figures, so this is a mechanical second line of defence. Numbers are strict
(an unsupported number means the line is rewritten, else removed); names are only sent for a rewrite.
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("purffle")
NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")
COMMON = {"this", "that", "these", "those", "today", "every", "some", "most", "many", "each", "when", "what",
          "why", "how", "who", "where", "part", "follow", "subscribe", "legend", "according", "scientists",
          "researchers", "historians", "experts", "ancient", "india", "indian", "hindu", "god", "gods", "earth",
          "english", "sanskrit", "shorts", "tomorrow", "yet", "but", "and", "the", "its", "his", "her", "their"}


def _norm_num(s: str) -> str:
    s = s.replace(",", "")
    return s[:-2] if s.endswith(".0") else s


def unsupported(lines: list[str], notes: str, allowed: str = "") -> list[tuple[int, list[str], list[str]]]:
    """-> [(line index, unsupported numbers, unsupported names)] for lines with problems."""
    ref = f"{notes}\n{allowed}"
    ref_nums = {_norm_num(n) for n in NUM.findall(ref)}
    ref_low = ref.lower()
    out = []
    for i, line in enumerate(lines):
        nums = [n for n in NUM.findall(line) if len(_norm_num(n)) >= 2 or "." in n]  # single digits are too common
        bad_nums = [n for n in nums if _norm_num(n) not in ref_nums]
        bad_names = []
        for sent in re.split(r"(?<=[.!?])\s+", line):
            words = re.findall(r"[A-Za-z][\w'’-]*", sent)[1:]  # skip the sentence's first word
            for w in words:
                base = re.sub(r"['’]s$", "", w)
                if base[:1].isupper() and len(base) >= 4 and base.lower() not in COMMON and base.lower() not in ref_low:
                    bad_names.append(base)
        if bad_nums or bad_names:
            out.append((i, bad_nums, sorted(set(bad_names))))
    return out


def repair(llm, lines: list[str], notes: str, problems) -> list[str]:
    """One LLM pass that rewrites only the flagged lines using the notes. Returns the new lines (same count)."""
    listing = "\n".join(f"{i + 1}. {lines[i]}  [not in sources: {', '.join(n + b)}]" for i, n, b in problems)
    user = f"""Research notes:
{notes[:5000]}

These narration lines contain numbers, dates or names that do NOT appear in the research notes:
{listing}

Rewrite ONLY these lines so that every number, date and name comes from the research notes. If the notes do not
support a detail, state the idea without that specific detail. Keep each line's meaning, length and spoken style.
Return JSON: {{"lines": {{"<line number>": "rewritten line", ...}}}}"""
    try:
        data = llm.complete_json("You fix factual details in video narration. Reply with a single JSON object.", user, {})
        fixed = data.get("lines") or {}
        new = list(lines)
        for k, v in (fixed.items() if isinstance(fixed, dict) else []):
            idx = int(str(k).strip(". ")) - 1
            if 0 <= idx < len(new) and str(v).strip():
                new[idx] = " ".join(str(v).split())
        return new
    except Exception as e:
        log.warning("Accuracy repair failed: %s", e)
        return lines
