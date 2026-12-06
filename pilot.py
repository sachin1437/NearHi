"""Pilot metrics for the campus space.

Only signed-in, campus-verified people are logged, and only a handful of event kinds:
search, match, call_end, link_up, link_failed, report. Each row holds a timestamp, an opaque
person id, the kind, and two small numbers (call seconds, chat message count). No email, no
chat text, no location, no IP.

The person id is an HMAC of the account id. That makes it stable, which is what week-one return
needs, but it is pseudonymous, not anonymous: whoever holds the accounts table and the salt can
map it back. The Privacy Policy has to say so. Rows are deleted with the account and after
KEEP_DAYS.
"""

import hashlib
import hmac
import os
import sqlite3
import statistics
import time
from typing import Optional

import accounts

KEEP_DAYS = 180
KINDS = {"search", "match", "call_end", "link_up", "link_failed", "report"}
REAL_CALL_SECS = 60   # a call at least this long counts as a real conversation, not a skip-through

try:
    UTC_OFFSET_MINUTES = int(os.environ.get("STATS_UTC_OFFSET_MINUTES", "330"))
except ValueError:
    UTC_OFFSET_MINUTES = 330

_ready = False

DDL = """
CREATE TABLE IF NOT EXISTS pilot_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    pid TEXT NOT NULL,
    kind TEXT NOT NULL,
    secs REAL,
    n INTEGER
);
CREATE INDEX IF NOT EXISTS pilot_events_ts ON pilot_events(ts);
CREATE INDEX IF NOT EXISTS pilot_events_pid ON pilot_events(pid, ts);
"""


def _salt() -> bytes:
    # PILOT_SALT keeps the ids stable if BAN_SALT is ever rotated. Falls back to BAN_SALT.
    return (os.environ.get("PILOT_SALT") or os.environ.get("BAN_SALT") or "dev-only-change-me").encode()


def person_id(account_id: str) -> str:
    return hmac.new(_salt(), account_id.encode(), hashlib.sha256).hexdigest()[:20]


async def record(account_id: str, kind: str, secs: Optional[float] = None, n: Optional[int] = None) -> None:
    """Never raises: metrics must not be the reason a search or a call fails."""
    global _ready
    if kind not in KINDS or not account_id:
        return
    try:
        if not _ready:
            await accounts.db("SELECT 1")  # raises if the database is not open yet
            await _create_tables()
            _ready = True
        await accounts.db(
            "INSERT INTO pilot_events (ts, pid, kind, secs, n) VALUES (?, ?, ?, ?, ?)",
            (time.time(), person_id(account_id), kind, secs, n),
        )
    except Exception:
        pass


async def _create_tables() -> None:
    # executescript is not available through accounts.db, so run the statements one by one
    for stmt in [s.strip() for s in DDL.split(";") if s.strip()]:
        await accounts.db(stmt)


def on_account_deleted(account_id: str) -> None:
    try:
        accounts._run("DELETE FROM pilot_events WHERE pid = ?", (person_id(account_id),))
    except Exception:
        pass


def install(app) -> None:
    """Call after rooms.install, so this startup step runs after the database is opened."""
    accounts.deletion_hooks.append(on_account_deleted)

    @app.on_event("startup")
    async def _pilot_startup():
        global _ready
        await _create_tables()
        _ready = True


# ---------------------------------------------------------------------------------------------
# Reporting. Pure functions over rows, so they can be tested without a server.

