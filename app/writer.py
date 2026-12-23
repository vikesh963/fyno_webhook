"""Buffers delivery reports in memory and writes them to PostgreSQL in batches.

Request path:  parse JSON -> BatchWriter.add() -> return 200   (no DB call)
Background:    every flush_interval_ms or batch_size rows -> COPY into a temp table
               -> INSERT ... ON CONFLICT (dedup_key) DO NOTHING
DB down:       the batch is written to a spool file and replayed when the DB is back.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import socket
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import asyncpg
import orjson

from .config import settings

log = logging.getLogger("fyno.writer")

TABLE = "fyno_delivery_report"
# Fyno payload key -> column. Same name except to/provider/final_status (see sql/schema.sql).
FIELD_MAP = (
    ("msg_id", "msg_id"), ("custom_id", "custom_id"), ("request_ts", "request_ts"),
    ("distinct_id", "distinct_id"), ("to", "recipient"), ("channel", "channel"),
    ("notification_event", "notification_event"), ("template", "template"),
    ("provider", "provider_name"), ("provider_template_id", "provider_template_id"),
    ("integration", "integration"), ("routing", "routing"), ("campaign_name", "campaign_name"),
    ("credits_used", "credits_used"), ("submission_status", "submission_status"),
    ("response_msg", "response_msg"), ("final_status", "status"),
    ("delivery_statuses", "delivery_statuses"), ("whatsapp_replies", "whatsapp_replies"),
    ("delivered_ts", "delivered_ts"), ("answered_read_open_ts", "answered_read_open_ts"),
    ("clicked_keypress_ts", "clicked_keypress_ts"), ("deleted_ts", "deleted_ts"),
    ("undelivered_ts", "undelivered_ts"), ("noanswer_ts", "noanswer_ts"), ("denied_ts", "denied_ts"),
    # Fyno's per-event DLR format (status / destination / dlrtime ...)
    ("request_id", "request_id"), ("provider_msg_id", "provider_msg_id"), ("dlrtime", "dlrtime"),
    ("msg_content", "msg_content"), ("custom1", "custom1"), ("custom2", "custom2"),
    ("custom3", "custom3"), ("version", "version"),
)
# Fyno sends two payload formats. When the first key of a column is missing or blank, the
# same value is taken from the other format's key: final_status | status, to | destination ...
ALIASES = {
    "status": ("status",), "recipient": ("destination",), "notification_event": ("event_name",),
    "integration": ("integration_name",), "response_msg": ("message",), "request_ts": ("senttime",),
}
NUMERIC = {"credits_used"}
KEYS = tuple((c, (k, *ALIASES.get(c, ()))) for k, c in FIELD_MAP)  # column -> keys, in order
COLUMNS = ("dedup_key", "received_at", *(c for _, c in FIELD_MAP), "payload")

_COLS_SQL = ", ".join(COLUMNS)
_TEMP_DDL = (
    "CREATE TEMP TABLE IF NOT EXISTS _fyno_in (dedup_key uuid, received_at timestamptz, "
    + ", ".join(f"{c} {'numeric' if c in NUMERIC else 'text'}" for _, c in FIELD_MAP)
    + ", payload jsonb) ON COMMIT DELETE ROWS"
)
# Insert new rows, then add only the rows really inserted to the per-minute rollup.
# ORDER BY keeps lock order stable across workers (avoids deadlocks on the rollup rows).
_INSERT_SQL = f"""
WITH ins AS (
    INSERT INTO {TABLE} ({_COLS_SQL})
    SELECT {_COLS_SQL} FROM _fyno_in
    ON CONFLICT (dedup_key) DO NOTHING
    RETURNING received_at, inserted_at, status, channel, provider_name
)
INSERT INTO fyno_minute_stats AS s
    (minute, status, channel, provider_name, cnt, lag_ms_sum, lag_ms_max)
SELECT date_trunc('minute', received_at),
       coalesce(status, ''), coalesce(channel, ''), coalesce(provider_name, ''),
       count(*),
       sum(extract(epoch FROM inserted_at - received_at) * 1000),
       max(extract(epoch FROM inserted_at - received_at) * 1000)
FROM ins
GROUP BY 1, 2, 3, 4
ORDER BY 1, 2, 3, 4
ON CONFLICT (minute, status, channel, provider_name) DO UPDATE
SET cnt        = s.cnt + excluded.cnt,
    lag_ms_sum = s.lag_ms_sum + excluded.lag_ms_sum,
    lag_ms_max = greatest(s.lag_ms_max, excluded.lag_ms_max)
"""

_HEARTBEAT_SQL = """
INSERT INTO fyno_worker_stats AS w
    (host, pid, started_at, updated_at, requests, rejected, bad_payload,
     written, spooled, pending, spool_files)
