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

STATUSES = ["DELIVERED"] * 7 + ["SENT", "FAILED", "READ"]
CHANNELS = ["sms", "whatsapp", "email"]
PROVIDERS = ["gupshup", "kaleyra", "ses"]


def payload() -> bytes:
    mid = uuid.uuid4().hex
    return orjson.dumps({
        "msg_id": mid, "status": random.choice(STATUSES), "custom_id": "C" + mid[:10],
        "recipient": f"91{random.randint(7000000000, 9999999999)}",
        "providername": random.choice(PROVIDERS), "message": "Your EMI is due",
        "requesttime": "2026-12-22 10:00:00", "deliverytime": "2026-12-22 10:00:03",
        "account_name": "Live", "reference_msg_id": "C" + mid[:10],
        "order_id": str(random.randint(1, 10**8)), "category": "reminder",
        "channel": random.choice(CHANNELS),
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
