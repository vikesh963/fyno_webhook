"""Fire N Fyno-like callbacks at the webhook with C concurrent connections.

    python loadtest.py --url http://localhost:8000/api/FynoWebhook -n 100000 -c 1000

One Python client process tops out at a few thousand requests/s. For the full
production test run a native tool from another machine, e.g.
    oha -n 100000 -c 2000 -m POST -H "Content-Type: application/json" -D body.json <url>
"""

import argparse
import asyncio
import random
import time
import uuid

import aiohttp
import orjson

STATUSES = ["Delivered"] * 5 + ["Read"] * 2 + ["Sent", "Failed", "Undelivered"]
CHANNELS = ["sms", "whatsapp", "email"]
PROVIDERS = ["meta", "gupshup", "kaleyra", "ses"]


def payload() -> bytes:
    mid = uuid.uuid4().hex[:12]
    return orjson.dumps({
        "msg_id": "fyno_msg_" + mid, "custom_id": "TAPLEND" + mid[:8], "request_ts": "2026-12-23 04:30:00",
        "distinct_id": "user_" + mid.upper(), "to": f"91{random.randint(7000000000, 9999999999)}",
        "channel": random.choice(CHANNELS), "notification_event": "loan_disbursed",
        "template": "loan_disbursed_whatsapp", "provider": random.choice(PROVIDERS),
        "provider_template_id": "loan_disbursed_en", "integration": "whatsapp_prod", "routing": "default",
        "campaign_name": "loadtest", "credits_used": 1, "submission_status": "submitted",
        "response_msg": "Message was successfully submitted to the provider",
        "final_status": random.choice(STATUSES), "delivery_statuses": "Delivered", "whatsapp_replies": "",
        "delivered_ts": "2026-12-23 04:30:08", "answered_read_open_ts": "2026-12-23 04:31:12",
        "clicked_keypress_ts": "", "deleted_ts": "", "undelivered_ts": "", "noanswer_ts": "", "denied_ts": "",
    })


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000/api/FynoWebhook")
    ap.add_argument("-n", type=int, default=20000)
    ap.add_argument("-c", type=int, default=500)
    ap.add_argument("--token", default="")
    a = ap.parse_args()

    headers = {"Content-Type": "application/json"}
    if a.token:
        headers["X-Webhook-Token"] = a.token
    bodies = [payload() for _ in range(a.n)]
    codes: dict = {}
    lat: list[float] = []
    nxt = 0

    conn = aiohttp.TCPConnector(limit=a.c, force_close=False)
    async with aiohttp.ClientSession(connector=conn, timeout=aiohttp.ClientTimeout(total=120)) as s:
        async def worker():
            nonlocal nxt
            while nxt < a.n:
                body = bodies[nxt]
                nxt += 1
                t = time.perf_counter()
                try:
                    async with s.post(a.url, data=body, headers=headers) as r:
                        await r.read()
                        codes[r.status] = codes.get(r.status, 0) + 1
                except Exception as e:
                    codes[type(e).__name__] = codes.get(type(e).__name__, 0) + 1
                lat.append(time.perf_counter() - t)

        t0 = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(a.c)))
        dt = time.perf_counter() - t0

    lat.sort()
    pct = lambda p: lat[min(len(lat) - 1, int(len(lat) * p))] * 1000
    print(f"{a.n} requests, {a.c} concurrent, {dt:.1f}s -> {a.n / dt:,.0f} req/s")
    print(f"latency ms  p50 {pct(.5):.1f}  p95 {pct(.95):.1f}  p99 {pct(.99):.1f}  max {lat[-1]*1000:.1f}")
    print("responses", codes)


if __name__ == "__main__":
    asyncio.run(main())
