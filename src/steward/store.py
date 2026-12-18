"""Local state in one SQLite file: review runs (cost log), watcher seen/inbox, small flags."""

from __future__ import annotations

import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, generated TEXT, label TEXT, repo TEXT, number INTEGER, head TEXT,
  mode TEXT, status TEXT, reviewers TEXT, lines INTEGER, important INTEGER, nits INTEGER,
  pre_existing INTEGER, dropped INTEGER, cost_usd REAL, duration_ms INTEGER, model TEXT, report TEXT);
CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, first_seen TEXT);
CREATE TABLE IF NOT EXISTS inbox (key TEXT PRIMARY KEY, reason TEXT, title TEXT, url TEXT, since TEXT);
CREATE TABLE IF NOT EXISTS done (key TEXT PRIMARY KEY, at TEXT);
CREATE TABLE IF NOT EXISTS auto_queue (key TEXT PRIMARY KEY, queued_at TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""
MIGRATIONS = ["ALTER TABLE runs ADD COLUMN engine TEXT DEFAULT 'steward'", "ALTER TABLE runs ADD COLUMN billing TEXT DEFAULT 'plan'"]


def utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now() -> str:
    return utc(datetime.now(UTC))


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.executescript(SCHEMA)
        for m in MIGRATIONS:
            with suppress(sqlite3.OperationalError):  # column already there
                self.db.execute(m)

    def close(self) -> None:
        self.db.close()

    # --- runs ---
    def log_run(self, data: dict, report: Path) -> None:
        ch = data["change"]
        fs = data["findings"]
        self.db.execute(
            "INSERT INTO runs (generated,label,repo,number,head,mode,status,reviewers,lines,important,nits,"
            "pre_existing,dropped,cost_usd,duration_ms,model,report,engine,billing) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                data["generated"], ch["label"], ch["repo"], ch["number"], ch["head"], ch["mode"], data["status"],
                ",".join(data["reviewers"]), ch["adds"] + ch["dels"],
                sum(1 for f in fs if f["severity"] == "important"), sum(1 for f in fs if f["severity"] == "nit"),
                sum(1 for f in fs if f["severity"] == "pre_existing"), len(data["dropped"]),
                data["cost_usd"], data["duration_ms"], data["model"], str(report),
                data.get("engine", "steward"), data.get("billing", "plan"),
            ),
        )

    def api_spend_since(self, start: str) -> float:
        row = self.db.execute("SELECT COALESCE(SUM(cost_usd),0) FROM runs WHERE billing='api' AND generated >= ?",
                              (start,)).fetchone()
        return float(row[0])

    def stats(self, days: int) -> dict:
        since = utc(datetime.now(UTC) - timedelta(days=days))
        with closing(self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(cost_usd),0), COALESCE(AVG(cost_usd),0), COALESCE(MAX(cost_usd),0),"
            " COALESCE(AVG(duration_ms),0), COALESCE(SUM(important),0), COALESCE(SUM(nits),0),"
            " COALESCE(AVG(lines),0), COALESCE(SUM(status IN ('failed','partial')),0)"
            " FROM runs WHERE generated >= ?", (since,))) as cur:
            n, total, avg, mx, dur, imp, nits, lines, bad = cur.fetchone()
        rows = self.db.execute(
            "SELECT engine || ' / ' || billing, COUNT(*), AVG(cost_usd), SUM(cost_usd) FROM runs WHERE generated >= ?"
            " GROUP BY engine, billing ORDER BY 2 DESC", (since,)).fetchall()
        return {"reviews": n, "total_usd": total, "avg_usd": avg, "max_usd": mx, "avg_seconds": dur / 1000,
                "important": imp, "nits": nits, "avg_lines": lines, "failed_or_partial": bad,
                "by_engine": [{"engine": r, "reviews": c, "avg_usd": a, "total_usd": t} for r, c, a, t in rows]}

    # --- watcher ---
    def seen_keys(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT key FROM seen")}

    def add_seen(self, key: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (key, now()))

    def prune_seen(self, current: set[str]) -> None:
        """Forget PRs no longer waiting, so a new review request for one notifies again."""
        for (key,) in self.db.execute("SELECT key FROM seen").fetchall():
            if key not in current:
                self.db.execute("DELETE FROM seen WHERE key=?", (key,))

    def inbox(self) -> list[tuple[str, str, str, str, str]]:
        done = self.done_keys()
        return [r for r in self.db.execute("SELECT key,reason,title,url,since FROM inbox ORDER BY since, key") if r[0] not in done]

    def add_inbox(self, key: str, reason: str, title: str, url: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO inbox VALUES (?,?,?,?,?)", (key, reason, title, url, now()))

    def prune_inbox(self, current: set[str]) -> None:
        for (k,) in self.db.execute("SELECT key FROM inbox").fetchall():
            if k not in current:
                self.db.execute("DELETE FROM inbox WHERE key=?", (k,))

    def clear_inbox(self) -> int:
        rows = self.db.execute("SELECT key FROM inbox").fetchall()
        for (k,) in rows:
            self.mark_done(k)
        self.db.execute("DELETE FROM inbox")
        return len(rows)

    def done_keys(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT key FROM done")}

    def mark_done(self, key: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO done VALUES (?,?)", (key, now()))
        self.db.execute("DELETE FROM auto_queue WHERE key=?", (key,))

    def forget_done(self, key: str) -> None:
        """A PR that asks again (re-request or new commits) is not finished, whatever an earlier review did."""
        self.db.execute("DELETE FROM done WHERE key=?", (key,))

    def enqueue_auto(self, key: str, queued_at: str | None = None) -> None:
        self.db.execute("INSERT OR IGNORE INTO auto_queue VALUES (?,?)", (key, queued_at or now()))

    def dequeue_auto(self, key: str) -> None:
        self.db.execute("DELETE FROM auto_queue WHERE key=?", (key,))

    def auto_queue(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT key FROM auto_queue ORDER BY queued_at, rowid")]

    def prune_auto_queue(self, keep: set[str]) -> None:
        for (k,) in self.db.execute("SELECT key FROM auto_queue").fetchall():
            if k not in keep:
                self.db.execute("DELETE FROM auto_queue WHERE key=?", (k,))

    def reset_watch(self) -> None:
        self.db.execute("DELETE FROM seen")
        self.db.execute("DELETE FROM auto_queue")
        self.db.execute("DELETE FROM meta WHERE key='baselined'")

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    def items(self, prefix: str) -> list[tuple[str, str]]:
        return self.db.execute("SELECT key, value FROM meta WHERE key LIKE ? || '%'", (prefix,)).fetchall()

    def delete(self, key: str) -> None:
        self.db.execute("DELETE FROM meta WHERE key=?", (key,))

    def once_per_day(self, key: str) -> bool:
        last = self.get(f"once:{key}")
        now = datetime.now(UTC)
        if last and now - datetime.fromisoformat(last) < timedelta(days=1):
            return False
        self.put(f"once:{key}", now.isoformat())
        return True
