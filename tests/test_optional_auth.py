"""WEBHOOK_AUTH=optional: no credentials accepted; credentials that are sent must be valid."""
import pytest

from app import security
from app.config import settings
from app.testkit import make_payload

from .conftest import TOKEN, wait_rows

URL = "/api/FynoWebhook"
CLIENT = ("fyno", "fyno-secret-0123456789")


@pytest.fixture(autouse=True)
def optional(monkeypatch):
    monkeypatch.setattr(settings, "webhook_auth", "optional")
    security._token_cache.clear()
    yield
    security._token_cache.clear()


async def test_no_auth_is_accepted_and_saved(client, writer):
    p = {**make_payload(), "msg_id": "noauth-ok-1"}
    assert (await client.post(URL, json=p)).status_code == 200
    assert len(await wait_rows(writer.pool, "noauth-ok-1")) == 1


async def test_valid_bearer_is_accepted(client):
    r = await client.post("/token", data={"grant_type": "client_credentials",
                                          "client_id": CLIENT[0], "client_secret": CLIENT[1]})
    tok = r.json()["access_token"]
    assert (await client.post(URL, json=make_payload(), headers={"Authorization": "Bearer " + tok})).status_code == 200


async def test_wrong_credentials_are_still_refused(client):
    assert (await client.post(URL, json=make_payload(), headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await client.post(URL, json=make_payload(), headers={"X-Webhook-Token": "wrong-value-123456"})).status_code == 401
    assert (await client.post(URL, json=make_payload(), headers=TOKEN)).status_code == 200
