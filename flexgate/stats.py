"""Per-route request statistics stored in a small SQLite database.

``config.stats.db`` lives next to ``config.yaml`` (0600). Every served
request inserts one row (route pattern, UTC day, model actually used, rough
input/output token counts as reported by the upstream — approximate, may be
0). Weekly figures are aggregated from the per-day rows on read, so no
separate weekly table is kept. The in-memory store is reloaded on demand;
the config UI can clear it (DELETE FROM ...; the file is kept).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

STATS_NAME = "flexgate.db"
LEGACY_STATS_NAME = "config.stats.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  ts INTEGER NOT NULL,
  day TEXT NOT NULL,
  profile TEXT NOT NULL DEFAULT 'default',
  client_key TEXT NOT NULL DEFAULT '',
  pattern TEXT NOT NULL,
  model TEXT NOT NULL,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_profile_pattern_ts ON events(profile, pattern, ts);
"""


def stats_path(config_path: str) -> str:
    from flexgate import db

    return db.db_path(config_path)


def _day_counts(vals) -> dict:
    n, i, o = vals or (0, 0, 0)
    return {"requests": n, "input_tokens": i, "output_tokens": o}


def _date_range(start: str, end: str) -> list[str]:
    cur = datetime.strptime(start, "%Y-%m-%d").date()
    last = datetime.strptime(end, "%Y-%m-%d").date()
    out = []
    while cur <= last:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _today_labels(now: datetime | None = None) -> tuple[str, str, str, str]:
    now = now or datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    _, _, iso_day = now.isocalendar()
    monday = (now - timedelta(days=iso_day - 1)).strftime("%Y-%m-%d")
    month_start = now.strftime("%Y-%m-01")
    return day, monday, month_start, now.strftime("%Y-%m")


