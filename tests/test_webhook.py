import asyncio
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import orjson

from app.config import settings
from app.testkit import make_payload
from app.writer import to_record

from .conftest import TOKEN, wait_rows

URL = "/api/FynoWebhook"


def fyno_body(**override) -> dict:
    p = make_payload("PYTEST")
    p.update(override)
    return p


# ---------------------------------------------------------------- unit
# The payload Fyno sends (example from the Fyno setup, 23 Dec 2026)
FYNO_EXAMPLE = {
    "msg_id": "fyno_msg_8f3c1a2b9d4e", "custom_id": "TAPLEND20261223001",
    "request_ts": "2026-12-23 04:30:00", "distinct_id": "user_5526261AE4AA", "to": "919876543210",
    "channel": "whatsapp", "notification_event": "loan_disbursed", "template": "loan_disbursed_whatsapp",
    "provider": "meta", "provider_template_id": "loan_disbursed_en", "integration": "whatsapp_prod",
    "routing": "default", "campaign_name": "disbursement_alerts", "credits_used": 1,
    "submission_status": "submitted", "response_msg": "Message was successfully submitted to the provider",
    "final_status": "Read", "delivery_statuses": "Delivered", "whatsapp_replies": "",
    "delivered_ts": "2026-12-23 04:30:08", "answered_read_open_ts": "2026-12-23 04:31:12",
    "clicked_keypress_ts": "", "deleted_ts": "", "undelivered_ts": "", "noanswer_ts": "", "denied_ts": "",
}


def test_to_record_maps_fields_and_cleans_values():
    from app.writer import COLUMNS
    raw = orjson.dumps({"msg_id": " m1 ", "final_status": "Delivered", "whatsapp_replies": "",
                        "response_msg": "a\x00b", "provider": "meta", "to": 919800000001,
                        "credits_used": "2.5", "new_field": "x"})
    now = datetime.now(timezone.utc)
    rec = to_record(orjson.loads(raw), raw, now)
    cols = dict(zip(COLUMNS, rec))
    assert cols["msg_id"] == "m1"              # trimmed
    assert cols["whatsapp_replies"] is None    # empty string -> NULL
    assert cols["recipient"] == "919800000001" # "to" -> recipient, numbers kept as text
    assert cols["response_msg"] == "ab"        # NUL removed (PostgreSQL rejects it)
    assert cols["provider_name"] == "meta"     # provider -> provider_name
    assert cols["status"] == "Delivered"       # final_status -> status
    assert cols["credits_used"] == Decimal("2.5")
    assert json.loads(cols["payload"])["new_field"] == "x"
    assert to_record(orjson.loads(raw), raw, now)[0] == cols["dedup_key"]  # same body, same key


def test_odd_credits_used_never_blocks_a_row():
    from app.writer import COLUMNS
    for v in ("", "abc", None, True, "NaN", "1e400"):
        raw = orjson.dumps({"msg_id": "c", "credits_used": v})
        assert dict(zip(COLUMNS, to_record(orjson.loads(raw), raw, datetime.now(timezone.utc))))["credits_used"] is None


# ---------------------------------------------------------------- API
async def test_fyno_example_payload_is_saved_with_every_field(client, writer):
    p = {**FYNO_EXAMPLE, "msg_id": "fyno_msg_" + uuid.uuid4().hex[:12]}
    r = await client.post(URL, content=orjson.dumps(p), headers=TOKEN)
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    row = (await wait_rows(writer.pool, p["msg_id"]))[0]
    assert row["recipient"] == "919876543210" and row["provider_name"] == "meta" and row["status"] == "Read"
    assert row["credits_used"] == Decimal(1)
    for k in ("custom_id", "request_ts", "distinct_id", "channel", "notification_event", "template",
              "provider_template_id", "integration", "routing", "campaign_name", "submission_status",
              "response_msg", "delivery_statuses", "delivered_ts", "answered_read_open_ts"):
        assert row[k] == p[k], k
    for k in ("whatsapp_replies", "clicked_keypress_ts", "deleted_ts", "undelivered_ts", "noanswer_ts", "denied_ts"):
        assert row[k] is None, k
    assert json.loads(row["payload"]) == p


async def test_valid_callback_is_saved_with_fields_mapped(client, writer):
    p = fyno_body()
    r = await client.post(URL, content=orjson.dumps(p), headers=TOKEN)
    assert r.status_code == 200
    row = (await wait_rows(writer.pool, p["msg_id"]))[0]
    assert (row["status"], row["channel"], row["provider_name"], row["custom_id"], row["recipient"]) == (
        p["final_status"], p["channel"], p["provider"], p["custom_id"], p["to"])
    assert json.loads(row["payload"]) == p


