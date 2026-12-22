"""Authentication, modelled on ASP.NET OWIN security middleware.

OWIN                                         here
-------------------------------------------  ---------------------------------------------
OAuthAuthorizationServer  POST /token         POST /token  (client_credentials, password)
OAuthBearerAuthentication                     Authorization: Bearer <token> on the webhook/API
CookieAuthentication + LoginPath              session cookie, /login page, role checks

Tokens and session cookies are HS256 JWTs signed with SECRET_KEY, so every worker and
server can check them without a shared session store.

Webhook hot path (1 lakh/s): a bearer token is checked with HMAC only, and each verified
token is cached per worker, so there is no DB call per callback. Whether the client is still
active is looked up at most once a minute per client; if the DB is down the signature alone
is trusted so callbacks keep flowing to the spool.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote

import jwt
import orjson
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

from .config import settings

log = logging.getLogger("fyno.security")

COOKIE = "fyno_session"
ALG = "HS256"
ROLES = ("viewer", "admin")  # increasing rights
_get_pool = None  # set by init()


def _db():
    pool = _get_pool()
    if pool is None:
        raise HTTPException(503, "database not reachable")
    return pool


def init(get_pool) -> None:
    """get_pool() returns the asyncpg pool, or None while the database is unreachable."""
    global _get_pool
    _get_pool = get_pool
    if len(settings.secret_key) < 32:
        raise RuntimeError(
            "SECRET_KEY is missing or shorter than 32 characters. Generate one with:\n"
            '  python -c "import secrets; print(secrets.token_urlsafe(48))"')
    if settings.webhook_auth not in ("oauth", "token", "either", "optional", "off"):
        raise RuntimeError("WEBHOOK_AUTH must be oauth, token, either, optional or off")
    if settings.webhook_auth in ("optional", "off"):
        logging.getLogger("fyno").warning(
            "WEBHOOK_AUTH=%s: the webhook accepts callbacks without a token", settings.webhook_auth)
    if settings.webhook_auth in ("token", "either") and len(settings.webhook_token) < 16:
        raise RuntimeError("WEBHOOK_TOKEN must be at least 16 characters when WEBHOOK_AUTH uses it")


# ---------------------------------------------------------------------------
# Password / secret hashing (scrypt, stdlib)
# ---------------------------------------------------------------------------
_N, _R, _P = 2**14, 8, 1


def hash_secret(plain: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(plain.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_secret(plain: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt(plain.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r),
                             p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


_DUMMY_HASH = hash_secret(secrets.token_urlsafe(16))  # equal timing for unknown users


async def _verify(plain: str, stored: str | None) -> bool:
    # scrypt takes ~50 ms: keep it off the event loop
    return await asyncio.to_thread(verify_secret, plain, stored or _DUMMY_HASH) and stored is not None


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------
def issue(sub: str, typ: str, ttl: timedelta, **extra) -> tuple[str, int]:
    now = datetime.now(timezone.utc)
    claims = {"sub": sub, "typ": typ, "iat": now, "exp": now + ttl, "jti": secrets.token_hex(8), **extra}
    return jwt.encode(claims, settings.secret_key, algorithm=ALG), int(ttl.total_seconds())


def decode(token: str, typ: str) -> dict | None:
    try:
        claims = jwt.decode(token, settings.secret_key, algorithms=[ALG],
                            options={"require": ["exp", "sub", "typ"]})
    except jwt.PyJWTError:
        return None
    return claims if claims.get("typ") == typ else None


def _bearer(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h[:7].lower() == "bearer " else None


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


async def audit(event: str, principal: str | None, request: Request | None, detail: str = "") -> None:
    try:
        await _db().execute(
            "INSERT INTO auth_event (event, principal, ip, detail) VALUES ($1, $2, $3, $4)",
            event, principal, _ip(request) if request else None, detail[:200])
    except Exception:
        pass  # auditing must never break login or the webhook


# ---------------------------------------------------------------------------
# API tokens (created on the API tokens page)
# ---------------------------------------------------------------------------
SCOPES = ("webhook", "read")
_apikey_cache: dict[int, tuple[float, bool]] = {}    # token id -> (checked_at, usable)
_apikey_used: set[int] = set()                       # ids used since the last flush
APIKEY_RECHECK_SECONDS = 30                          # a revoke reaches every worker within this


def _apikey_claims(token: str) -> dict | None:
    claims = decode(token, "apikey")
    if not claims or not isinstance(claims.get("tid"), int) or not isinstance(claims.get("scp"), list):
        return None
    return claims


async def _apikey_usable(tid: int) -> bool:
    """Not revoked. Looked up at most every 30 s per worker; if the DB is down the
    signature alone is trusted (webhook keeps working), like OAuth clients."""
    now = time.monotonic()
    hit = _apikey_cache.get(tid)
    if hit and now - hit[0] < APIKEY_RECHECK_SECONDS:
        ok = hit[1]
    else:
        try:
            ok = bool(await _db().fetchval(
                "SELECT revoked_at IS NULL AND expires_at > now() FROM api_token WHERE id = $1", tid))
        except Exception:
            return True if hit is None else hit[1]
        _apikey_cache[tid] = (now, ok)
    if ok:
        _apikey_used.add(tid)
    return ok


async def flush_token_usage() -> None:
    """Record last_used_at in one statement (called every few seconds, not per request)."""
    if not _apikey_used or _get_pool() is None:
        return
    ids = list(_apikey_used)
    _apikey_used.clear()
    try:
        await _db().execute("UPDATE api_token SET last_used_at = now() WHERE id = ANY($1::bigint[])", ids)
    except Exception:
        _apikey_used.update(ids)


# ---------------------------------------------------------------------------
# Webhook check (hot path)
# ---------------------------------------------------------------------------
# token -> (exp, kind, key): kind "client" (OAuth, key=client_id) or "apikey" (key=token id)
_token_cache: dict[str, tuple[float, str, object]] = {}
_client_cache: dict[str, tuple[float, bool]] = {}    # client_id -> (checked_at, active)


async def _client_active(client_id: str) -> bool:
    now = time.monotonic()
    hit = _client_cache.get(client_id)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        active = bool(await _db().fetchval(
            "SELECT active FROM api_client WHERE client_id = $1", client_id))
    except Exception:
        return True if hit is None else hit[1]  # DB down: trust the signature
    _client_cache[client_id] = (now, active)
    return active


async def webhook_allowed(request: Request) -> bool:
    mode = settings.webhook_auth
    if mode == "off":
        return True
    if mode == "optional":
        # no credentials -> accepted; credentials sent -> they must be valid (oauth/API token
        # or the shared header), so a wrong or expired token is still reported as 401
        sent = request.headers.get("x-webhook-token")
        if sent is not None:
            return bool(settings.webhook_token) and hmac.compare_digest(
                sent.encode(), settings.webhook_token.encode())
        if request.headers.get("authorization") is None:
            return True
    elif mode in ("token", "either"):
        sent = request.headers.get("x-webhook-token")
        if sent and hmac.compare_digest(sent.encode(), settings.webhook_token.encode()):
            return True
        if mode == "token":
            return False
    token = _bearer(request)
    if not token:
        return False
    now = time.time()
    hit = _token_cache.get(token)
    if hit is None:
        claims = decode(token, "client")
        if claims:
            hit = (claims["exp"], "client", claims["sub"])
        else:
            claims = _apikey_claims(token)
            if not claims or "webhook" not in claims["scp"]:
                return False
            hit = (claims["exp"], "apikey", claims["tid"])
        if len(_token_cache) > 50_000:
            _token_cache.clear()
        _token_cache[token] = hit
    if hit[0] < now:
        _token_cache.pop(token, None)
        return False
    if hit[1] == "apikey":
        return await _apikey_usable(hit[2])
    return await _client_active(hit[2])


# ---------------------------------------------------------------------------
# Users (dashboard)
# ---------------------------------------------------------------------------
@dataclass
class User:
    username: str
    role: str


class LoginRequired(Exception):
    """Raised by page dependencies; turned into a redirect to /login."""


async def _session_user(request: Request) -> User | None:
    # Cookie session (browser), bearer user token (password grant), or an API token with the
    # "read" scope (acts as a viewer: dashboard data only, never admin pages)
    token, typ = request.cookies.get(COOKIE), "session"
    if not token:
        token, typ = _bearer(request), "user"
    if not token:
        return None
    claims = decode(token, typ)
    if not claims and typ == "user":
        api = _apikey_claims(token)
        if api and "read" in api["scp"] and await _apikey_usable(api["tid"]):
            request.state.via_cookie = False
            return User(f"token:{api['sub']}", "viewer")
        return None
    if not claims:
        return None
    row = await _db().fetchrow(
        "SELECT role, active, session_version FROM app_user WHERE username = $1", claims["sub"])
    if not row or not row["active"] or row["session_version"] != claims.get("sv"):
        return None
    request.state.via_cookie = typ == "session"
    return User(claims["sub"], row["role"])


def require(role: str = "viewer", page: bool = False):
    """Dependency: signed-in user with at least `role`.
    page=True redirects to /login instead of answering 401."""
    async def dep(request: Request) -> User:
        user = await _session_user(request)
        if user is None:
            if page:
                raise LoginRequired()
            raise HTTPException(401, "login required", headers={"WWW-Authenticate": "Bearer"})
        if ROLES.index(user.role) < ROLES.index(role):
            raise HTTPException(403, "your account cannot open this page")
        # CSRF: a cookie-authenticated change must come from our own pages (custom header
        # cannot be set by a cross-site form)
        if request.method not in ("GET", "HEAD") and getattr(request.state, "via_cookie", False) \
                and request.headers.get("x-requested-with") != "fetch":
            raise HTTPException(403, "missing X-Requested-With header")
        return user
    return dep


async def login_required_handler(request: Request, _exc: LoginRequired) -> Response:
    return RedirectResponse("/login?next=" + quote(request.url.path), status_code=303)


# ---------------------------------------------------------------------------
# Account management (used by the CLI and the bootstrap)
# ---------------------------------------------------------------------------
async def create_user(conn, username: str, password: str, role: str) -> None:
    if role not in ROLES:
        raise ValueError("role must be admin or viewer")
    await conn.execute(
        "INSERT INTO app_user (username, password_hash, role) VALUES ($1, $2, $3)",
        username.lower(), await asyncio.to_thread(hash_secret, password), role)


async def create_client(conn, client_id: str, secret: str, name: str) -> None:
    await conn.execute(
        "INSERT INTO api_client (client_id, secret_hash, name) VALUES ($1, $2, $3)",
        client_id, await asyncio.to_thread(hash_secret, secret), name)


async def bootstrap() -> None:
    """Create the admin user / Fyno client from settings if they do not exist (dev & test)."""
    pool = _get_pool()
    if pool is None:
        return
    async with pool.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(814220002)")
        if settings.admin_username and settings.admin_password and not await c.fetchval(
                "SELECT 1 FROM app_user WHERE username = $1", settings.admin_username.lower()):
            await create_user(c, settings.admin_username, settings.admin_password, "admin")
            log.info("created admin user %s", settings.admin_username)
        if settings.fyno_client_id and settings.fyno_client_secret and not await c.fetchval(
                "SELECT 1 FROM api_client WHERE client_id = $1", settings.fyno_client_id):
            await create_client(c, settings.fyno_client_id, settings.fyno_client_secret, "Fyno")
            log.info("created OAuth client %s", settings.fyno_client_id)


# ---------------------------------------------------------------------------
# Routes: /token (OWIN OAuth server), /auth/login, /auth/logout, /auth/me
# ---------------------------------------------------------------------------
def _oauth_error(code: int, error: str, desc: str) -> Response:
    headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if code == 401:
        headers["WWW-Authenticate"] = 'Basic realm="token"'
    return Response(orjson.dumps({"error": error, "error_description": desc}), status_code=code,
                    media_type="application/json", headers=headers)


async def _form(request: Request) -> dict[str, str]:
    raw = await request.body()
    if len(raw) > 4096:
        return {}
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            data = orjson.loads(raw)
            return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except orjson.JSONDecodeError:
            return {}
    return {k: v[0] for k, v in parse_qs(raw.decode(errors="replace")).items()}


async def _check_login(request: Request, username: str, password: str) -> tuple[str | None, str]:
    """Returns (role, session_version) on success or (None, reason)."""
    username = username.strip().lower()
    pool = _db()
    row = await pool.fetchrow(
        "SELECT password_hash, role, active, session_version, failed_attempts, locked_until "
        "FROM app_user WHERE username = $1", username)
    now = datetime.now(timezone.utc)
    if row and row["locked_until"] and row["locked_until"] > now:
        await _verify(password, None)
        await audit("login_failed", username, request, "locked")
        return None, "locked"
    ok = await _verify(password, row["password_hash"] if row else None)
    if not ok or not row["active"]:
        if row:
            fails = row["failed_attempts"] + 1
            lock = now + timedelta(minutes=settings.login_lock_minutes) \
                if fails >= settings.login_max_failures else None
            await pool.execute(
                "UPDATE app_user SET failed_attempts = $2, locked_until = $3 WHERE username = $1",
                username, 0 if lock else fails, lock)
            await audit("locked" if lock else "login_failed", username, request)
        else:
            await audit("login_failed", username, request, "unknown user")
        return None, "invalid"
    await pool.execute(
        "UPDATE app_user SET failed_attempts = 0, locked_until = NULL, last_login_at = now() "
        "WHERE username = $1", username)
    return row["role"], row["session_version"]


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9 _.\-]+$")
    scopes: list[str] = Field(min_length=1)
    expires_days: int = Field(365, ge=0, le=3650)   # 0 = no expiry (stored as 10 years)


def _token_row(r) -> dict:
    now = datetime.now(timezone.utc)
    status = "revoked" if r["revoked_at"] else "expired" if r["expires_at"] <= now else "active"
    return {"id": r["id"], "name": r["name"], "scopes": list(r["scopes"]), "hint": r["hint"],
            "created_by": r["created_by"], "created_at": r["created_at"].isoformat(),
            "expires_at": r["expires_at"].isoformat(), "never_expires": r["expires_at"] > now + timedelta(days=3000),
            "last_used_at": r["last_used_at"].isoformat() if r["last_used_at"] else None,
            "revoked_at": r["revoked_at"].isoformat() if r["revoked_at"] else None,
            "revoked_by": r["revoked_by"], "status": status}


def build_router() -> APIRouter:
    r = APIRouter()

    # ---- API tokens (admin) ------------------------------------------------
    @r.get("/api/tokens")
    async def list_tokens(user: User = Depends(require("admin"))):
        rows = await _db().fetch("SELECT * FROM api_token ORDER BY revoked_at IS NOT NULL, id DESC")
        return [_token_row(x) for x in rows]

    @r.post("/api/tokens")
    async def create_token(body: TokenIn, request: Request, user: User = Depends(require("admin"))):
        scopes = sorted(set(body.scopes))
        if not set(scopes) <= set(SCOPES):
            raise HTTPException(400, f"scopes must be from {list(SCOPES)}")
        ttl = timedelta(days=body.expires_days or 3650)
        async with _db().acquire() as c, c.transaction():
            row = await c.fetchrow(
                "INSERT INTO api_token (name, scopes, hint, created_by, expires_at) "
                "VALUES ($1, $2, '', $3, now() + $4::interval) RETURNING id, expires_at",
                body.name.strip(), scopes, user.username, ttl)
            # exp matches the row exactly (both from the database clock)
            claims = {"sub": body.name.strip(), "typ": "apikey", "tid": row["id"], "scp": scopes,
                      "iat": datetime.now(timezone.utc), "exp": row["expires_at"],
                      "jti": secrets.token_hex(8)}
            tok = jwt.encode(claims, settings.secret_key, algorithm=ALG)
            await c.execute("UPDATE api_token SET hint = $2 WHERE id = $1", row["id"], "…" + tok[-6:])
            full = await c.fetchrow("SELECT * FROM api_token WHERE id = $1", row["id"])
        await audit("apikey_created", user.username, request, f"id={row['id']} scopes={','.join(scopes)}")
        return Response(orjson.dumps({"token": tok, **_token_row(full)}), media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    @r.post("/api/tokens/{token_id}/revoke")
    async def revoke_token(token_id: int, request: Request, user: User = Depends(require("admin"))):
        n = await _db().execute(
            "UPDATE api_token SET revoked_at = now(), revoked_by = $2 WHERE id = $1 AND revoked_at IS NULL",
            token_id, user.username)
        if not n.endswith("1"):
            raise HTTPException(404, "no active token with that id")
        _apikey_cache.pop(token_id, None)  # this worker at once; the others within 30 s
        await audit("apikey_revoked", user.username, request, f"id={token_id}")
        return {"status": "revoked", "id": token_id}

    @r.post("/token")
    async def token(request: Request):
        form = await _form(request)
        grant = form.get("grant_type", "")
        if grant == "client_credentials":
            cid, secret = form.get("client_id", ""), form.get("client_secret", "")
            auth = request.headers.get("authorization", "")
            if auth[:6].lower() == "basic ":  # client credentials in the Basic header (RFC 6749)
                try:
                    cid, _, secret = base64.b64decode(auth[6:]).decode().partition(":")
                except Exception:
                    pass
            row = await _db().fetchrow(
                "SELECT secret_hash, active FROM api_client WHERE client_id = $1", cid)
            if not await _verify(secret, row["secret_hash"] if row else None) or not row["active"]:
                await audit("token_denied", cid or None, request, "client_credentials")
                return _oauth_error(401, "invalid_client", "The client_id or client_secret is incorrect.")
            await _db().execute("UPDATE api_client SET last_token_at = now() WHERE client_id = $1", cid)
            tok, ttl = issue(cid, "client", timedelta(minutes=settings.access_token_minutes))
            await audit("token_issued", cid, request, "client_credentials")
        elif grant == "password":
            username = form.get("username", "")
            role, sv = await _check_login(request, username, form.get("password", ""))
            if role is None:
                desc = "The account is locked. Try again later." if sv == "locked" \
                    else "The user name or password is incorrect."
                return _oauth_error(400, "invalid_grant", desc)
            tok, ttl = issue(username.strip().lower(), "user",
                             timedelta(minutes=settings.access_token_minutes), sv=sv, role=role)
            await audit("token_issued", username, request, "password")
        else:
            return _oauth_error(400, "unsupported_grant_type", "Use client_credentials or password.")
        return Response(
            orjson.dumps({"access_token": tok, "token_type": "bearer", "expires_in": ttl}),
            media_type="application/json", headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @r.post("/auth/login")
    async def login(request: Request):
        if request.headers.get("x-requested-with") != "fetch":
            raise HTTPException(403, "missing X-Requested-With header")
        form = await _form(request)
        username = form.get("username", "")
        role, sv = await _check_login(request, username, form.get("password", ""))
        if role is None:
            msg = (f"Too many failed attempts. Try again in {settings.login_lock_minutes} minutes."
                   if sv == "locked" else "User name or password is incorrect.")
            return Response(orjson.dumps({"error": msg}), status_code=401, media_type="application/json")
        ttl = timedelta(hours=settings.session_hours)
        tok, _ = issue(username.strip().lower(), "session", ttl, sv=sv)
        await audit("login_ok", username.strip().lower(), request)
        resp = Response(orjson.dumps({"username": username.strip().lower(), "role": role}),
                        media_type="application/json")
        resp.set_cookie(COOKIE, tok, max_age=int(ttl.total_seconds()), httponly=True,
                        secure=settings.cookie_secure, samesite="strict", path="/")
        return resp

    @r.post("/auth/logout")
    async def logout(request: Request, everywhere: bool = False):
        user = await _session_user(request)
        if user and everywhere:
            await _db().execute(
                "UPDATE app_user SET session_version = session_version + 1 WHERE username = $1",
                user.username)
        if user:
            await audit("logout", user.username, request, "everywhere" if everywhere else "")
        resp = Response(b'{"status":"signed out"}', media_type="application/json")
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @r.get("/auth/me")
    async def me(user: User = Depends(require())):
        return {"username": user.username, "role": user.role, "test_mode": settings.test_mode}

    return r
