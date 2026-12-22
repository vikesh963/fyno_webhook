"""API tokens created on the API tokens page (admin) and used as Bearer tokens."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app import security
from app.config import settings
from app.testkit import make_payload

from .conftest import wait_rows

URL = "/api/FynoWebhook"
XRW = {"X-Requested-With": "fetch"}


def bearer(tok: str) -> dict:
    return {"Authorization": "Bearer " + tok}


@pytest.fixture(autouse=True)
def oauth_only(monkeypatch):
    monkeypatch.setattr(settings, "webhook_auth", "oauth")
    for c in (security._token_cache, security._client_cache, security._apikey_cache):
        c.clear()
    yield
    for c in (security._token_cache, security._client_cache, security._apikey_cache):
        c.clear()


async def create(admin, scopes, name="test token", days=365):
    r = await admin.post("/api/tokens", json={"name": name, "scopes": scopes, "expires_days": days}, headers=XRW)
    assert r.status_code == 200, r.text
    return r.json()


async def test_webhook_scope_token_is_accepted_on_webhook(admin, client, writer):
    t = await create(admin, ["webhook"])
    assert t["status"] == "active" and t["hint"] == "…" + t["token"][-6:]
    p = {**make_payload(), "msg_id": "apikey-ok-1"}
    r = await client.post(URL, json=p, headers=bearer(t["token"]))
    assert r.status_code == 200
    assert len(await wait_rows(writer.pool, "apikey-ok-1")) == 1


async def test_read_scope_token_cannot_post_webhook(admin, client):
    t = await create(admin, ["read"])
    r = await client.post(URL, json=make_payload(), headers=bearer(t["token"]))
    assert r.status_code == 401


async def test_read_scope_token_reads_stats_but_not_admin(admin, client):
    t = await create(admin, ["read"])
    assert (await client.get("/api/stats/daily", headers=bearer(t["token"]))).status_code == 200
    assert (await client.get("/api/tokens", headers=bearer(t["token"]))).status_code == 403


async def test_webhook_scope_token_cannot_read_stats(admin, client):
    t = await create(admin, ["webhook"])
    assert (await client.get("/api/stats/daily", headers=bearer(t["token"]))).status_code == 401


async def test_revoked_token_is_refused(admin, client):
    t = await create(admin, ["webhook", "read"])
    assert (await client.post(URL, json=make_payload(), headers=bearer(t["token"]))).status_code == 200
    r = await admin.post(f"/api/tokens/{t['id']}/revoke", headers=XRW)
    assert r.status_code == 200
    # this worker forgets it at once; others re-check within APIKEY_RECHECK_SECONDS
    assert (await client.post(URL, json=make_payload(), headers=bearer(t["token"]))).status_code == 401
    assert (await client.get("/api/stats/daily", headers=bearer(t["token"]))).status_code == 401
    listed = {x["id"]: x for x in (await admin.get("/api/tokens")).json()}
    assert listed[t["id"]]["status"] == "revoked" and listed[t["id"]]["revoked_by"] == "admin"
    assert (await admin.post(f"/api/tokens/{t['id']}/revoke", headers=XRW)).status_code == 404


async def test_revoke_reaches_other_workers_after_recheck(admin, client, monkeypatch):
    t = await create(admin, ["webhook"])
    assert (await client.post(URL, json=make_payload(), headers=bearer(t["token"]))).status_code == 200
    # simulate another worker: revoke directly in the DB, cache still says usable
    await security._db().execute("UPDATE api_token SET revoked_at = now() WHERE id = $1", t["id"])
    assert (await client.post(URL, json=make_payload(), headers=bearer(t["token"]))).status_code == 200
    monkeypatch.setattr(security, "APIKEY_RECHECK_SECONDS", 0)
    assert (await client.post(URL, json=make_payload(), headers=bearer(t["token"]))).status_code == 401


async def test_expired_token_is_refused(client, writer):
    tid = await writer.pool.fetchval(
        "INSERT INTO api_token (name, scopes, hint, created_by, expires_at) "
        "VALUES ('old', '{webhook}', '', 'admin', now() - interval '1 minute') RETURNING id")
    tok = jwt.encode({"sub": "old", "typ": "apikey", "tid": tid, "scp": ["webhook"],
                      "exp": datetime.now(timezone.utc) - timedelta(minutes=1)}, settings.secret_key, "HS256")
    assert (await client.post(URL, json=make_payload(), headers=bearer(tok))).status_code == 401


async def test_forged_token_is_refused(client):
    tok = jwt.encode({"sub": "x", "typ": "apikey", "tid": 1, "scp": ["webhook"],
                      "exp": datetime.now(timezone.utc) + timedelta(days=1)}, "not-the-key-0123456789-abcdefghij", "HS256")
    assert (await client.post(URL, json=make_payload(), headers=bearer(tok))).status_code == 401


async def test_viewer_cannot_manage_tokens(viewer):
    assert (await viewer.get("/api/tokens")).status_code == 403
    r = await viewer.post("/api/tokens", json={"name": "x", "scopes": ["webhook"]}, headers=XRW)
    assert r.status_code == 403
    assert (await viewer.get("/tokens", follow_redirects=False)).status_code == 403


async def test_create_needs_csrf_header_and_valid_input(admin):
    assert (await admin.post("/api/tokens", json={"name": "x", "scopes": ["webhook"]})).status_code == 403
    assert (await admin.post("/api/tokens", json={"name": "x", "scopes": ["admin"]}, headers=XRW)).status_code == 400
    assert (await admin.post("/api/tokens", json={"name": "x", "scopes": []}, headers=XRW)).status_code == 422
    assert (await admin.post("/api/tokens", json={"name": "<b>", "scopes": ["read"]}, headers=XRW)).status_code == 422


async def test_list_never_returns_the_token(admin):
    t = await create(admin, ["webhook"], name="listed")
    body = (await admin.get("/api/tokens")).text
    assert t["token"] not in body and "listed" in body


async def test_never_expiring_token_and_last_used(admin, client, writer):
    t = await create(admin, ["webhook"], days=0)
    assert t["never_expires"] is True
    assert (await client.post(URL, json=make_payload(), headers=bearer(t["token"]))).status_code == 200
    await security.flush_token_usage()
    assert await writer.pool.fetchval("SELECT last_used_at IS NOT NULL FROM api_token WHERE id = $1", t["id"])


async def test_tokens_page_for_admin(admin):
    r = await admin.get("/tokens")
    assert r.status_code == 200 and "API tokens" in r.text
