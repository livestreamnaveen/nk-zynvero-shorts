"""Merge two copies of data/history.db when two runs saved at the same time (a binary file git can't merge).

  python deploy/merge_history.py OURS.db THEIRS.db OUT.db
Starts from THEIRS (what is on GitHub now) and adds/updates everything OURS did: new videos, status changes
(e.g. queued -> scheduled), used topics and used media. Nothing is ever deleted."""
from __future__ import annotations

import shutil
import sqlite3
import sys


def merge(ours: str, theirs: str, out: str) -> None:
    shutil.copyfile(theirs, out)
    o = sqlite3.connect(ours)
    o.row_factory = sqlite3.Row
    t = sqlite3.connect(out)
    cols = [r[1] for r in t.execute("PRAGMA table_info(videos)") if r[1] != "id"]
    ocols = {r[1] for r in o.execute("PRAGMA table_info(videos)")}
    cols = [c for c in cols if c in ocols]
    added = updated = 0
    for r in o.execute("SELECT * FROM videos ORDER BY id"):
        match = None
        if r["youtube_id"]:
            match = t.execute("SELECT id FROM videos WHERE youtube_id = ?", (r["youtube_id"],)).fetchone()
        if not match:
            match = t.execute("SELECT id FROM videos WHERE created_at = ? AND IFNULL(title,'') = IFNULL(?,'')",
                              (r["created_at"], r["title"])).fetchone()
        if match:
            t.execute(f"UPDATE videos SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                      [r[c] for c in cols] + [match[0]])
            updated += 1
        else:
            t.execute(f"INSERT INTO videos ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                      [r[c] for c in cols])
            added += 1
    for table in ("topics_used", "media_used"):
        try:
            for k, at in o.execute(f"SELECT key, used_at FROM {table}"):
                t.execute(f"INSERT OR IGNORE INTO {table} (key, used_at) VALUES (?, ?)", (k, at))
        except sqlite3.Error:
            pass
    t.commit()
    t.close()
    print(f"history merged: {added} added, {updated} updated")


if __name__ == "__main__":
    merge(*sys.argv[1:4])
