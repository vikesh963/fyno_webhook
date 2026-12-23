"""Test console API. Mounted only when TEST_MODE=1. Never enable it in production:
it can generate load and wipe the tables.

POST /api/test/burst        start a burst {count, concurrency} -> {id}; runs in the background
GET  /api/test/runs         burst history (progress is polled from here)
GET  /api/test/lookup       rows for a msg_id (did my callback get saved?)
GET  /api/test/recent       latest saved rows
GET  /api/test/sample       a random Fyno-like payload
POST /api/test/reset        empty all tables  {confirm: "RESET"}
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from datetime import datetime, timedelta, timezone

import aiohttp
import orjson
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .config import settings

log = logging.getLogger("fyno.testkit")

STATUSES = ["Delivered"] * 5 + ["Read"] * 2 + ["Sent", "Failed", "Undelivered"]
CHANNELS = {"whatsapp": ["meta", "gupshup"], "sms": ["kaleyra", "gupshup"], "email": ["ses"]}
EVENTS = ["loan_disbursed", "emi_reminder", "otp", "payment_received"]
IST = timezone(timedelta(hours=5, minutes=30))


def make_payload(campaign_name: str = "TEST") -> dict:
    """Same fields as the Fyno callback payload."""
    mid = uuid.uuid4().hex[:12]
    sent = datetime.now(IST)
    fmt = lambda t: t.strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
    channel = random.choice(list(CHANNELS))
    event = random.choice(EVENTS)
    status = random.choice(STATUSES)
    delivered = sent + timedelta(seconds=random.randint(1, 30))
    read = delivered + timedelta(seconds=random.randint(5, 300))
    return {
        "msg_id": "fyno_msg_" + mid,
        "custom_id": "TAPLEND" + sent.strftime("%Y%m%d") + str(random.randint(100, 999)),
        "request_ts": fmt(sent),
        "distinct_id": "user_" + uuid.uuid4().hex[:12].upper(),
        "to": f"91{random.randint(7000000000, 9999999999)}",
        "channel": channel,
        "notification_event": event,
        "template": f"{event}_{channel}",
        "provider": random.choice(CHANNELS[channel]),
        "provider_template_id": f"{event}_en",
        "integration": f"{channel}_prod",
        "routing": "default",
        "campaign_name": campaign_name,
        "credits_used": 1,
        "submission_status": "submitted",
        "response_msg": "Message was successfully submitted to the provider",
        "final_status": status,
        "delivery_statuses": "Delivered" if status in ("Delivered", "Read") else status,
        "whatsapp_replies": "",
        "delivered_ts": fmt(delivered) if status in ("Delivered", "Read") else "",
        "answered_read_open_ts": fmt(read) if status == "Read" else "",
        "clicked_keypress_ts": "",
        "deleted_ts": "",
        "undelivered_ts": fmt(delivered) if status == "Undelivered" else "",
        "noanswer_ts": "",
        "denied_ts": "",
    }


class BurstIn(BaseModel):
    count: int = Field(10000, ge=1, le=1_000_000)
    concurrency: int = Field(500, ge=1, le=5000)


class ResetIn(BaseModel):
    confirm: str


async def webhook_headers(pool) -> dict[str, str]:
    """Credentials for test callbacks, the same way Fyno authenticates."""
    from . import security

    mode = settings.webhook_auth
    if mode in ("off", "optional"):
        return {}
    if mode in ("token", "either") and settings.webhook_token:
        return {"X-Webhook-Token": settings.webhook_token}
    client = await pool.fetchval(
        "SELECT client_id FROM api_client WHERE active ORDER BY client_id = $1 DESC, id LIMIT 1",
        settings.fyno_client_id)
    if not client:
        raise HTTPException(409, "No active OAuth client. Create one: python -m app.manage create-client fyno")
    tok, _ = security.issue(client, "client", timedelta(minutes=30))
    return {"Authorization": "Bearer " + tok}


def _json(data, code: int = 200) -> Response:
    return Response(orjson.dumps(data, default=str), status_code=code, media_type="application/json")


def build_router(get_pool) -> APIRouter:
    r = APIRouter(prefix="/api/test")
    running: set[asyncio.Task] = set()  # keep references so tasks are not garbage collected

    @r.post("/burst")
    async def burst(body: BurstIn, request: Request):
        pool = get_pool()
        auth = await webhook_headers(pool)
        run_id = await pool.fetchval(
            "INSERT INTO fyno_test_run (requested, concurrency) VALUES ($1, $2) RETURNING id",
            body.count, body.concurrency,
        )
        # the generator calls this same server over HTTP, like Fyno does
        url = settings.test_target_url or str(request.base_url).rstrip("/") + "/api/FynoWebhook"
        t = asyncio.create_task(_run_burst(pool, run_id, url, body.count, body.concurrency, auth))
        running.add(t)
        t.add_done_callback(running.discard)
        return _json({"id": run_id})

    @r.get("/runs")
    async def runs(limit: int = Query(20, ge=1, le=200)):
        rows = await get_pool().fetch("SELECT * FROM fyno_test_run ORDER BY id DESC LIMIT $1", limit)
        return _json([dict(x) for x in rows])

    @r.get("/lookup")
    async def lookup(msg_id: str = Query(..., min_length=1, max_length=200)):
        rows = await get_pool().fetch(
            "SELECT id, received_at, inserted_at, msg_id, status, channel, provider_name, "
            "custom_id, campaign_name, payload::text AS payload FROM fyno_delivery_report "
            "WHERE msg_id = $1 ORDER BY id", msg_id)
        return _json([dict(x) for x in rows])

    @r.get("/recent")
    async def recent(limit: int = Query(25, ge=1, le=200)):
        rows = await get_pool().fetch(
            "SELECT id, received_at, inserted_at, msg_id, status, channel, provider_name, "
            "recipient, custom_id, campaign_name FROM fyno_delivery_report ORDER BY id DESC LIMIT $1",
            limit)
        return _json([dict(x) for x in rows])

    @r.get("/sample")
    async def sample():
        return _json(make_payload())

    @r.get("/webhook-auth")
    async def webhook_auth():
        # short-lived credentials so the console's checks call the webhook like Fyno
        return _json({"mode": settings.webhook_auth, "headers": await webhook_headers(get_pool())})

    @r.get("/info")
    async def info():
        return _json({
            "webhook_auth": settings.webhook_auth,
            "flush_interval_ms": settings.flush_interval_ms,
            "batch_size": settings.batch_size,
            "max_buffer": settings.max_buffer,
        })

    @r.post("/reset")
    async def reset(body: ResetIn):
        if body.confirm != "RESET":
            raise HTTPException(400, 'send {"confirm": "RESET"}')
        await get_pool().execute(
            "TRUNCATE fyno_delivery_report, fyno_minute_stats, fyno_test_run RESTART IDENTITY")
        return _json({"status": "emptied"})

    return r


async def _run_burst(pool, run_id: int, url: str, count: int, concurrency: int,
                     auth: dict[str, str]) -> None:
    tag = f"TEST-{run_id}"
    headers = {"Content-Type": "application/json", **auth}
    codes: dict[str, int] = {}
    lat: list[float] = []
    state = {"next": 0, "ok": 0, "err": 0}

    async def progress_loop():
        while True:
            await asyncio.sleep(1)
            await pool.execute("UPDATE fyno_test_run SET sent=$2, ok=$3, errors=$4 WHERE id=$1",
                               run_id, len(lat), state["ok"], state["err"])

    prog: asyncio.Task | None = None
    try:
        conn = aiohttp.TCPConnector(limit=concurrency)
        timeout = aiohttp.ClientTimeout(total=120)
        async with aiohttp.ClientSession(connector=conn, timeout=timeout) as s:
            async def worker():
                while state["next"] < count:
                    state["next"] += 1
                    body = orjson.dumps(make_payload(tag))
                    t = time.perf_counter()
                    try:
                        async with s.post(url, data=body, headers=headers) as resp:
                            await resp.read()
                            key = str(resp.status)
                            if resp.status == 200:
                                state["ok"] += 1
                            else:
                                state["err"] += 1
                    except Exception as e:
                        key = type(e).__name__
                        state["err"] += 1
                    codes[key] = codes.get(key, 0) + 1
                    lat.append(time.perf_counter() - t)

            prog = asyncio.create_task(progress_loop())
            t0 = time.perf_counter()
            await asyncio.gather(*(worker() for _ in range(concurrency)))
            dt = time.perf_counter() - t0
            prog.cancel()
            await asyncio.gather(prog, return_exceptions=True)

        lat.sort()
        pct = lambda p: lat[min(len(lat) - 1, int(len(lat) * p))] * 1000  # noqa: E731
        await pool.execute(
            "UPDATE fyno_test_run SET status='verifying', sent=$2, ok=$3, errors=$4, duration_s=$5, "
            "req_per_s=$6, p50_ms=$7, p95_ms=$8, p99_ms=$9, max_ms=$10, codes=$11 WHERE id=$1",
            run_id, len(lat), state["ok"], state["err"], dt, len(lat) / dt,
            pct(.5), pct(.95), pct(.99), lat[-1] * 1000, orjson.dumps(codes).decode())

        # Every callback answered 200 must end up in the table. Wait for the batches to land.
        saved = 0
        deadline = time.monotonic() + 30 + settings.flush_interval_ms / 1000
        while time.monotonic() < deadline:
            saved = await pool.fetchval(
                "SELECT count(*) FROM fyno_delivery_report "
                "WHERE campaign_name = $1 AND received_at >= (SELECT started_at - interval '5 s' "
                "FROM fyno_test_run WHERE id = $2)", tag, run_id)
            await pool.execute("UPDATE fyno_test_run SET saved=$2 WHERE id=$1", run_id, saved)
            if saved >= state["ok"]:
                break
            await asyncio.sleep(1)

        passed = saved == state["ok"] and state["err"] == 0
        note = ("all callbacks answered 200 and saved" if passed else
                f"{state['err']} requests failed" if saved == state["ok"] else
                f"{state['ok'] - saved} accepted callbacks not found in the table")
        await pool.execute(
            "UPDATE fyno_test_run SET status=$2, saved=$3, finished_at=now(), note=$4 WHERE id=$1",
            run_id, "passed" if passed else "failed", saved, note)
    except Exception as e:
        log.exception("burst %s crashed", run_id)
        if prog:
            prog.cancel()
        await pool.execute(
            "UPDATE fyno_test_run SET status='failed', finished_at=now(), note=$2 WHERE id=$1",
            run_id, f"generator error: {type(e).__name__}")
