import base64
from datetime import datetime, timedelta, timezone

import jwt
import orjson
import pytest

from app import security
from app.config import settings
from app.testkit import make_payload

from .conftest import ADMIN, TOKEN, VIEWER, signed_in, wait_rows

URL = "/api/FynoWebhook"
CLIENT = ("fyno", "fyno-secret-0123456789")
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
XRW = {"X-Requested-With": "fetch"}


@pytest.fixture
def oauth_only(monkeypatch):
    monkeypatch.setattr(settings, "webhook_auth", "oauth")
    security._token_cache.clear()
    security._client_cache.clear()
    yield
    security._token_cache.clear()
    security._client_cache.clear()


async def get_token(client, cid=CLIENT[0], secret=CLIENT[1]):
    return await client.post("/token", content=f"grant_type=client_credentials&client_id={cid}&client_secret={secret}",
                             headers=FORM)


def bearer(tok: str) -> dict:
    return {"Authorization": "Bearer " + tok}


# ---------------------------------------------------------------- /token (OWIN OAuth server)
async def test_client_credentials_issues_owin_style_token(client):
    r = await get_token(client)
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "bearer" and body["expires_in"] == settings.access_token_minutes * 60
    assert r.headers["cache-control"] == "no-store"
    assert jwt.decode(body["access_token"], settings.secret_key, algorithms=["HS256"])["typ"] == "client"


async def test_client_credentials_in_basic_header(client):
    basic = base64.b64encode(f"{CLIENT[0]}:{CLIENT[1]}".encode()).decode()
    r = await client.post("/token", content="grant_type=client_credentials",
                          headers={**FORM, "Authorization": "Basic " + basic})
    assert r.status_code == 200


async def test_wrong_client_secret_is_invalid_client(client, writer):
    r = await get_token(client, secret="wrong")
    assert r.status_code == 401 and r.json()["error"] == "invalid_client"
    assert await writer.pool.fetchval("SELECT count(*) FROM auth_event WHERE event = 'token_denied'") >= 1


async def test_unsupported_grant(client):
    r = await client.post("/token", content="grant_type=implicit", headers=FORM)
    assert r.status_code == 400 and r.json()["error"] == "unsupported_grant_type"


# ---------------------------------------------------------------- webhook in oauth mode
async def test_webhook_accepts_bearer_and_saves(client, writer, oauth_only):
    tok = (await get_token(client)).json()["access_token"]
    p = make_payload("PYTEST")
    assert (await client.post(URL, content=orjson.dumps(p), headers=bearer(tok))).status_code == 200
    assert len(await wait_rows(writer.pool, p["msg_id"])) == 1


