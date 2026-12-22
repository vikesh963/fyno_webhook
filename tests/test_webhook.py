import asyncio
import json
import uuid
from datetime import datetime, timezone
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
def test_to_record_maps_fields_and_cleans_values():
    raw = orjson.dumps({"msg_id": " m1 ", "status": "DELIVERED", "category": "", "order_id": 123,
                        "message": "a\x00b", "providername": "ses", "new_field": "x"})
    now = datetime.now(timezone.utc)
    rec = to_record(orjson.loads(raw), raw, now)
    cols = dict(zip(["dedup_key", "received_at", "msg_id", "status", "custom_id", "recipient",
                     "provider_name", "message", "request_time", "delivery_time", "account_name",
                     "reference_msg_id", "order_id", "category", "channel", "payload"], rec))
    assert cols["msg_id"] == "m1"              # trimmed
    assert cols["category"] is None            # empty string -> NULL
    assert cols["order_id"] == "123"           # numbers kept as text
    assert cols["message"] == "ab"             # NUL removed (PostgreSQL rejects it)
    assert cols["provider_name"] == "ses"      # providername -> provider_name
    assert json.loads(cols["payload"])["new_field"] == "x"
    assert to_record(orjson.loads(raw), raw, now)[0] == cols["dedup_key"]  # same body, same key


# ---------------------------------------------------------------- API
async def test_valid_callback_is_saved_with_fields_mapped(client, writer):
    p = fyno_body()
    r = await client.post(URL, content=orjson.dumps(p), headers=TOKEN)
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    rows = await wait_rows(writer.pool, p["msg_id"])
    assert len(rows) == 1
    row = rows[0]
    assert (row["status"], row["channel"], row["provider_name"], row["order_id"], row["recipient"]) == (
        p["status"], p["channel"], p["providername"], p["order_id"], p["recipient"])
    assert row["request_time"] == p["requesttime"] and row["delivery_time"] == p["deliverytime"]
    assert json.loads(row["payload"]) == p


async def test_fyno_retry_is_stored_once_and_counted_once(client, writer):
    p = fyno_body(status="UNIQUESTATUS-" + uuid.uuid4().hex[:6])
    body = orjson.dumps(p)
    for _ in range(3):
        assert (await client.post(URL, content=body, headers=TOKEN)).status_code == 200
    await asyncio.sleep(0.5)
    assert len(await wait_rows(writer.pool, p["msg_id"])) == 1
    cnt = await writer.pool.fetchval("SELECT sum(cnt) FROM fyno_minute_stats WHERE status = $1", p["status"])
    assert cnt == 1  # rollup counts only rows really inserted


async def test_status_updates_for_same_message_are_all_kept(client, writer):
    p = fyno_body()
    for status in ("SENT", "DELIVERED", "READ"):
        p["status"] = status
        assert (await client.post(URL, content=orjson.dumps(p), headers=TOKEN)).status_code == 200
    rows = await wait_rows(writer.pool, p["msg_id"], want=3)
    assert sorted(r["status"] for r in rows) == ["DELIVERED", "READ", "SENT"]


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
