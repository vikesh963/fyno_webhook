"""Tests run against a real PostgreSQL in a separate database (fyno_pytest), created if missing.

    docker compose up -d postgres
    pytest

Override with TEST_DATABASE_URL. The database is emptied at the start of every run.
"""

import asyncio
import os
import tempfile

# Settings are read at import time, so set them before importing the app.
TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql://fyno:fyno@localhost:55432/fyno_pytest")
SPOOL = tempfile.mkdtemp(prefix="fyno_spool_")
os.environ.update(
    DATABASE_URL=TEST_DB,
    TEST_MODE="1",
    SECRET_KEY="pytest-secret-key-0123456789-abcdefghijklmnop",
    WEBHOOK_AUTH="either",               # tests switch to "oauth" where it matters
    WEBHOOK_TOKEN="test-token-0123456789",
    COOKIE_SECURE="0",                   # the test client talks plain http
    ADMIN_USERNAME="admin",
    ADMIN_PASSWORD="Admin-Pass-12345",
    FYNO_CLIENT_ID="fyno",
    FYNO_CLIENT_SECRET="fyno-secret-0123456789",
    FLUSH_INTERVAL_MS="100",
    SPOOL_DIR=SPOOL,
    SPOOL_REPLAY_SECONDS="3600",  # tests trigger the replay themselves
    HEARTBEAT_SECONDS="1",
)

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

TOKEN = {"X-Webhook-Token": "test-token-0123456789"}
ADMIN = ("admin", "Admin-Pass-12345")
VIEWER = ("viewer1", "Viewer-Pass-12345")


async def _ensure_database() -> None:
    base, name = TEST_DB.rsplit("/", 1)
    conn = await asyncpg.connect(base + "/postgres")
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


@pytest.fixture(scope="session")
async def app_ctx():
    try:
        await _ensure_database()
    except OSError as e:
        pytest.exit(f"PostgreSQL not reachable at {TEST_DB} ({e}). Run: docker compose up -d postgres", 2)

    from app import security
    from app.main import app, writer

    # what the app lifespan does (httpx's ASGITransport does not run the lifespan)
    security.init(lambda: writer.pool)
    await writer.start()
    assert writer.pool is not None, "writer could not connect"
    await writer.pool.execute(
        "TRUNCATE fyno_delivery_report, fyno_minute_stats, fyno_worker_stats, fyno_test_run, "
        "app_user, api_client, api_token, auth_event RESTART IDENTITY")
    await security.bootstrap()
    async with writer.pool.acquire() as c:
        await security.create_user(c, VIEWER[0], VIEWER[1], "viewer")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, writer, transport
    await writer.stop()


@pytest.fixture
def client(app_ctx):
    """Anonymous client (no cookies)."""
    app_ctx[0].cookies.clear()
    return app_ctx[0]


async def signed_in(transport, user: tuple[str, str]) -> httpx.AsyncClient:
    c = httpx.AsyncClient(transport=transport, base_url="http://test")
    r = await c.post("/auth/login", json={"username": user[0], "password": user[1]},
                     headers={"X-Requested-With": "fetch"})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
async def admin(app_ctx):
    c = await signed_in(app_ctx[2], ADMIN)
    yield c
    await c.aclose()


@pytest.fixture
async def viewer(app_ctx):
    c = await signed_in(app_ctx[2], VIEWER)
    yield c
    await c.aclose()


@pytest.fixture
def writer(app_ctx):
    return app_ctx[1]


async def wait_rows(pool, msg_id: str, want: int = 1, timeout: float = 5.0) -> list:
    """Poll until the batch writer has saved `want` rows for msg_id."""
    deadline = asyncio.get_running_loop().time() + timeout
    rows = []
    while asyncio.get_running_loop().time() < deadline:
        rows = await pool.fetch("SELECT * FROM fyno_delivery_report WHERE msg_id = $1", msg_id)
        if len(rows) >= want:
            break
        await asyncio.sleep(0.05)
    return rows
