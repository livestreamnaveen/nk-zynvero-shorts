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
{notes[:9000]}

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


def rewrite_flagged(llm, items: dict[str, str], notes: str, flags) -> dict[str, str]:
    """One pass after a failed editor review: rewrite ONLY the flagged items (L<n>, TITLE, DESCRIPTION) so every claim
    is supported by the notes (drop unsupported details, soften guesses). Returns the updated items (same keys)."""
    listing = "\n".join(f"{k}: {items[k]}  [editor: {r}]" for k, r in flags if k in items)
    user = f"""Research notes:
{notes[:9000]}

An editor flagged these items as not supported by the research notes:
{listing}

Rewrite ONLY these items so every claim is clearly supported by the notes. Remove details the notes do not give,
present legends or theories as "legend says" / "experts think", never add new facts. Keep each item's role, spoken
style and roughly its length (a TITLE stays under 42 characters and still names the subject).
Return JSON: {{"items": {{"<item id>": "rewritten text", ...}}}}"""
    data = llm.complete_json("You fix factual problems in video narration. Reply with a single JSON object.", user, {})
    new = dict(items)
    got = data.get("items") or {}
    for k, v in (got.items() if isinstance(got, dict) else []):
        k = str(k).strip().upper().rstrip(":")
        k = next((x for x in items if x.upper() == k), None)
        if k and str(v).strip():
            new[k] = " ".join(str(v).split())
    return new


def judge(llm, subject: str, lines: list[str], title: str, description: str, notes: str) -> list[tuple[str, str]]:
    """Final strict review before rendering. Returns [(item, reason)] for anything NOT clearly supported by the notes
    for THIS subject (unsupported, speculative presented as fact, or a detail that belongs to a different place,
    person, event or game). Empty list = approved. Raises on LLM failure (the caller then skips the video)."""
    items = [f"L{i + 1}: {t}" for i, t in enumerate(lines)] + [f"TITLE: {title}", f"DESCRIPTION: {description}"]
    user = f"""Subject of the video: {subject}

Research notes:
{notes[:11000]}

Items to review:
""" + "\n".join(items) + """

You are a strict editor. For EACH item decide if every claim in it is clearly supported by the research notes
(or is basic common knowledge) AND is about this subject. Flag an item if it:
- states something the notes do not support, or a different number/date/name than the notes,
- presents a guess, legend or hypothesis as established fact,
- attributes to this subject a detail the notes say belongs to a different place, person, family, event or game,
- exaggerates (e.g. "only one ever made" when the notes say "only one survives"),
- leaves out a fact from the notes that changes the meaning: e.g. it says or implies something is still lost, missing,
  unsolved or destroyed while the notes say it was found, rebuilt, restored, replicated or solved (flag the TITLE too
  if the title implies it),
- uses a number from the notes for a DIFFERENT measure or thing than the notes do (e.g. the notes say the courtyard
  is 46 m wide but the item says the temple is 46 m high; a length stated as a height; a date of one event given
  for another; a year like "800 CE" turned into "800 bodies"). Every number must describe exactly what it describes in
  the notes. Check the TITLE's numbers with the same care: a title number that miscounts or mislabels is a flag.
Return JSON: {"flags": [{"item": "L3", "reason": "short reason"}]}  (empty list if everything is accurate)"""
    data = llm.complete_json("You are a meticulous fact-checking editor. Reply with a single JSON object.", user, {})
    out = []
    for f in data.get("flags") or []:
        if isinstance(f, dict) and str(f.get("item", "")).strip():
            out.append((str(f["item"]).strip(), str(f.get("reason", "")).strip()))
    return out
