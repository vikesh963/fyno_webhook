"""Manage dashboard users and OAuth clients.

  python -m app.manage create-user <username> [--role admin|viewer]   (asks for the password)
  python -m app.manage set-password <username>                       (also signs out everywhere)
  python -m app.manage disable-user <username> | enable-user <username> | unlock <username>
  python -m app.manage list-users
  python -m app.manage create-client <client_id> [--name Fyno]       (prints the secret ONCE)
  python -m app.manage rotate-secret <client_id>                     (prints the new secret ONCE)
  python -m app.manage disable-client <client_id> | enable-client <client_id>
  python -m app.manage list-clients
  python -m app.manage events [--limit 50]                           (login / token audit trail)
  python -m app.manage backfill        (fill empty columns of stored callbacks from their payload)

Uses DATABASE_URL from .env / the environment. In Docker:
  docker compose exec api python -m app.manage create-user alice
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import secrets
import sys
from pathlib import Path

import asyncpg

from .config import settings
from .security import create_client, create_user, hash_secret
from .writer import KEYS, NUMERIC


_STDIN = False


def _password(confirm: bool = True) -> str:
    if _STDIN:  # for scripts: echo "$PW" | python -m app.manage create-user x --password-stdin
        p = sys.stdin.readline().rstrip("\n")
        if len(p) < 12:
            raise SystemExit("Password must be at least 12 characters.")
        return p
    while True:
        p = getpass.getpass("Password (min 12 characters): ")
        if len(p) < 12:
            print("Too short.")
            continue
        if confirm and getpass.getpass("Repeat password: ") != p:
            print("Passwords do not match.")
            continue
        return p


def _backfill_sql() -> str:
    """Fill empty text columns from the stored payload (any of the column's keys), only for
    rows received more than 2 minutes ago, so the live writer's current minutes are left alone.
    The per-minute rollup is then rebuilt for exactly the minutes that changed."""
    sets, conds = [], []
    for c, keys in KEYS:
        if c in NUMERIC:
            continue
        src = "coalesce(" + ", ".join(f"nullif(btrim(payload->>'{k}'), '')" for k in keys) + ")"
        sets.append(f"{c} = coalesce({c}, {src})")
        conds.append(f"({c} IS NULL AND {src} IS NOT NULL)")
    return f"""
WITH upd AS (
    UPDATE fyno_delivery_report SET {', '.join(sets)}
    WHERE id > $1 AND id <= $2 AND received_at < now() - interval '2 minutes'
      AND jsonb_typeof(payload) = 'object' AND ({' OR '.join(conds)})
    RETURNING date_trunc('minute', received_at) AS minute
)
SELECT minute, count(*) AS n FROM upd GROUP BY minute"""


_REBUILD_SQL = """
INSERT INTO fyno_minute_stats (minute, status, channel, provider_name, cnt, lag_ms_sum, lag_ms_max)
SELECT date_trunc('minute', received_at), coalesce(status, ''), coalesce(channel, ''),
       coalesce(provider_name, ''), count(*),
       sum(extract(epoch FROM inserted_at - received_at) * 1000),
       max(extract(epoch FROM inserted_at - received_at) * 1000)
FROM fyno_delivery_report
WHERE received_at >= $2::timestamptz AND received_at < $3::timestamptz + interval '1 minute'
  AND date_trunc('minute', received_at) = ANY($1::timestamptz[])
GROUP BY 1, 2, 3, 4"""


async def backfill(conn, chunk: int = 50_000) -> int:
    """Returns the number of callbacks updated. Safe to run again: it only fills empty columns."""
    sql = _backfill_sql()
    top = await conn.fetchval("SELECT coalesce(max(id), 0) FROM fyno_delivery_report")
    total, lo = 0, 0
    while lo < top:
        async with conn.transaction():
            rows = await conn.fetch(sql, lo, lo + chunk)
            if rows:
                minutes = [r["minute"] for r in rows]
                await conn.execute("DELETE FROM fyno_minute_stats WHERE minute = ANY($1::timestamptz[])", minutes)
                await conn.execute(_REBUILD_SQL, minutes, min(minutes), max(minutes))
                total += sum(r["n"] for r in rows)
        lo += chunk
    return total


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.manage")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("create-user"); s.add_argument("username"); s.add_argument("--role", default="viewer", choices=["admin", "viewer"])
    for name in ("set-password", "disable-user", "enable-user", "unlock"):
        sub.add_parser(name).add_argument("username")
    sub.add_parser("list-users")
    s = sub.add_parser("create-client"); s.add_argument("client_id"); s.add_argument("--name", default="Fyno")
    for name in ("rotate-secret", "disable-client", "enable-client"):
        sub.add_parser(name).add_argument("client_id")
    sub.add_parser("list-clients")
    s = sub.add_parser("events"); s.add_argument("--limit", type=int, default=50)
    sub.add_parser("backfill")
    ap.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    a = ap.parse_args(argv)
    global _STDIN
    _STDIN = a.password_stdin

    conn = await asyncpg.connect(settings.database_url)
    try:
        await conn.execute((Path(__file__).resolve().parent.parent / "sql" / "schema.sql").read_text())
        if a.cmd == "create-user":
            await create_user(conn, a.username, _password(), a.role)
            print(f"Created {a.role} '{a.username.lower()}'.")
        elif a.cmd == "set-password":
            n = await conn.execute(
                "UPDATE app_user SET password_hash = $2, session_version = session_version + 1, "
                "failed_attempts = 0, locked_until = NULL WHERE username = $1",
                a.username.lower(), hash_secret(_password()))
            print("Password changed; existing sessions are signed out." if n.endswith("1") else "No such user.")
        elif a.cmd in ("disable-user", "enable-user"):
            n = await conn.execute(
                "UPDATE app_user SET active = $2, session_version = session_version + 1 WHERE username = $1",
                a.username.lower(), a.cmd == "enable-user")
            print("Done." if n.endswith("1") else "No such user.")
        elif a.cmd == "unlock":
            await conn.execute("UPDATE app_user SET failed_attempts = 0, locked_until = NULL WHERE username = $1",
                               a.username.lower())
            print("Unlocked.")
        elif a.cmd == "list-users":
            for r in await conn.fetch("SELECT username, role, active, locked_until, last_login_at FROM app_user ORDER BY username"):
                print(f"{r['username']:<20} {r['role']:<7} {'active' if r['active'] else 'DISABLED':<9} "
                      f"locked until: {r['locked_until'] or '-'}  last login: {r['last_login_at'] or '-'}")
        elif a.cmd == "create-client":
            secret = secrets.token_urlsafe(32)
            await create_client(conn, a.client_id, secret, a.name)
            print(f"client_id:     {a.client_id}\nclient_secret: {secret}\n"
                  "Store the secret now (e.g. in Fyno's OAUTH tab); it cannot be shown again.")
        elif a.cmd == "rotate-secret":
            secret = secrets.token_urlsafe(32)
            n = await conn.execute("UPDATE api_client SET secret_hash = $2 WHERE client_id = $1",
                                   a.client_id, hash_secret(secret))
            print(f"client_secret: {secret}\nTokens already issued stay valid until they expire "
                  f"({settings.access_token_minutes} min)." if n.endswith("1") else "No such client.")
        elif a.cmd in ("disable-client", "enable-client"):
            n = await conn.execute("UPDATE api_client SET active = $2 WHERE client_id = $1",
                                   a.client_id, a.cmd == "enable-client")
            print("Done (takes effect within 1 minute)." if n.endswith("1") else "No such client.")
        elif a.cmd == "list-clients":
            for r in await conn.fetch("SELECT client_id, name, active, last_token_at FROM api_client ORDER BY client_id"):
                print(f"{r['client_id']:<20} {r['name']:<12} {'active' if r['active'] else 'DISABLED':<9} "
                      f"last token: {r['last_token_at'] or '-'}")
        elif a.cmd == "events":
            for r in reversed(await conn.fetch("SELECT * FROM auth_event ORDER BY id DESC LIMIT $1", a.limit)):
                print(f"{r['at']:%Y-%m-%d %H:%M:%S}  {r['event']:<13} {r['principal'] or '-':<20} {r['ip'] or '-':<16} {r['detail'] or ''}")
        elif a.cmd == "backfill":
            print(f"Filled {await backfill(conn)} stored callbacks from their payload.")
    except asyncpg.UniqueViolationError:
        print("That name already exists.", file=sys.stderr)
        return 1
    finally:
        await conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