VALUES ($1, $2, $3, now(), $4, $5, $6, $7, $8, $9, $10)
ON CONFLICT (host, pid) DO UPDATE
SET started_at = excluded.started_at, updated_at = now(), requests = excluded.requests,
    rejected = excluded.rejected, bad_payload = excluded.bad_payload,
    written = excluded.written, spooled = excluded.spooled,
    pending = excluded.pending, spool_files = excluded.spool_files
"""


def _text(v) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str):
        v = str(v)
    v = v.replace("\x00", "").strip()  # PostgreSQL text cannot hold NUL
    return v or None


def _number(v) -> Decimal | None:
    """credits_used: 1, "1", 0.5 -> Decimal; blank or not a number -> NULL (the original
    value stays in payload), so one odd value can never block a batch."""
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and abs(d) < Decimal("1e15") else None


def _first(payload: dict, keys: tuple, conv):
    for k in keys:
        v = conv(payload.get(k))
        if v is not None:
            return v
    return None


def to_record(payload: dict, raw: bytes, received_at: datetime) -> tuple:
    """Build one DB row. Unknown keys are kept in `payload`; missing keys become NULL."""
    key = uuid.UUID(bytes=hashlib.md5(raw).digest())
    fields = tuple(_first(payload, keys, _number if c in NUMERIC else _text) for c, keys in KEYS)
    body = raw.decode("utf-8", "replace")
    if "\\u0000" in body:  # jsonb rejects \u0000
        body = body.replace("\\u0000", "")
    return (key, received_at, *fields, body)


# Errors that mean "the DB is unreachable": keep the batch and retry later.
_CONN_ERRORS = (
    OSError, TimeoutError,
    asyncpg.exceptions.ConnectionDoesNotExistError,
    asyncpg.exceptions.CannotConnectNowError,
    asyncpg.exceptions.InterfaceError,
    asyncpg.exceptions.TooManyConnectionsError,
    asyncpg.exceptions.AdminShutdownError,
)


class BatchWriter:
    def __init__(self) -> None:
        self._buf: list[tuple] = []
        self._wake = asyncio.Event()
        self._pool: asyncpg.Pool | None = None
        self._pool_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self._spool = Path(settings.spool_dir)
        self.started_at = now_utc()
        self.host = socket.gethostname()
        self.requests = 0      # callbacks accepted into the buffer
        self.rejected = 0      # answered 503 (buffer full)
        self.bad_payload = 0   # answered 400 (not JSON)
        self.written = 0       # rows sent to the DB (duplicates included)
        self.spooled = 0       # rows saved to disk because the DB write failed

    # ---- request path -------------------------------------------------------
    def add(self, record: tuple) -> bool:
        if len(self._buf) >= settings.max_buffer:
            self.rejected += 1
            return False
        self._buf.append(record)
        self.requests += 1
        if len(self._buf) >= settings.batch_size:
            self._wake.set()
        return True

    @property
    def pending(self) -> int:
        return len(self._buf)

    @property
    def db_ok(self) -> bool:
        return self._pool is not None

    # ---- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        self._spool.mkdir(parents=True, exist_ok=True)
        try:
            await self._ensure_pool()
        except Exception as e:  # start anyway; reports are spooled until the DB is reachable
            log.error("database not reachable at startup (%s); spooling to disk", type(e).__name__)
        self._tasks = [
            asyncio.create_task(self._flush_loop(), name="flush"),
            asyncio.create_task(self._replay_loop(), name="replay"),
            asyncio.create_task(self._heartbeat_loop(), name="heartbeat"),
        ]

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        for t in self._tasks:
            if t.get_name() != "flush":
                t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._heartbeat()
        if self._buf:  # whatever is left could not be written: keep it on disk
            batch, self._buf = self._buf, []
            await asyncio.to_thread(self._spool_batch, batch)
        if self._pool:
            await self._pool.close()

    # ---- DB -----------------------------------------------------------------
    async def _ensure_pool(self) -> asyncpg.Pool:
        if self._pool:
            return self._pool
        async with self._pool_lock:
            if self._pool:
                return self._pool
            if settings.auto_create_schema:
                await self._create_schema()
            self._pool = await asyncpg.create_pool(
                settings.database_url,
                min_size=settings.db_pool_min,
                max_size=settings.db_pool_max,
                init=lambda c: c.execute(_TEMP_DDL),
                command_timeout=60,
            )
            log.info("database pool ready")
            return self._pool

    async def _create_schema(self) -> None:
        ddl = (Path(__file__).resolve().parent.parent / "sql" / "schema.sql").read_text()
        conn = await asyncpg.connect(settings.database_url, timeout=10)
        try:
            async with conn.transaction():
                # several worker processes start together: let only one run the DDL at a time
                await conn.execute("SELECT pg_advisory_xact_lock(814220001)")
                await conn.execute(ddl)
        finally:
            await conn.close()

    async def _copy(self, batch: list[tuple]) -> None:
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.copy_records_to_table("_fyno_in", records=batch, columns=COLUMNS)
                await conn.execute(_INSERT_SQL)

    async def _write(self, batch: list[tuple]) -> bool:
        """True = stored (or set aside as bad data). False = DB unreachable, retry later."""
        try:
            await self._ensure_pool()
        except Exception as e:  # down, wrong password, missing DB: keep the data, retry later
            log.error("DB not available, batch of %d kept (%s)", len(batch), type(e).__name__)
            return False
        try:
            await self._copy(batch)
            self.written += len(batch)
            return True
        except _CONN_ERRORS as e:
            log.error("DB unreachable, batch of %d kept (%s)", len(batch), type(e).__name__)
            if self._pool:
                pool, self._pool = self._pool, None  # rebuild the pool on the next attempt
                pool.terminate()
            return False
        except asyncpg.exceptions.DeadlockDetectedError:
            return False  # rare; the retry is safe thanks to dedup_key
        except Exception as e:
            # Data problem in some row: find it by splitting, store the rest.
            log.error("batch of %d rejected (%s: %s)", len(batch), type(e).__name__, e)
            if len(batch) == 1:
                await asyncio.to_thread(self._spool_batch, batch, self._spool / "rejected")
                return True
            mid = len(batch) // 2
            return await self._write(batch[:mid]) and await self._write(batch[mid:])

    # ---- background loops ---------------------------------------------------
    async def _flush_loop(self) -> None:
        interval = settings.flush_interval_ms / 1000
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=interval)
            except TimeoutError:
                pass
            self._wake.clear()
            while self._buf:
                batch = self._buf[: settings.batch_size]
                del self._buf[: settings.batch_size]
                if not await self._write(batch):
                    await asyncio.to_thread(self._spool_batch, batch)
                    self.spooled += len(batch)
            if self._stopping:
                return

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(settings.heartbeat_seconds)
            await self.reconnect()
            await self._heartbeat()

    async def reconnect(self) -> bool:
        """Open the pool if it is not open yet (DB was down at startup or dropped). Without this,
        login and /token would stay unavailable until the next batch write."""
        if self._pool:
            return True
        try:
            await self._ensure_pool()
            return True
        except Exception as e:
            log.warning("database still not reachable (%s)", type(e).__name__)
            return False

    async def _heartbeat(self) -> None:
        if not self._pool:
            return
        try:
            spool_files = sum(1 for _ in self._spool.glob("*.jsonl"))
            await self._pool.execute(
                _HEARTBEAT_SQL, self.host, os.getpid(), self.started_at, self.requests,
                self.rejected, self.bad_payload, self.written, self.spooled,
                len(self._buf), spool_files,
            )
        except Exception as e:
            log.warning("heartbeat failed (%s)", type(e).__name__)

    @property
    def pool(self) -> asyncpg.Pool | None:
        return self._pool

    async def _replay_loop(self) -> None:
        while True:
            await asyncio.sleep(settings.spool_replay_seconds)
            try:
                await self._replay_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("spool replay failed")

    async def _replay_once(self) -> None:
        files = sorted(self._spool.glob("*.jsonl"))
        if not files:
            return
        try:
            await self._ensure_pool()
        except Exception:
            return  # DB still down
        for f in files:
            claimed = f.with_suffix(f".{os.getpid()}.replaying")
            try:
                f.rename(claimed)  # atomic: only one worker process gets the file
            except OSError:
                continue
            records = await asyncio.to_thread(self._read_spool, claimed)
            ok = True
            for i in range(0, len(records), settings.batch_size):
                if not await self._write(records[i : i + settings.batch_size]):
                    ok = False
                    break
            if ok:
                claimed.unlink(missing_ok=True)
                log.info("replayed %d records from %s", len(records), f.name)
            else:
                claimed.rename(f)  # put it back; duplicates are skipped by dedup_key
                return

    # ---- spool files (run in a thread: blocking IO) -------------------------
    def _spool_batch(self, batch: list[tuple], folder: Path | None = None) -> None:
        folder = folder or self._spool
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{os.getpid()}-{time.time_ns()}.jsonl"
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as fh:
            for rec in batch:
                fh.write(orjson.dumps({"t": rec[1].isoformat(), "p": rec[-1]}))
                fh.write(b"\n")
        tmp.replace(path)
        log.warning("spooled %d records to %s", len(batch), path)

    @staticmethod
    def _read_spool(path: Path) -> list[tuple]:
        out = []
        with open(path, "rb") as fh:
            for line in fh:
                if not line.strip():
                    continue
                item = orjson.loads(line)
                raw = item["p"].encode()
                out.append(to_record(orjson.loads(raw), raw, datetime.fromisoformat(item["t"])))
        return out


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
