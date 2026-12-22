"""Fyno delivery-report webhook + performance dashboard.

POST /api/FynoWebhook      Fyno callback (Bearer token from /token, see WEBHOOK_AUTH)
GET|POST /api/FynoWebhook?fyno_token=X   Fyno endpoint verification: answers X (no login)
POST /token                OAuth token (client_credentials for Fyno, password for scripts)
GET  /login                sign-in page; POST /auth/login, POST /auth/logout, GET /auth/me
GET  /health               liveness, buffer depth of this worker (no login)
GET  /dashboard            performance + daily report UI            (viewer or admin)
GET  /api/stats/...        dashboard data                           (viewer or admin)
GET  /api/export/callbacks.csv?from=&to=[&status=&channel=]  raw callbacks by date (viewer or admin)
GET  /test, /api/test/...  test console, only when TEST_MODE=1      (admin)
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

import orjson
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse

from . import security, stats
from .config import settings
from .security import LoginRequired, require
from .writer import BatchWriter, now_utc, to_record

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

writer = BatchWriter()
STATIC = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    security.init(lambda: writer.pool)  # refuses to start without a proper SECRET_KEY
    await writer.start()
    try:
        await security.bootstrap()
    except Exception as e:
        logging.getLogger("fyno").error("account bootstrap failed (%s)", type(e).__name__)

    async def token_usage_loop():  # API token "last used" in one UPDATE every 10 s
        while True:
            await asyncio.sleep(10)
            await security.flush_token_usage()

    usage = asyncio.create_task(token_usage_loop())
    yield
    usage.cancel()
    await security.flush_token_usage()
    await writer.stop()


app = FastAPI(title="Fyno DLR webhook", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)
app.add_exception_handler(LoginRequired, security.login_required_handler)
app.include_router(security.build_router())

_OK = b'{"status":"ok"}'
_JSON = "application/json"
_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                               "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                               "frame-ancestors 'none'; form-action 'self'",
}


def _reply(code: int, body: bytes = _OK, headers: dict | None = None) -> Response:
    return Response(content=body, status_code=code, media_type=_JSON, headers=headers)


def _page(name: str) -> FileResponse:
    return FileResponse(STATIC / name, headers=_PAGE_HEADERS)


# ---------------------------------------------------------------------------
# Webhook: no DB call in the request. Check auth, parse, buffer, answer.
# ---------------------------------------------------------------------------
_VERIFY_TOKEN = re.compile(r"^[A-Za-z0-9_\-.]{1,256}$")


def _fyno_verification(request: Request) -> Response | None:
    """Fyno "Web Token" verification: Fyno calls the URL with ?fyno_token=<value> (and
    ?user_token=<value> if one was typed in Fyno) and expects the same value back.
    Answered without login because Fyno's check sends none; only a plain token is echoed,
    as text/plain, so the endpoint cannot be used to reflect script into a page."""
    token = request.query_params.get("fyno_token")
    if token is None:
        return None
    expected = settings.fyno_verify_user_token
    if expected and not hmac.compare_digest(
            request.query_params.get("user_token", "").encode(), expected.encode()):
        return _reply(401, b'{"status":"unauthorized"}')
    if not _VERIFY_TOKEN.match(token):
        return _reply(400, b'{"status":"invalid fyno_token"}')
    logging.getLogger("fyno").info("fyno endpoint verification answered")
    return Response(content=token, media_type="text/plain",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@app.get("/api/FynoWebhook")
async def fyno_webhook_verify(request: Request) -> Response:
    return _fyno_verification(request) or _reply(405, b'{"status":"use POST"}', {"Allow": "POST"})


@app.post("/api/FynoWebhook")
async def fyno_webhook(request: Request) -> Response:
    verify = _fyno_verification(request)
    if verify is not None:
        return verify
    if not await security.webhook_allowed(request):
        return _reply(401, b'{"status":"unauthorized"}', {"WWW-Authenticate": "Bearer"})

    raw = await request.body()
    try:
        data = orjson.loads(raw)
    except orjson.JSONDecodeError:
        writer.bad_payload += 1
        return _reply(400, b'{"status":"invalid json"}')

    received_at = now_utc()
    if isinstance(data, dict):
        items = [(data, raw)]
    elif isinstance(data, list) and all(isinstance(x, dict) for x in data):
        items = [(x, orjson.dumps(x)) for x in data]  # in case Fyno ever batches
    else:
        writer.bad_payload += 1
        return _reply(400, b'{"status":"expected a JSON object"}')

    for payload, body in items:
        if not writer.add(to_record(payload, body, received_at)):
            # Buffer full: tell Fyno to retry rather than lose the report.
            return _reply(503, b'{"status":"busy"}', {"Retry-After": "5"})
    return _reply(200)


@app.get("/health")
async def health() -> Response:
    return _reply(200, orjson.dumps({"status": "ok", "db": writer.db_ok, "pending": writer.pending}))


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
def _pool():
    if writer.pool is None:
        raise HTTPException(503, "database not reachable")
    return writer.pool


@app.get("/login", include_in_schema=False)
async def login_page() -> FileResponse:
    return _page("login.html")


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/dashboard", include_in_schema=False, dependencies=[Depends(require("viewer", page=True))])
async def dashboard() -> FileResponse:
    return _page("dashboard.html")


@app.get("/tokens", include_in_schema=False, dependencies=[Depends(require("admin", page=True))])
async def tokens_page() -> FileResponse:
    return _page("tokens.html")


if settings.test_mode:
    from .testkit import build_router

    logging.getLogger("fyno").warning("TEST_MODE is on: /test console enabled. Never use in production.")
    app.include_router(build_router(_pool), dependencies=[Depends(require("admin"))])

    @app.get("/test", include_in_schema=False, dependencies=[Depends(require("admin", page=True))])
    async def test_console() -> FileResponse:
        return _page("test.html")


# ---------------------------------------------------------------------------
# Dashboard data
# ---------------------------------------------------------------------------
_viewer = [Depends(require("viewer"))]


@app.get("/api/stats/live", dependencies=_viewer)
async def stats_live() -> Response:
    return _reply(200, orjson.dumps(await stats.live(_pool())))


@app.get("/api/stats/daily", dependencies=_viewer)
async def stats_daily(days: int = Query(30, ge=1, le=366)) -> Response:
    return _reply(200, orjson.dumps(await stats.daily(_pool(), days)))


@app.get("/api/stats/daily.csv", dependencies=_viewer)
async def stats_daily_csv(days: int = Query(30, ge=1, le=366)) -> Response:
    report = await stats.daily(_pool(), days)
    return Response(
        stats.daily_csv(report), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="fyno_daily_{days}d.csv"'},
    )


@app.get("/api/export/callbacks.csv", dependencies=_viewer)
async def export_callbacks(
    date_from: str = Query(..., alias="from"), date_to: str = Query(..., alias="to"),
    status: str | None = Query(None, max_length=50), channel: str | None = Query(None, max_length=50),
) -> StreamingResponse:
    try:
        d1, d2 = stats.parse_day(date_from), stats.parse_day(date_to)
    except ValueError:
        raise HTTPException(400, "from and to must be YYYY-MM-DD")
    if d2 < d1:
        raise HTTPException(400, "'to' is before 'from'")
    if (d2 - d1).days + 1 > stats.EXPORT_MAX_DAYS:
        raise HTTPException(400, f"at most {stats.EXPORT_MAX_DAYS} days per download")
    name = f"fyno_callbacks_{d1}" + ("" if d1 == d2 else f"_to_{d2}") + ".csv"
    return StreamingResponse(
        stats.export_callbacks(_pool(), d1, d2, status or None, channel or None),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@app.get("/api/stats/day", dependencies=_viewer)
async def stats_day(date: str | None = None) -> Response:
    try:
        day = stats.parse_day(date)
    except ValueError:
        raise HTTPException(400, "date must be YYYY-MM-DD")
    return _reply(200, orjson.dumps(await stats.day_detail(_pool(), day)))
