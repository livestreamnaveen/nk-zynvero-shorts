"""Reply to viewers' comments automatically (runs after the first comments, twice a day).

For every viewer comment from the last REPLY_DAYS days (default 3) that the channel has not answered yet, the LLM
decides what kind of comment it is and drafts a short reply from the video's own description and its Wikipedia
article:
  question / praise / correction / disagreement  -> reply (corrections are thanked and acknowledged, never argued)
  hostile with a real point ("No. METRES. Id10t")  -> reply to the point only, ignore the insult
  pure insult / spam / links / politics / unclear  -> NO reply (listed in the run summary for you to look at)
Safety: at most REPLY_MAX replies per run (default 8, 50 quota units each), replies are short, contain no links and
are checked for leaked prompt text; AUTO_REPLY=false turns it off, REPLY_DRY_RUN=true only logs the drafts.
Needs the youtube.force-ssl permission (same as the first comments)."""
from __future__ import annotations

import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts import wiki, youtube  # noqa: E402
from purffle_shorts.cli import setup_logging  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402
from purffle_shorts.llm import LLM  # noqa: E402

log = logging.getLogger("purffle")
SUMMARY: list[str] = []
YT = None  # set in main(); lets _video_notes read hand-uploaded videos

SYSTEM = ("You manage the comment section of NK_Zynvero, a Telugu YouTube Shorts channel of fictional horror, mystery "
          "and suspense story series told in parts (e.g. 'పాత ఇల్లు రహస్యం'). You reply as the channel, like a friendly "
          "Telugu storyteller. Reply with one JSON object.")
RULES = """Decide what this comment is and, if it deserves a reply, write one.
Types: question, praise, correction (points out a mistake), disagreement, hostile (insults), spam, other.
Rules for the reply:
- 1-3 short sentences, max 280 characters, friendly and calm. Reply in the commenter's language: Telugu script for
  Telugu, natural Tenglish (Telugu in English letters) for Tenglish, English for English. No links, no hashtags, at
  most one emoji, never ask them to subscribe.
- The stories are fiction: never claim they are true or that ghosts are real. Never reveal what happens in parts
  that are not out yet - tease instead (e.g. "తరువాతి భాగంలో తెలుస్తుంది!" / "You'll find out in the next part!").
  When they guess what happens next, enjoy the guess without confirming or denying it.
- Use the video notes below for names and story details; never invent plot facts beyond them.
- correction: if they are right, thank them and acknowledge it plainly; if the notes show they are wrong, explain
  politely with the evidence. Never argue or be sarcastic.
- hostile: if there is a real point inside (units, a fact, a pronunciation), answer ONLY that point and ignore the
  insult. If it is only an insult, do not reply.
- Do not reply (reply = "") to: spam, links, self-promotion, politics or religion arguments, pure insults, single
  emojis or anything you cannot understand.
Return JSON: {"type": "...", "reply": "... or empty"}"""
BAD = re.compile(r"https?://|www\.|\bJSON\b|as an ai|language model|video notes|\{|\}|subscribe", re.I)


def _video_notes(hist: History, cache: dict, video_id: str) -> tuple[str, str]:
    if video_id in cache:
        return cache[video_id]
    rec = next(iter(hist._all("SELECT * FROM videos WHERE youtube_id = ? ORDER BY id DESC LIMIT 1", (video_id,))), {})
    if not rec and YT is not None:  # uploaded by hand in Studio (the Muse story parts): read it from YouTube
        try:
            items = YT.videos().list(part="snippet", id=video_id).execute().get("items", [])
            if items:
                sn = items[0]["snippet"]
                rec = {"title": sn.get("title", ""), "description": sn.get("description", "")}
        except Exception:
            pass
    title = re.sub(r"\s*#shorts\b", "", rec.get("title") or "", flags=re.I).strip()
    desc = (rec.get("description") or "").split("\n\n")[0]
    notes = desc
    if rec.get("topic"):
        try:
            wtxt, _ = wiki.lookup(rec["topic"], max_chars=3000)
            notes = f"{desc}\n\n{wtxt}".strip()
        except Exception:
            pass
    cache[video_id] = (title, notes)
    return cache[video_id]


