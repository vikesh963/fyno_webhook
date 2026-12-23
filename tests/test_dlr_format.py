"""Fyno's second callback format (status / destination / dlrtime ...), as received live on 23 Dec 2026."""

import uuid
from datetime import datetime, timedelta, timezone

import orjson

from app.manage import backfill
from app.writer import COLUMNS, to_record

from .conftest import TOKEN, wait_rows

URL = "/api/FynoWebhook"

FYNO_DLR = {
    "custom_id": "", "msg_id": "vikesh7019eb77-b87a-47c4-aec1-b867a16e6f1f-37:w42dc4",
    "status": "Dropped", "channel": "whatsapp", "custom1": "", "custom2": "", "custom3": "",
    "destination": "919015778517", "distinct_id": "", "dlrtime": "2026-12-23 10:45:04",
    "dlrtime_epoch": "1798022704000", "event_name": "SimBasedCall", "integration_name": "",
    "message": "DO_NOTHING: Dropped by routing configuration", "msg_content": "",
    "params_duration": "", "params_ip": "", "params_recording_link": "", "params_url": "",
    "params_useragent": "", "provider": "", "provider_msg_id": "", "provider_template_id": "",
    "request_id": "7019eb77-b87a-47c4-aec1-b867a16e6f1f-37", "senttime": "2026-12-23 10:45:04",
    "senttime_epoch": "1798022704000", "template": "simbase", "version": "live",
}


def test_dlr_format_fills_the_same_columns():
    raw = orjson.dumps(FYNO_DLR)
    c = dict(zip(COLUMNS, to_record(FYNO_DLR, raw, datetime.now(timezone.utc))))
    assert c["status"] == "Dropped"
    assert c["recipient"] == "919015778517"
    assert c["notification_event"] == "SimBasedCall"
    assert c["response_msg"] == "DO_NOTHING: Dropped by routing configuration"
    assert c["request_ts"] == "2026-12-23 10:45:04"
    assert (c["request_id"], c["dlrtime"], c["version"], c["template"]) == (
        "7019eb77-b87a-47c4-aec1-b867a16e6f1f-37", "2026-12-23 10:45:04", "live", "simbase")
    assert c["provider_name"] is None and c["custom_id"] is None  # blank in the payload


def test_first_format_key_wins_when_both_are_sent():
    p = {"final_status": "Read", "status": "Sent", "to": "91A", "destination": "91B"}
    c = dict(zip(COLUMNS, to_record(p, orjson.dumps(p), datetime.now(timezone.utc))))
    assert (c["status"], c["recipient"]) == ("Read", "91A")
    p = {"final_status": "", "status": "Sent"}  # blank falls through to the other key
    assert dict(zip(COLUMNS, to_record(p, orjson.dumps(p), datetime.now(timezone.utc))))["status"] == "Sent"


async def test_dlr_callback_is_saved_and_counted_by_status(client, writer):
    p = {**FYNO_DLR, "msg_id": "dlr-" + uuid.uuid4().hex, "status": "DROPTEST-" + uuid.uuid4().hex[:6]}
    assert (await client.post(URL, content=orjson.dumps(p), headers=TOKEN)).status_code == 200
    row = (await wait_rows(writer.pool, p["msg_id"]))[0]
    assert (row["status"], row["recipient"], row["channel"]) == (p["status"], "919015778517", "whatsapp")
    assert await writer.pool.fetchval("SELECT sum(cnt) FROM fyno_minute_stats WHERE status = $1", p["status"]) == 1


async def test_backfill_fills_rows_stored_before_the_fix(writer):
    """Rows saved by the old build have status/recipient empty; backfill takes them from payload
    and moves the rollup count from the blank status to the real one."""
    pool = writer.pool
    msg, status = "old-" + uuid.uuid4().hex, "BACKFILL-" + uuid.uuid4().hex[:6]
    p = {**FYNO_DLR, "msg_id": msg, "status": status}
    at = (datetime.now(timezone.utc) - timedelta(minutes=30)).replace(second=5, microsecond=0)
    minute = at.replace(second=0)
    await pool.execute(
        "INSERT INTO fyno_delivery_report (dedup_key, received_at, msg_id, channel, payload) "
        "VALUES ($1, $2, $3, 'whatsapp', $4)", uuid.uuid4(), at, msg, orjson.dumps(p).decode())
    await pool.execute(
        "INSERT INTO fyno_minute_stats (minute, status, channel, provider_name, cnt, lag_ms_sum, lag_ms_max) "
        "VALUES ($1, '', 'whatsapp', '', 1, 0, 0) ON CONFLICT (minute, status, channel, provider_name) "
        "DO UPDATE SET cnt = fyno_minute_stats.cnt + 1", minute)

    async with pool.acquire() as c:
        assert await backfill(c) >= 1
        assert await backfill(c) == 0  # nothing left to fill: safe to run again
    row = await pool.fetchrow("SELECT * FROM fyno_delivery_report WHERE msg_id = $1", msg)
    assert (row["status"], row["recipient"], row["request_id"]) == (status, "919015778517", p["request_id"])
    stats = {r["status"]: r["cnt"] for r in await pool.fetch(
        "SELECT status, cnt FROM fyno_minute_stats WHERE minute = $1", minute)}
    assert stats.get(status) == 1 and "" not in stats