class StatsStore:
    """Sync SQLite access; all methods are cheap enough to call inline."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._conn = self._connect()

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = self._open()
        except sqlite3.DatabaseError:
            # shortcut: corrupt file (not a valid DB) — rebuild an empty store.
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(self.path + suffix)
                except OSError:
                    pass
            conn = self._open()
        return conn

    def _open(self) -> sqlite3.Connection:
        from flexgate import db

        conn = db.connect(self.path)
        # shortcut: pre-profile DBs lack the profile column — add it first;
        # existing rows are 'default'.
        cols = [r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()]
        if cols and "profile" not in cols:
            conn.execute(
                "ALTER TABLE events ADD COLUMN profile TEXT NOT NULL DEFAULT 'default'"
            )
        if cols and "client_key" not in cols:
            conn.execute(
                "ALTER TABLE events ADD COLUMN client_key TEXT NOT NULL DEFAULT ''"
            )
        conn.executescript(_SCHEMA)
        conn.execute("DROP INDEX IF EXISTS idx_events_pattern_ts")
        conn.commit()
        self._migrate_legacy_events(conn)
        return conn

    def _migrate_legacy_events(self, conn: sqlite3.Connection) -> None:
        legacy = os.path.join(os.path.dirname(self.path), LEGACY_STATS_NAME)
        if self.path.endswith(LEGACY_STATS_NAME) or not os.path.exists(legacy):
            return
        try:
            if conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]:
                return
            old = sqlite3.connect(legacy)
            try:
                cols = [r[1] for r in old.execute("PRAGMA table_info(events)").fetchall()]
                if not cols:
                    return
                prof = "profile" if "profile" in cols else "'default'"
                client = "client_key" if "client_key" in cols else "''"
                rows = old.execute(
                    f"SELECT ts, day, {prof}, {client}, pattern, model, input_tokens, output_tokens FROM events"
                ).fetchall()
            finally:
                old.close()
            conn.executemany(
                "INSERT INTO events (ts, day, profile, client_key, pattern, model, "
                "input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        except sqlite3.Error:
            logger.warning("legacy stats migration failed", exc_info=True)
            return
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(legacy + suffix)
            except OSError:
                pass

    def record(
        self,
        pattern: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        profile: str = "default",
        client_key: str = "",
    ) -> None:
        # Stats must never break request serving.
        try:
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            self._conn.execute(
                "INSERT INTO events "
                "(ts, day, profile, client_key, pattern, model, input_tokens, output_tokens) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(time.time()), day, profile, client_key, pattern, model,
                    int(input_tokens or 0), int(output_tokens or 0),
                ),
            )
            self._conn.commit()
        except sqlite3.Error:
            logger.warning("stats record failed", exc_info=True)

    def clear(self, profile: str = "default") -> None:
        self._conn.execute("DELETE FROM events WHERE profile = ?", (profile,))
        self._conn.commit()

    def _period(
        self,
        profile: str,
        pattern: str,
        where: str,
        params: list,
        days: list[str] | None = None,
    ) -> dict:
        rows = self._conn.execute(
            "SELECT model, COUNT(*), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0) "
            f"FROM events WHERE profile = ? AND {where} GROUP BY model ORDER BY COUNT(*) DESC",
            [profile] + params,
        ).fetchall()
        models = [
            {"model": m, "requests": n, "input_tokens": i, "output_tokens": o}
            for (m, n, i, o) in rows
        ]
        key_rows = self._conn.execute(
            "SELECT client_key, COUNT(*), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0) "
            f"FROM events WHERE profile = ? AND {where} GROUP BY client_key ORDER BY COUNT(*) DESC",
            [profile] + params,
        ).fetchall()
        out = {
            "requests": sum(m["requests"] for m in models),
            "input_tokens": sum(m["input_tokens"] for m in models),
            "output_tokens": sum(m["output_tokens"] for m in models),
            "models": models,
            "keys": [
                {
                    "key": k or "(no key)",
                    "requests": n,
                    "input_tokens": i,
                    "output_tokens": o,
                }
                for (k, n, i, o) in key_rows
            ],
        }
        if days is not None:
            by_day = {
                (d, m): (n, i, o)
                for (d, m, n, i, o) in self._conn.execute(
                    "SELECT day, model, COUNT(*), COALESCE(SUM(input_tokens),0), "
                    f"COALESCE(SUM(output_tokens),0) FROM events "
                    f"WHERE profile = ? AND {where} GROUP BY day, model",
                    [profile] + params,
                ).fetchall()
            }
            out["days"] = [
                {
                    "day": d,
                    "models": [
                        {"model": m["model"], **_day_counts(by_day.get((d, m["model"])))}
                        for m in models
                    ],
                }
                for d in days
            ]
        return out

    def key_totals(self, profile: str = "default") -> dict:
        """Per-client-key totals for today, week, month and all time."""
        today, monday, month_start, month = _today_labels()
        periods = {
            "today": ("day = ?", [today]),
            "week": ("day >= ? AND day <= ?", [monday, today]),
            "month": ("day LIKE ?", [f"{month}-%"]),
            "all": ("1 = 1", []),
        }
        out: dict[str, dict] = {}
        for label, (where, params) in periods.items():
            rows = self._conn.execute(
                "SELECT client_key, COUNT(*), COALESCE(SUM(input_tokens),0), "
                f"COALESCE(SUM(output_tokens),0) FROM events WHERE profile = ? AND {where} "
                "GROUP BY client_key ORDER BY COUNT(*) DESC",
                [profile] + params,
            ).fetchall()
            out[label] = [
                {
                    "key": k or "(no key)",
                    "requests": n,
                    "input_tokens": i,
                    "output_tokens": o,
                }
                for (k, n, i, o) in rows
            ]
        return out

    def snapshot(self, profile: str = "default", extra_patterns: list[str] | None = None) -> dict:
        today, monday, month_start, month = _today_labels()
        week_days = _date_range(monday, today)
        month_days = _date_range(month_start, today)
        observed = [
            p for (p,) in self._conn.execute(
                "SELECT p.pattern FROM (SELECT DISTINCT pattern FROM events "
                "WHERE profile = ?) p "
                "JOIN (SELECT pattern, MIN(ts) AS first_ts FROM events WHERE profile = ? "
                "GROUP BY pattern) m ON m.pattern = p.pattern ORDER BY m.first_ts",
                [profile, profile],
            ).fetchall()
        ]
        patterns = list(extra_patterns or [])
        patterns += [p for p in observed if p not in patterns]
        out: dict[str, dict] = {}
        for pattern in patterns:
            out[pattern] = {
                "today": self._period(profile, pattern, "pattern = ? AND day = ?", [pattern, today], [today]),
                "week": self._period(
                    profile, pattern, "pattern = ? AND day >= ? AND day <= ?", [pattern, monday, today], week_days
                ),
                "month": self._period(
                    profile, pattern, "pattern = ? AND day LIKE ?", [pattern, f"{month}-%"], month_days
                ),
                "all": self._period(profile, pattern, "pattern = ?", [pattern]),
            }
        return out

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass


def load_stats(config_path: str) -> StatsStore:
    return StatsStore(stats_path(config_path))