async def test_fyno_retry_is_stored_once_and_counted_once(client, writer):
    p = fyno_body(final_status="UNIQUESTATUS-" + uuid.uuid4().hex[:6])
    body = orjson.dumps(p)
    for _ in range(3):
        assert (await client.post(URL, content=body, headers=TOKEN)).status_code == 200
    await asyncio.sleep(0.5)
    assert len(await wait_rows(writer.pool, p["msg_id"])) == 1
    cnt = await writer.pool.fetchval("SELECT sum(cnt) FROM fyno_minute_stats WHERE status = $1", p["final_status"])
    assert cnt == 1  # rollup counts only rows really inserted


async def test_status_updates_for_same_message_are_all_kept(client, writer):
    p = fyno_body()
    for status in ("Sent", "Delivered", "Read"):
        p["final_status"] = status
        assert (await client.post(URL, content=orjson.dumps(p), headers=TOKEN)).status_code == 200
    rows = await wait_rows(writer.pool, p["msg_id"], want=3)
    assert sorted(r["status"] for r in rows) == ["Delivered", "Read", "Sent"]


async def test_invalid_json_is_400(client):
    r = await client.post(URL, content=b'{"msg_id": "x", ', headers=TOKEN)
    assert r.status_code == 400


async def test_json_that_is_not_an_object_is_400(client):
    for body in (b"42", b'"text"', b"[1, 2]"):
        assert (await client.post(URL, content=body, headers=TOKEN)).status_code == 400


async def test_list_of_callbacks_is_accepted(client, writer):
    a, b = fyno_body(), fyno_body()
    r = await client.post(URL, content=orjson.dumps([a, b]), headers=TOKEN)
    assert r.status_code == 200
    assert len(await wait_rows(writer.pool, a["msg_id"])) == 1
    assert len(await wait_rows(writer.pool, b["msg_id"])) == 1


async def test_wrong_or_missing_token_is_401(client, writer):
    p = fyno_body()
    assert (await client.post(URL, content=orjson.dumps(p))).status_code == 401
    assert (await client.post(URL, content=orjson.dumps(p), headers={"X-Webhook-Token": "nope"})).status_code == 401
    await asyncio.sleep(0.3)
    assert await wait_rows(writer.pool, p["msg_id"], timeout=0.3) == []


async def test_full_buffer_answers_503_with_retry_after(client, monkeypatch):
    monkeypatch.setattr(settings, "max_buffer", 0)
    r = await client.post(URL, content=orjson.dumps(fyno_body()), headers=TOKEN)
    assert r.status_code == 503 and r.headers["Retry-After"] == "5"


async def test_db_down_spools_to_disk_then_replays(client, writer, monkeypatch):
    async def db_down(batch):
        return False
    monkeypatch.setattr(writer, "_write", db_down)
    p = fyno_body()
    assert (await client.post(URL, content=orjson.dumps(p), headers=TOKEN)).status_code == 200

    spool = Path(settings.spool_dir)
    for _ in range(50):
        if list(spool.glob("*.jsonl")):
            break
        await asyncio.sleep(0.05)
    assert list(spool.glob("*.jsonl")), "batch was not spooled"

    monkeypatch.undo()  # database is back
    await writer._replay_once()
    assert len(await wait_rows(writer.pool, p["msg_id"])) == 1
    assert not list(spool.glob("*.jsonl"))


async def test_bad_row_is_set_aside_and_the_rest_saved(client, writer):
    good = fyno_body()
    now = datetime.now(timezone.utc)
    bad = list(to_record({"msg_id": "bad-row"}, b'{"msg_id": "bad-row"', now))  # not valid JSON for jsonb
    writer.add(tuple(bad))
    writer.add(to_record(good, orjson.dumps(good), now))
    assert len(await wait_rows(writer.pool, good["msg_id"])) == 1
    assert list((Path(settings.spool_dir) / "rejected").glob("*.jsonl"))


async def test_pool_reconnects_when_db_was_down_at_startup(writer):
    pool, writer._pool = writer._pool, None  # as if the DB was unreachable when the app started
    try:
        assert await writer.reconnect()
        assert writer.pool is not None and await writer.pool.fetchval("SELECT 1") == 1
    finally:
        new, writer._pool = writer._pool, pool
        if new is not pool:
            await new.close()


async def test_dashboard_endpoints(admin, writer):
    await asyncio.sleep(1.2)  # one heartbeat
    live = (await admin.get("/api/stats/live")).json()
    assert live["workers"] and live["today_by_status"]
    daily = (await admin.get("/api/stats/daily?days=7")).json()
    assert daily["days"][0]["total"] >= 1
    day = (await admin.get("/api/stats/day")).json()
    assert {"by_status", "by_channel", "by_provider", "hourly"} <= day.keys()
    csv = await admin.get("/api/stats/daily.csv?days=7")
    assert csv.status_code == 200 and csv.text.startswith("date,total")
    assert (await admin.get("/dashboard")).status_code == 200
    assert (await admin.get("/test")).status_code == 200
