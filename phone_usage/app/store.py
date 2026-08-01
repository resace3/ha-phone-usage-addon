"""SQLite storage for phone usage batches.

Deliberately a separate database file from Home Assistant's recorder. Recorder
owns its schema, purges on its own schedule, and migrates between releases
assuming it is the only writer — putting this data there would get it silently
dropped.
"""

import os
import sqlite3
import threading
import time

# UsageEvents.Event type constants we care about.
ACTIVITY_RESUMED = 1
ACTIVITY_PAUSED = 2
CONFIGURATION_CHANGE = 5
USER_INTERACTION = 7
SHORTCUT_INVOCATION = 8
STANDBY_BUCKET_CHANGED = 11
NOTIFICATION_INTERRUPTION = 12
SCREEN_INTERACTIVE = 15
SCREEN_NON_INTERACTIVE = 16
KEYGUARD_SHOWN = 17
KEYGUARD_HIDDEN = 18
FOREGROUND_SERVICE_START = 19
FOREGROUND_SERVICE_STOP = 20
ACTIVITY_STOPPED = 23

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    device_id TEXT NOT NULL,
    ts        INTEGER NOT NULL,
    type      INTEGER NOT NULL,
    pkg       TEXT NOT NULL,
    cls       TEXT NOT NULL DEFAULT '',
    extra     TEXT,
    PRIMARY KEY (device_id, ts, type, pkg, cls)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS idx_events_pkg_ts ON events (pkg, ts);

