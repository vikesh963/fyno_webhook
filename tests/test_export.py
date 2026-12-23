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
    await send(client, writer, msg_id="exp-a", final_status="Delivered", channel="sms", to="+919800000001", credits_used=2)
    await send(client, writer, msg_id="exp-b", final_status="Failed", channel="whatsapp", response_msg="=HYPERLINK(1)")
    r = await viewer.get(URL, params={"from": str(TODAY), "to": str(TODAY)})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert f'fyno_callbacks_{TODAY}.csv' in r.headers["content-disposition"]
    rows = {x["msg_id"]: x for x in rows_of(r.text)}
    assert {"exp-a", "exp-b"} <= rows.keys()
    # headers are Fyno's own field names, in payload order
    assert list(rows_of(r.text)[0].keys()) == [
        "received_at", "msg_id", "custom_id", "request_ts", "distinct_id", "to", "channel",
        "notification_event", "template", "provider", "provider_template_id", "integration", "routing",
        "campaign_name", "credits_used", "submission_status", "response_msg", "final_status",
        "delivery_statuses", "whatsapp_replies", "delivered_ts", "answered_read_open_ts",
        "clicked_keypress_ts", "deleted_ts", "undelivered_ts", "noanswer_ts", "denied_ts",
        "request_id", "provider_msg_id", "dlrtime", "msg_content", "custom1", "custom2", "custom3", "version"]
    assert rows["exp-a"]["to"] == "+919800000001"                # phone numbers untouched
    assert rows["exp-a"]["credits_used"] == "2"
    assert rows["exp-b"]["response_msg"] == "'=HYPERLINK(1)"     # formula neutralised
    only = rows_of((await viewer.get(URL, params={"from": str(TODAY), "to": str(TODAY), "status": "Failed"})).text)
    assert {x["msg_id"] for x in only} >= {"exp-b"} and all(x["final_status"] == "Failed" for x in only)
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
