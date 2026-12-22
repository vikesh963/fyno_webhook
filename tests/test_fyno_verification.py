"""Fyno "Web Token" endpoint verification: echo ?fyno_token back, no login needed."""
from app.config import settings

URL = "/api/FynoWebhook"


async def test_get_echoes_fyno_token(client):
    r = await client.get(URL, params={"fyno_token": "abc123XYZ"})
    assert r.status_code == 200 and r.text == "abc123XYZ"
    assert r.headers["content-type"].startswith("text/plain")
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_post_echoes_fyno_token_without_auth(client, monkeypatch):
    monkeypatch.setattr(settings, "webhook_auth", "oauth")
    r = await client.post(URL, params={"fyno_token": "tok-1.2_3"}, content=b"")
    assert r.status_code == 200 and r.text == "tok-1.2_3"


async def test_unsafe_token_is_not_reflected(client):
    r = await client.get(URL, params={"fyno_token": "<script>alert(1)</script>"})
    assert r.status_code == 400 and "<script>" not in r.text


async def test_user_token_must_match_when_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "fyno_verify_user_token", "my-secret-ut")
    assert (await client.get(URL, params={"fyno_token": "abc"})).status_code == 401
    assert (await client.get(URL, params={"fyno_token": "abc", "user_token": "wrong"})).status_code == 401
    r = await client.get(URL, params={"fyno_token": "abc", "user_token": "my-secret-ut"})
    assert r.status_code == 200 and r.text == "abc"


async def test_get_without_token_is_405_and_post_still_needs_auth(client, monkeypatch):
    monkeypatch.setattr(settings, "webhook_auth", "oauth")
    assert (await client.get(URL)).status_code == 405
    assert (await client.post(URL, json={"msg_id": "x"})).status_code == 401