def main() -> int:
    load_env()
    s = Settings.from_env()
    setup_logging(s)
    if os.getenv("AUTO_REPLY", "true").lower() == "false":
        log.info("Comment replies: off (AUTO_REPLY=false)")
        return 0
    if not Path(s.token_file).exists() or not youtube.has_scope(s, youtube.SCOPE_COMMENTS):
        log.info("Comment replies: skipped (the YouTube login has no comment permission)")
        return 0
    days = int(os.getenv("REPLY_DAYS") or 3)
    limit = int(os.getenv("REPLY_MAX") or 8)
    dry = os.getenv("REPLY_DRY_RUN", "false").lower() == "true"
    yt = youtube.service(s, interactive=False)
    global YT
    YT = yt
    me = yt.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    since = datetime.now(timezone.utc) - timedelta(days=days)
    threads = yt.commentThreads().list(part="snippet,replies", allThreadsRelatedToChannelId=me, order="time",
                                       maxResults=100, textFormat="plainText").execute().get("items", [])
    hist, cache, llm, sent = History(s.data_path / "history.db"), {}, LLM(s), 0
    for th in threads:
        top = th["snippet"]["topLevelComment"]
        sn = top["snippet"]
        when = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00"))
        if when < since:
            break  # newest first: everything after this is older
        if (sn.get("authorChannelId") or {}).get("value") == me:
            continue  # our own first comment
        replies = (th.get("replies") or {}).get("comments") or []
        if any((r["snippet"].get("authorChannelId") or {}).get("value") == me for r in replies):
            continue  # already answered
        if th["snippet"].get("totalReplyCount", 0) > len(replies):  # more replies than returned: check them all
            more = yt.comments().list(part="snippet", parentId=top["id"], maxResults=100).execute().get("items", [])
            if any((r["snippet"].get("authorChannelId") or {}).get("value") == me for r in more):
                continue
        text = (sn.get("textOriginal") or sn.get("textDisplay") or "").strip()
        who = sn.get("authorDisplayName", "")
        if not text:
            continue
        if sent >= limit:
            SUMMARY.append(f"- (limit reached, next run) {who}: {text[:120]}")
            continue
        title, notes = _video_notes(hist, cache, sn.get("videoId") or th["snippet"].get("videoId", ""))
        try:
            r = llm.complete_json(SYSTEM, f"Video: {title}\nVideo notes:\n{notes[:3500]}\n\nComment by {who}:\n"
                                          f"\"{text[:1000]}\"\n\n{RULES}", {})
        except Exception as e:
            log.warning("Comment reply: LLM failed (%s)", str(e)[:120])
            break
        kind = str((r or {}).get("type") or "other")
        reply = " ".join(str((r or {}).get("reply") or "").split()).strip().strip('"')
        if not reply or len(reply) > 320 or BAD.search(reply):
            log.info("No reply (%s): %s: %s", kind, who, text[:100])
            SUMMARY.append(f"- NOT answered ({kind}) — {who} on \"{title}\": {text[:150]}")
            continue
        if dry:
            log.info("[dry run] would reply to %s (%s): %s -> %s", who, kind, text[:80], reply)
            SUMMARY.append(f"- [dry run] {who}: {text[:100]} → {reply}")
            continue
        try:
            yt.comments().insert(part="snippet", body={"snippet": {"parentId": top["id"],
                                                                  "textOriginal": reply}}).execute()
            sent += 1
            log.info("Replied to %s (%s): %s -> %s", who, kind, text[:80], reply)
            SUMMARY.append(f"- Replied ({kind}) to {who} on \"{title}\": {text[:100]} → {reply}")
        except Exception as e:
            log.warning("Reply to %s failed: %s", who, str(e)[:150])
    log.info("Comment replies: %d posted", sent)
    out = os.getenv("GITHUB_STEP_SUMMARY")
    if out and SUMMARY:
        with open(out, "a", encoding="utf-8") as f:
            f.write("## Comment replies\n" + "\n".join(SUMMARY) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