async def test_webhook_rejects_missing_shared_and_forged_credentials(client, oauth_only):
    body = orjson.dumps(make_payload("PYTEST"))
    assert (await client.post(URL, content=body)).status_code == 401
    assert (await client.post(URL, content=body, headers=TOKEN)).status_code == 401  # header not allowed in oauth mode
    forged = jwt.encode({"sub": "fyno", "typ": "client", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
                        "some-other-key-0123456789-0123456789", algorithm="HS256")
    assert (await client.post(URL, content=body, headers=bearer(forged))).status_code == 401
    expired, _ = security.issue("fyno", "client", timedelta(seconds=-5))
    assert (await client.post(URL, content=body, headers=bearer(expired))).status_code == 401
    user_tok, _ = security.issue("admin", "user", timedelta(minutes=5), sv=1)
    assert (await client.post(URL, content=body, headers=bearer(user_tok))).status_code == 401  # wrong token type


async def test_disabled_client_is_refused(client, writer, oauth_only):
    tok = (await get_token(client)).json()["access_token"]
    await writer.pool.execute("UPDATE api_client SET active = false WHERE client_id = 'fyno'")
    try:
        security._client_cache.clear()
        assert (await client.post(URL, content=orjson.dumps(make_payload()), headers=bearer(tok))).status_code == 401
        assert (await get_token(client)).status_code == 401
    finally:
        await writer.pool.execute("UPDATE api_client SET active = true WHERE client_id = 'fyno'")


async def test_webhook_keeps_working_when_db_is_down(client, oauth_only, monkeypatch):
    tok = (await get_token(client)).json()["access_token"]
    monkeypatch.setattr(security, "_get_pool", lambda: None)  # database unreachable
    r = await client.post(URL, content=orjson.dumps(make_payload()), headers=bearer(tok))
    assert r.status_code == 200  # signature trusted, callback goes to the buffer/spool


# ---------------------------------------------------------------- login & sessions
async def test_pages_need_login(client):
    r = await client.get("/dashboard")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/dashboard"
    assert (await client.get("/api/stats/live")).status_code == 401
    assert (await client.get("/api/test/runs")).status_code == 401
    assert (await client.get("/login")).status_code == 200


async def test_login_sets_secure_session_cookie(client, writer):
    r = await client.post("/auth/login", json={"username": "ADMIN", "password": ADMIN[1]}, headers=XRW)
    assert r.status_code == 200 and r.json()["role"] == "admin"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert (await writer.pool.fetchval("SELECT password_hash FROM app_user WHERE username='admin'")).startswith("scrypt$")


async def test_wrong_password_and_lockout(client, writer):
    async with writer.pool.acquire() as c:
        await security.create_user(c, "locky", "Locky-Pass-12345", "viewer")
    for _ in range(settings.login_max_failures):
        r = await client.post("/auth/login", json={"username": "locky", "password": "nope"}, headers=XRW)
        assert r.status_code == 401
    r = await client.post("/auth/login", json={"username": "locky", "password": "Locky-Pass-12345"}, headers=XRW)
    assert r.status_code == 401 and "Too many" in r.json()["error"]  # correct password, but locked
    assert await writer.pool.fetchval("SELECT count(*) FROM auth_event WHERE event='locked' AND principal='locky'") == 1


async def test_login_needs_csrf_header(client):
    r = await client.post("/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
    assert r.status_code == 403


async def test_viewer_cannot_use_test_console(viewer):
    assert (await viewer.get("/dashboard")).status_code == 200
    assert (await viewer.get("/api/stats/live")).status_code == 200
    assert (await viewer.get("/test")).status_code == 403
    assert (await viewer.get("/api/test/runs")).status_code == 403


async def test_cookie_changes_need_csrf_header(admin):
    r = await admin.post("/api/test/reset", json={"confirm": "nope"})
    assert r.status_code == 403  # no X-Requested-With
    r = await admin.post("/api/test/reset", json={"confirm": "nope"}, headers=XRW)
    assert r.status_code == 400  # past the CSRF check, rejected by the confirm check


async def test_tampered_cookie_is_refused(app_ctx):
    c = await signed_in(app_ctx[2], VIEWER)
    tok = c.cookies.get(security.COOKIE)
    head, body, sig = tok.split(".")
    claims = orjson.loads(base64.urlsafe_b64decode(body + "=="))
    claims["sub"] = "admin"  # try to become admin
    fake = ".".join([head, base64.urlsafe_b64encode(orjson.dumps(claims)).decode().rstrip("="), sig])
    c.cookies.set(security.COOKIE, fake)
    assert (await c.get("/api/stats/live")).status_code == 401
    await c.aclose()


async def test_logout_everywhere_revokes_old_sessions(app_ctx):
    a = await signed_in(app_ctx[2], VIEWER)
    b = await signed_in(app_ctx[2], VIEWER)
    assert (await b.post("/auth/logout?everywhere=true", headers=XRW)).status_code == 200
    assert (await a.get("/api/stats/live")).status_code == 401  # other browser signed out too
    await a.aclose(); await b.aclose()


async def test_password_grant_token_works_for_api(client):
    r = await client.post("/token", content=f"grant_type=password&username={VIEWER[0]}&password={VIEWER[1]}",
                          headers=FORM)
    assert r.status_code == 200
    tok = r.json()["access_token"]
    assert (await client.get("/api/stats/daily?days=1", headers=bearer(tok))).status_code == 200
    r = await client.post("/token", content=f"grant_type=password&username={VIEWER[0]}&password=bad", headers=FORM)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


async def test_security_headers_on_pages(admin):
    r = await admin.get("/dashboard")
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
