"""Raw callback download by date range (CSV)."""
import csv
import io
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.testkit import make_payload

from .conftest import TOKEN, wait_rows

URL = "/api/export/callbacks.csv"
TODAY = datetime.now(ZoneInfo("Asia/Kolkata")).date()


def rows_of(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


async def send(client, writer, **fields):
    p = {**make_payload(), **fields}
    assert (await client.post("/api/FynoWebhook", json=p, headers=TOKEN)).status_code == 200
    assert await wait_rows(writer.pool, p["msg_id"])
    return p


async def test_export_today_with_filters(client, viewer, writer):
    a = await send(client, writer, msg_id="exp-a", status="DELIVERED", channel="sms", recipient="+919800000001")
    b = await send(client, writer, msg_id="exp-b", status="FAILED", channel="whatsapp", message="=HYPERLINK(1)")
    r = await viewer.get(URL, params={"from": str(TODAY), "to": str(TODAY)})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert f'fyno_callbacks_{TODAY}.csv' in r.headers["content-disposition"]
    rows = {x["msg_id"]: x for x in rows_of(r.text)}
    assert {"exp-a", "exp-b"} <= rows.keys()
    assert list(rows_of(r.text)[0].keys())[:3] == ["received_at", "msg_id", "status"]
    assert rows["exp-a"]["recipient"] == "+919800000001"        # phone numbers untouched
    assert rows["exp-b"]["message"] == "'=HYPERLINK(1)"          # formula neutralised
    only = rows_of((await viewer.get(URL, params={"from": str(TODAY), "to": str(TODAY), "status": "FAILED"})).text)
    assert {x["msg_id"] for x in only} >= {"exp-b"} and all(x["status"] == "FAILED" for x in only)
    ch = rows_of((await viewer.get(URL, params={"from": str(TODAY), "to": str(TODAY), "channel": "sms"})).text)
    assert all(x["channel"] == "sms" for x in ch) and "exp-a" in {x["msg_id"] for x in ch}


async def test_export_other_days_excluded(viewer):
    old = TODAY - timedelta(days=10)
    r = await viewer.get(URL, params={"from": str(old), "to": str(old)})
    assert r.status_code == 200 and rows_of(r.text) == []


async def test_export_validation_and_login(client, viewer):
    assert (await client.get(URL, params={"from": str(TODAY), "to": str(TODAY)})).status_code == 401
    assert (await viewer.get(URL, params={"from": "bad", "to": str(TODAY)})).status_code == 400
    assert (await viewer.get(URL, params={"from": str(TODAY), "to": str(TODAY - timedelta(days=1))})).status_code == 400
    assert (await viewer.get(URL, params={"from": str(TODAY - timedelta(days=92)), "to": str(TODAY)})).status_code == 400
    assert (await viewer.get(URL, params={"to": str(TODAY)})).status_code == 422