def _day(ts: float) -> int:
    """Whole days since the epoch in the configured time zone."""
    return int((ts + UTC_OFFSET_MINUTES * 60) // 86400)


def _week(day: int) -> int:
    """Week number where weeks start on Monday (1970-01-01 was a Thursday, so shift by 3)."""
    return (day + 3) // 7


def _week_label(week: int) -> str:
    monday = week * 7 - 3
    return time.strftime("%Y-%m-%d", time.gmtime(monday * 86400))


def _rate(part: int, whole: int) -> Optional[float]:
    return round(part / whole, 3) if whole else None


def summarize(rows: list, now: Optional[float] = None) -> dict:
    """rows: (ts, pid, kind, secs, n) tuples. Returns the numbers for the pitch.

    Definitions, so the numbers mean the same thing every time:
    - weekly actives: different people who started at least one search that week.
    - connect rate (people): of the people who searched that week, the share who got at least one match.
    - connect rate (searches): matches divided by searches. A skip starts a new search, so this runs lower.
    - call length: from match to the moment either side leaves. Real call = at least 60 seconds.
    - week-one return: of people whose first search was at least 7 days ago, the share who searched
      again on any of the 7 days after their first day. Reported per first-search week.
    """
    now = time.time() if now is None else now
    today = _day(now)
    searches: dict[str, list[int]] = {}   # pid -> days with a search
    week_searchers: dict[int, set] = {}
    week_matched: dict[int, set] = {}
    week_search_events: dict[int, int] = {}
    week_match_events: dict[int, int] = {}
    call_secs: list[float] = []
    week_calls: dict[int, list[float]] = {}
    link_up = link_failed = reports = 0
    day_searchers: dict[int, set] = {}

    for ts, pid, kind, secs, n in rows:
        d = _day(ts)
        w = _week(d)
        if kind == "search":
            searches.setdefault(pid, []).append(d)
            week_searchers.setdefault(w, set()).add(pid)
            week_search_events[w] = week_search_events.get(w, 0) + 1
            day_searchers.setdefault(d, set()).add(pid)
        elif kind == "match":
            week_matched.setdefault(w, set()).add(pid)
            week_match_events[w] = week_match_events.get(w, 0) + 1
        elif kind == "call_end" and secs is not None:
            call_secs.append(float(secs))
            week_calls.setdefault(w, []).append(float(secs))
        elif kind == "link_up":
            link_up += 1
        elif kind == "link_failed":
            link_failed += 1
        elif kind == "report":
            reports += 1

    weeks = []
    for w in sorted(week_searchers, reverse=True):
        calls = week_calls.get(w, [])
        weeks.append({
            "week_starting": _week_label(w),
            "weekly_actives": len(week_searchers[w]),
            "searches": week_search_events.get(w, 0),
            "matches": week_match_events.get(w, 0),
            "people_who_connected": len(week_matched.get(w, set()) & week_searchers[w]),
            "connect_rate_people": _rate(len(week_matched.get(w, set()) & week_searchers[w]), len(week_searchers[w])),
            "connect_rate_searches": _rate(week_match_events.get(w, 0), week_search_events.get(w, 0)),
            "calls": len(calls),
            "median_call_secs": round(statistics.median(calls)) if calls else None,
            "real_calls": sum(1 for c in calls if c >= REAL_CALL_SECS),
        })

    # week-one return, grouped by the week of each person's first search
    cohorts: dict[int, list[int]] = {}   # first-search week -> [people, returned]
    for pid, days in searches.items():
        first = min(days)
        if today - first < 7:
            continue   # not 7 full days of history yet
        returned = any(first < d <= first + 7 for d in days)
        slot = cohorts.setdefault(_week(first), [0, 0])
        slot[0] += 1
        slot[1] += 1 if returned else 0
    cohort_rows = [
        {"first_search_week": _week_label(w), "people": c[0], "returned_within_7_days": c[1],
         "week_one_return": _rate(c[1], c[0])}
        for w, c in sorted(cohorts.items(), reverse=True)
    ]
    all_people = sum(c[0] for c in cohorts.values())
    all_returned = sum(c[1] for c in cohorts.values())

    recent_days = [{"day": time.strftime("%Y-%m-%d", time.gmtime(d * 86400)), "daily_actives": len(day_searchers.get(d, ()))}
                   for d in range(today, today - 14, -1)]

    return {
        "people_ever": len(searches),
        "weeks": weeks,
        "week_one_return": {"people": all_people, "returned": all_returned, "rate": _rate(all_returned, all_people),
                            "by_first_search_week": cohort_rows},
        "calls": {
            "total": len(call_secs),
            "median_secs": round(statistics.median(call_secs)) if call_secs else None,
            "mean_secs": round(statistics.mean(call_secs)) if call_secs else None,
            "real_calls": sum(1 for c in call_secs if c >= REAL_CALL_SECS),
            "real_call_share": _rate(sum(1 for c in call_secs if c >= REAL_CALL_SECS), len(call_secs)),
        },
        "video": {"link_up": link_up, "link_failed": link_failed, "success_rate": _rate(link_up, link_up + link_failed)},
        "reports": reports,
        "daily_actives_last_14_days": recent_days,
    }


async def summary() -> dict:
    await accounts.db("SELECT 1")
    await _create_tables()
    cutoff = time.time() - KEEP_DAYS * 86400
    await accounts.db("DELETE FROM pilot_events WHERE ts < ?", (cutoff,))
    rows = await accounts.db("SELECT ts, pid, kind, secs, n FROM pilot_events ORDER BY ts", (), "all")
    return summarize([tuple(r) for r in rows])
