"""Read-only queries for the dashboard. All of them read the small rollup tables."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime
from zoneinfo import ZoneInfo

import asyncpg

from .config import settings

TZ = settings.report_timezone

# Start of "today" in the report timezone, as timestamptz.
_TODAY_START = "(date_trunc('day', now() AT TIME ZONE $1) AT TIME ZONE $1)"


async def live(pool: asyncpg.Pool) -> dict:
    async with pool.acquire() as c:
        workers = await c.fetch(
            "SELECT host, pid, started_at, updated_at, requests, rejected, bad_payload, "
            "written, spooled, pending, spool_files FROM fyno_worker_stats "
            "WHERE updated_at > now() - interval '30 seconds' ORDER BY host, pid"
        )
        minutes = await c.fetch(
            "SELECT minute, sum(cnt)::bigint AS cnt, "
            "       sum(lag_ms_sum) / nullif(sum(cnt), 0) AS lag_avg, max(lag_ms_max) AS lag_max "
            "FROM fyno_minute_stats "
            "WHERE minute >= date_trunc('minute', now()) - interval '59 minutes' "
            "GROUP BY minute ORDER BY minute"
        )
        today = await c.fetch(
            "SELECT status, sum(cnt)::bigint AS cnt, "
            "       sum(lag_ms_sum) / nullif(sum(cnt), 0) AS lag_avg, max(lag_ms_max) AS lag_max "
            f"FROM fyno_minute_stats WHERE minute >= {_TODAY_START} "
            "GROUP BY status ORDER BY cnt DESC",
            TZ,
        )
        now = await c.fetchval("SELECT now()")
    return {
        "now": now.isoformat(),
        "timezone": TZ,
        "workers": [_row(w) for w in workers],
        "minutes": [_row(m) for m in minutes],
        "today_by_status": [_row(t) for t in today],
    }


async def daily(pool: asyncpg.Pool, days: int) -> dict:
    days = max(1, min(days, 366))
    rows = await pool.fetch(
        "SELECT (minute AT TIME ZONE $1)::date AS day, status, sum(cnt)::bigint AS cnt, "
        "       sum(lag_ms_sum) AS lag_sum, max(lag_ms_max) AS lag_max, "
        "       max(cnt_per_min) AS peak_per_min "
        "FROM ("
        "  SELECT minute, status, sum(cnt) AS cnt, sum(lag_ms_sum) AS lag_ms_sum, "
        "         max(lag_ms_max) AS lag_ms_max, sum(sum(cnt)) OVER (PARTITION BY minute) AS cnt_per_min "
        "  FROM fyno_minute_stats "
        f"  WHERE minute >= {_TODAY_START} - make_interval(days => $2) "
        "  GROUP BY minute, status"
        ") m GROUP BY 1, 2 ORDER BY 1 DESC, 3 DESC",
        TZ, days - 1,
    )
    by_day: dict[date, dict] = {}
    statuses: dict[str, int] = {}
    for r in rows:
        d = by_day.setdefault(r["day"], {"day": r["day"].isoformat(), "total": 0, "by_status": {},
                                         "lag_sum": 0.0, "lag_max": 0.0, "peak_per_min": 0})
        d["total"] += r["cnt"]
        d["by_status"][r["status"]] = r["cnt"]
        d["lag_sum"] += r["lag_sum"]
        d["lag_max"] = max(d["lag_max"], r["lag_max"])
        d["peak_per_min"] = max(d["peak_per_min"], int(r["peak_per_min"]))
        statuses[r["status"]] = statuses.get(r["status"], 0) + r["cnt"]
    out = []
    for d in by_day.values():
        d["lag_avg"] = d.pop("lag_sum") / d["total"] if d["total"] else None
        out.append(d)
    return {
        "timezone": TZ,
        "statuses": sorted(statuses, key=lambda s: -statuses[s]),
        "days": out,
    }


async def day_detail(pool: asyncpg.Pool, day: date) -> dict:
    start = f"(($2::date)::timestamp AT TIME ZONE $1)"
    where = f"minute >= {start} AND minute < {start} + interval '1 day'"
    async with pool.acquire() as c:
        async def group(col: str):
            return [_row(r) for r in await c.fetch(
                f"SELECT {col} AS key, sum(cnt)::bigint AS cnt FROM fyno_minute_stats "
                f"WHERE {where} GROUP BY 1 ORDER BY 2 DESC", TZ, day)]

        by_status = await group("status")
        by_channel = await group("channel")
        by_provider = await group("provider_name")
        hourly = await c.fetch(
            "SELECT extract(hour FROM minute AT TIME ZONE $1)::int AS hour, "
            "       sum(cnt)::bigint AS cnt, max(lag_ms_max) AS lag_max, "
            "       sum(lag_ms_sum) / nullif(sum(cnt), 0) AS lag_avg "
            f"FROM fyno_minute_stats WHERE {where} GROUP BY 1 ORDER BY 1", TZ, day)
    return {
        "day": day.isoformat(), "timezone": TZ,
        "by_status": by_status, "by_channel": by_channel, "by_provider": by_provider,
        "hourly": [_row(h) for h in hourly],
    }


def daily_csv(report: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    statuses = report["statuses"]
    w.writerow(["date", "total", *[s or "(blank)" for s in statuses],
                "peak_per_minute", "avg_save_lag_ms", "max_save_lag_ms"])
    for d in report["days"]:
        w.writerow([d["day"], d["total"], *[d["by_status"].get(s, 0) for s in statuses],
                    d["peak_per_min"],
                    "" if d["lag_avg"] is None else round(d["lag_avg"], 1),
                    round(d["lag_max"], 1)])
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Raw callback export (CSV), streamed: rows go from a server-side cursor to the browser in
# chunks, so a range with millions of callbacks never sits in memory.
# ---------------------------------------------------------------------------
EXPORT_MAX_DAYS = 92
EXPORT_COLUMNS = [  # (CSV header = Fyno field name, column)
    ("received_at", "received_at"), ("msg_id", "msg_id"), ("status", "status"),
    ("custom_id", "custom_id"), ("recipient", "recipient"), ("providername", "provider_name"),
    ("message", "message"), ("requesttime", "request_time"), ("deliverytime", "delivery_time"),
    ("account_name", "account_name"), ("reference_msg_id", "reference_msg_id"),
    ("order_id", "order_id"), ("category", "category"), ("channel", "channel"),
]


def _cell(v) -> str:
    if v is None:
        return ""
    s = str(v)
    # stop spreadsheet formula injection; keep phone numbers like +9199... as they are
    if s[:1] in ("=", "@", "\t", "\r") or (s[:1] in ("+", "-") and not s[1:2].isdigit()):
        return "'" + s
    return s


async def export_callbacks(pool: asyncpg.Pool, day_from: date, day_to: date,
                           status: str | None, channel: str | None):
    """Yields CSV bytes. Dates are calendar days in the report timezone, both inclusive."""
    sql = (
        "SELECT to_char(received_at AT TIME ZONE $1, 'YYYY-MM-DD HH24:MI:SS') AS received_at, "
        + ", ".join(c for _, c in EXPORT_COLUMNS[1:])
        + " FROM fyno_delivery_report "
        "WHERE received_at >= ($2::date)::timestamp AT TIME ZONE $1 "
        "  AND received_at <  ($3::date + 1)::timestamp AT TIME ZONE $1 "
        "  AND ($4::text IS NULL OR status = $4) AND ($5::text IS NULL OR channel = $5) "
        "ORDER BY received_at, id")
    buf = io.StringIO()
    w = csv.writer(buf)
    buf.write("\ufeff")  # so Excel opens it as UTF-8
    w.writerow([h for h, _ in EXPORT_COLUMNS])
    async with pool.acquire() as c, c.transaction(readonly=True):
        n = 0
        async for r in c.cursor(sql, TZ, day_from, day_to, status, channel, prefetch=5000):
            w.writerow([_cell(v) for v in r.values()])
            n += 1
            if n % 5000 == 0:
                yield buf.getvalue().encode()
                buf.seek(0)
                buf.truncate()
    yield buf.getvalue().encode()


def parse_day(value: str | None) -> date:
    if not value:
        return datetime.now(ZoneInfo(TZ)).date()
    return date.fromisoformat(value)


def _row(r) -> dict:
    out = {}
    for k, v in dict(r).items():
        if hasattr(v, "isoformat"):
            v = v.isoformat()
        out[k] = v
    return out