CREATE TABLE IF NOT EXISTS daily (
    device_id  TEXT NOT NULL,
    pkg        TEXT NOT NULL,
    begin_ts   INTEGER NOT NULL,
    end_ts     INTEGER,
    last_used  INTEGER,
    fg_ms      INTEGER,
    visible_ms INTEGER,
    updated_at INTEGER,
    PRIMARY KEY (device_id, pkg, begin_ts)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_daily_begin ON daily (begin_ts);

CREATE TABLE IF NOT EXISTS batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id    TEXT,
    received_at  INTEGER,
    sent_at      INTEGER,
    batch_index  INTEGER,
    batch_total  INTEGER,
    events_in    INTEGER,
    events_new   INTEGER,
    daily_in     INTEGER
);
"""


class Store:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with self._connect() as c:
            c.executescript(SCHEMA)

    def _connect(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    # ---------- ingest ----------

    def ingest(self, payload):
        device_id = payload.get("device_id") or "unknown"
        events = payload.get("events") or []
        daily = payload.get("daily") or []
        now = int(time.time() * 1000)

        with self._lock, self._connect() as c:
            # total_changes is O(1). COUNT(*) here was a full table scan on
            # every batch — fine at 17k rows, quadratic misery at a million.
            before = c.total_changes

            c.executemany(
                "INSERT OR IGNORE INTO events (device_id, ts, type, pkg, cls, extra) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        device_id,
                        int(e.get("t", 0)),
                        int(e.get("type", -1)),
                        e.get("pkg") or "",
                        e.get("cls") or "",
                        e.get("shortcut") or (str(e["bucket"]) if "bucket" in e else None),
                    )
                    for e in events
                ],
            )

            # Counted before the daily upsert, so daily writes cannot inflate it.
            new = c.total_changes - before

            c.executemany(
                "INSERT INTO daily (device_id, pkg, begin_ts, end_ts, last_used, fg_ms, visible_ms, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(device_id, pkg, begin_ts) DO UPDATE SET "
                "  end_ts=excluded.end_ts, last_used=excluded.last_used, "
                "  fg_ms=excluded.fg_ms, visible_ms=excluded.visible_ms, "
                "  updated_at=excluded.updated_at",
                [
                    (
                        device_id,
                        d.get("pkg") or "",
                        int(d.get("begin", 0)),
                        d.get("end"),
                        d.get("last_used"),
                        d.get("fg_ms"),
                        d.get("visible_ms"),
                        now,
                    )
                    for d in daily
                ],
            )

            c.execute(
                "INSERT INTO batches (device_id, received_at, sent_at, batch_index, batch_total, "
                "events_in, events_new, daily_in) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    device_id,
                    now,
                    payload.get("sent_at"),
                    payload.get("batch_index"),
                    payload.get("batch_total"),
                    len(events),
                    new,
                    len(daily),
                ),
            )
        return {"events_in": len(events), "events_new": new, "daily_in": len(daily)}

    # ---------- retention ----------

    def purge(self, retention_days):
        cutoff = int((time.time() - retention_days * 86400) * 1000)
        with self._lock, self._connect() as c:
            cur = c.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            c.execute("DELETE FROM batches WHERE received_at < ?", (cutoff,))
            return cur.rowcount

    # ---------- queries ----------

    def status(self):
        with self._connect() as c:
            row = c.execute(
                "SELECT (SELECT COUNT(*) FROM events) AS events, "
                "       (SELECT COUNT(*) FROM daily) AS daily, "
                "       (SELECT COUNT(*) FROM batches) AS batches, "
                "       (SELECT MAX(ts) FROM events) AS newest_event, "
                "       (SELECT MIN(ts) FROM events) AS oldest_event, "
                "       (SELECT MAX(received_at) FROM batches) AS last_batch_at"
            ).fetchone()
            devices = [r["device_id"] for r in c.execute("SELECT DISTINCT device_id FROM events")]
            out = dict(row)
            out["devices"] = devices
            out["db_bytes"] = os.path.getsize(self.path) if os.path.exists(self.path) else 0
            return out

    def day_bounds(self, date_str):
        """Local-midnight bounds for YYYY-MM-DD, in epoch ms."""
        t = time.strptime(date_str, "%Y-%m-%d")
        start = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
        return int(start * 1000), int((start + 86400) * 1000)

    def summary(self, date_str):
        begin, end = self.day_bounds(date_str)
        with self._connect() as c:
            rows = c.execute(
                "SELECT ts, type, pkg FROM events WHERE ts >= ? AND ts < ? ORDER BY ts",
                (begin, end),
            ).fetchall()

        screen_ms = 0
        on_at = None
        unlocks = wakes = notifs = switches = 0
        for r in rows:
            t, ty = r["ts"], r["type"]
            if ty == SCREEN_INTERACTIVE:
                wakes += 1
                if on_at is None:
                    on_at = t
            elif ty == SCREEN_NON_INTERACTIVE:
                if on_at is not None:
                    screen_ms += t - on_at
                    on_at = None
            elif ty == KEYGUARD_HIDDEN:
                unlocks += 1
            elif ty == NOTIFICATION_INTERRUPTION:
                notifs += 1
            elif ty == ACTIVITY_RESUMED:
                switches += 1

        return {
            "date": date_str,
            "screen_on_minutes": round(screen_ms / 60000, 1),
            "unlocks": unlocks,
            "screen_wakes": wakes,
            "glances_without_unlock": max(0, wakes - unlocks),
            "notification_interruptions": notifs,
            "app_switches": switches,
            "events": len(rows),
        }

    def apps(self, begin_ms, end_ms, limit=25):
        """Per-app foreground time from the system's own daily buckets.

        These carry task-root attribution (in-app browser time credited to the
        host app), which the raw event stream cannot reproduce — the public
        UsageEvents API does not expose taskRootPackage.
        """
        with self._connect() as c:
            rows = c.execute(
                "SELECT pkg, SUM(fg_ms) AS fg_ms, MAX(last_used) AS last_used "
                "FROM daily WHERE begin_ts >= ? AND begin_ts < ? "
                "GROUP BY pkg HAVING fg_ms > 0 ORDER BY fg_ms DESC LIMIT ?",
                (begin_ms, end_ms, limit),
            ).fetchall()
        return [
            {
                "pkg": r["pkg"],
                "minutes": round((r["fg_ms"] or 0) / 60000, 1),
                "last_used": r["last_used"],
            }
            for r in rows
        ]

    def current_apps(self, limit=25):
        """Per-app totals from the daily bucket that contains *now*.

        Android's daily buckets do not align to midnight — the open one may
        have started yesterday. Selecting by calendar day therefore misses it
        entirely, and selecting every overlapping bucket double-counts two
        ~24h periods into one date. Neither is what "today so far" means, so
        this picks the single open bucket, which is Android's own accounting.
        """
        now = int(time.time() * 1000)
        with self._connect() as c:
            row = c.execute(
                "SELECT MAX(begin_ts) AS b FROM daily WHERE begin_ts <= ?", (now,)
            ).fetchone()
            if not row or row["b"] is None:
                return {"window_begin": None, "window_end": None, "apps": []}
            begin = row["b"]
            rows = c.execute(
                "SELECT pkg, fg_ms, last_used, end_ts FROM daily "
                "WHERE begin_ts = ? AND fg_ms > 0 ORDER BY fg_ms DESC LIMIT ?",
                (begin, limit),
            ).fetchall()
        return {
            "window_begin": begin,
            "window_end": rows[0]["end_ts"] if rows else None,
            "apps": [
                {
                    "pkg": r["pkg"],
                    "minutes": round((r["fg_ms"] or 0) / 60000, 1),
                    "last_used": r["last_used"],
                }
                for r in rows
            ],
        }

    def timeline(self, date_str, min_seconds=5):
        """Foreground segments for a calendar day, replayed from events."""
        begin, end = self.day_bounds(date_str)
        with self._connect() as c:
            rows = c.execute(
                "SELECT ts, type, pkg FROM events WHERE ts >= ? AND ts < ? "
                "AND type IN (?, ?, ?) ORDER BY ts",
                (begin, end, ACTIVITY_RESUMED, SCREEN_NON_INTERACTIVE, KEYGUARD_SHOWN),
            ).fetchall()

        segs = []
        cur = None
        cur_start = None
        for r in rows:
            if r["type"] == ACTIVITY_RESUMED:
                if cur != r["pkg"]:
                    if cur is not None:
                        segs.append((cur, cur_start, r["ts"]))
                    cur, cur_start = r["pkg"], r["ts"]
            else:
                if cur is not None:
                    segs.append((cur, cur_start, r["ts"]))
                    cur, cur_start = None, None

        return {
            "date": date_str,
            "attribution": "package-level; in-app browser time is credited to the browser, "
                           "not the host app. Use /v1/apps for authoritative totals.",
            "segments": [
                {"pkg": p, "start": s, "end": e, "seconds": round((e - s) / 1000)}
                for (p, s, e) in segs
                if (e - s) / 1000 >= min_seconds
            ],
        }
