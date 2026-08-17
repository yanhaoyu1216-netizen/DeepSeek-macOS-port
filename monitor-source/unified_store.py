#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""鲸鱼娘统一监管 - 阶段 A1 SQLite 存储引擎。

独立、零第三方依赖的 UnifiedStore：
  * 标准库 sqlite3，WAL / foreign_keys / busy_timeout；
  * 表：sources / accounts / tasks / requests / balance_snapshots /
    cost_results / schema_migrations（另有 ingested_events 幂等表）；
  * 版本化事件（tasks/start、tasks/end、requests/start、requests/end、
    sources/heartbeat），重复 event_id 幂等成功；
  * 旧 state.json 只读导入：不改名、不删除、不写回原文件，迁移标记防重；
  * 白名单清洗：只保存允许字段，绝不保存 prompt/response/key；
  * 90 天与 300 MB 双阈值清理，运行中任务绝不清理；
  * 清理后 checkpoint，VACUUM 仅在无任务运行时执行。

自检：python3 monitor-source/unified_store.py --self-check
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple

__all__ = ["UnifiedStore"]


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_DATA_DIR = os.path.join(
    os.path.expanduser("~"),
    "Library",
    "Application Support",
    "DeepSeekWorkerMonitor",
)
DEFAULT_DB_PATH = os.path.join(DEFAULT_DATA_DIR, "monitor.sqlite3")
DEFAULT_BUSY_TIMEOUT_MS = 30000
DEFAULT_RETENTION_DAYS = 90
DEFAULT_SIZE_LIMIT_BYTES = 300 * 1024 * 1024
CLEANUP_BATCH_SIZE = 200
ORPHAN_TASK_GRACE_SECONDS = 30 * 60
MAX_EVENT_BYTES = 256 * 1024
MAX_IMPORT_BYTES = 64 * 1024 * 1024
SCHEMA_VERSION_INITIAL = 1
SCHEMA_VERSION_LEGACY_IMPORT = 2
SCHEMA_VERSION_BALANCE_POOL = 3
RECENT_SNAPSHOT_DAYS = 30
HISTORY_DAY_MAX_TZ_OFFSET_MINUTES = 14 * 60
_DATE_KEY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_FORBIDDEN_FIELD_RE = re.compile(
    r"(?:^|[_\W])"
    r"(?:prompt|response|responses|api[_-]?key|authorization|auth[_-]?token|"
    r"secret|password|credential|access[_-]?token)"
    r"(?:$|[_\W])",
    re.IGNORECASE,
)

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

REQUIRED_TABLES = (
    "sources",
    "accounts",
    "tasks",
    "requests",
    "balance_snapshots",
    "cost_results",
    "schema_migrations",
)

REQUIRED_COLUMNS = {
    "sources": (
        "source_id",
        "kind",
        "display_name",
        "enabled",
        "last_seen_at",
        "health",
    ),
    "accounts": (
        "account_id",
        "balance_pool_id",
        "provider",
        "display_name",
        "keychain_service",
        "keychain_account",
        "currency",
        "low_balance_threshold",
        "enabled",
    ),
    "tasks": (
        "task_id",
        "source_id",
        "account_id",
        "external_task_id",
        "session_id",
        "display_task",
        "model",
        "reasoning",
        "status",
        "started_at",
        "ended_at",
        "result",
        "attribution_quality",
    ),
    "requests": (
        "request_id",
        "task_id",
        "external_request_id",
        "model",
        "started_at",
        "ended_at",
        "status",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "upstream_cost",
        "currency",
    ),
    "balance_snapshots": (
        "snapshot_id",
        "account_id",
        "balance_pool_id",
        "task_group_id",
        "reason",
        "fetched_at",
        "total_balance",
        "currency",
        "ok",
        "failure_reason",
    ),
    "cost_results": (
        "task_id",
        "method",
        "amount",
        "currency",
        "confidence",
        "account_delta",
        "calculated_at",
        "reason",
        "uncertain",
    ),
    "schema_migrations": ("version", "applied_at"),
}

_COST_METHODS = (
    "upstream_exact",
    "balance_delta_estimate",
    "token_local_estimate",
    "unavailable",
)


# ---------------------------------------------------------------------------
# 通用清洗/解析工具（纯函数）
# ---------------------------------------------------------------------------


def _now_utc() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _parse_datetime(value: Any) -> Optional[_dt.datetime]:
    """宽松解析 ISO-8601 / 时间戳；失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return _dt.datetime.fromtimestamp(float(value), _dt.timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        text = text.replace("Z", "+00:00")
        if " " in text and "T" not in text:
            text = text.replace(" ", "T", 1)
        try:
            return _dt.datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


def _format_dt(value: Optional[_dt.datetime]) -> Optional[str]:
    """归一化为 UTC `YYYY-MM-DDTHH:MM:SS+00:00`，保证字典序可比。"""
    if value is None:
        return None
    if isinstance(value, _dt.datetime) is False:
        return None
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def local_day_bounds(
    date_key: str, tz_offset_minutes: int = 0
) -> Tuple[_dt.datetime, _dt.datetime]:
    """把浏览器本地日换算成 UTC 半开区间 [本地 00:00, 次日 00:00)。

    ``date_key`` 必须是 ``YYYY-MM-DD`` 的真实日历日；``tz_offset_minutes``
    与浏览器 ``Date.getTimezoneOffset()`` 一致：UTC - 本地（北京为 -480，
    即 UTC+8）。任一项非法都抛 ``ValueError``，绝不回退猜测。
    """
    if not isinstance(date_key, str) or _DATE_KEY_RE.fullmatch(date_key) is None:
        raise ValueError("date must be YYYY-MM-DD")
    if isinstance(tz_offset_minutes, bool) or not isinstance(
        tz_offset_minutes, int
    ):
        raise ValueError("tz_offset must be an integer")
    if (
        not -HISTORY_DAY_MAX_TZ_OFFSET_MINUTES
        <= tz_offset_minutes
        <= HISTORY_DAY_MAX_TZ_OFFSET_MINUTES
    ):
        raise ValueError("tz_offset out of range")
    try:
        year, month, day = (int(part) for part in date_key.split("-"))
        local_midnight = _dt.datetime(
            year, month, day, tzinfo=_dt.timezone.utc
        )
    except ValueError:
        raise ValueError("date must be a valid calendar day")
    start = local_midnight + _dt.timedelta(minutes=tz_offset_minutes)
    return start, start + _dt.timedelta(days=1)


def _normalize_status_filter(status: Any) -> Optional[List[str]]:
    """接受单个状态字符串、逗号分隔列表或序列；非法值抛错。"""
    if status is None:
        return None
    if isinstance(status, str):
        raw = [part.strip() for part in status.split(",") if part.strip()]
    elif isinstance(status, (list, tuple)):
        raw = [str(part).strip() for part in status if str(part).strip()]
    else:
        raise ValueError("invalid status filter")
    allowed = {"queued", "running", "ended", "cancelled"}
    if not raw or any(item not in allowed for item in raw):
        raise ValueError("invalid status filter")
    return raw


def _coerce_utc_dt(value: Any, name: str) -> _dt.datetime:
    if isinstance(value, _dt.datetime):
        return value
    parsed = _parse_datetime(value)
    if parsed is None:
        raise ValueError("%s must be a datetime" % name)
    return parsed


def _task_filter_sql(
    source_id: Optional[str],
    account_id: Optional[str],
    statuses: Optional[List[str]],
    day_start: Any,
    day_end: Any,
) -> Tuple[str, List[Any]]:
    """构造 tasks 查询的 WHERE 子句与参数（全部参数化，无拼接输入）。"""
    where, params = [], []
    if source_id is not None:
        where.append("source_id = ?")
        params.append(source_id)
    if account_id is not None:
        where.append("account_id = ?")
        params.append(account_id)
    if statuses:
        placeholders = ",".join("?" * len(statuses))
        where.append("status IN (%s)" % placeholders)
        params.extend(statuses)
    if day_start is not None or day_end is not None:
        day_column = "COALESCE(ended_at, started_at, updated_at, created_at)"
        if day_start is not None:
            where.append(day_column + " >= ?")
            params.append(_format_dt(_coerce_utc_dt(day_start, "day_start")))
        if day_end is not None:
            where.append(day_column + " < ?")
            params.append(_format_dt(_coerce_utc_dt(day_end, "day_end")))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return clause, params


def _clean_text(value: Any, limit: int, collapse: bool = True) -> Optional[str]:
    """白名单文本清洗：控制字符清除、空白折叠（可选）、截断。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, str):
        return None
    text = _CONTROL_RE.sub("", value)
    if collapse:
        text = re.sub(r"\s+", " ", text)
    text = text.strip()
    if not text:
        return None
    if len(text) > limit:
        text = text[: max(0, limit - 1)] + "\u2026"
    return text


def _clean_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (ValueError, AttributeError):
            return None
    return None


def _clean_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except (ValueError, AttributeError):
            return None
    else:
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _optional_nonneg_int(value: Any, name: str) -> Optional[int]:
    """事件字段：可选非负整数；出现但非法则抛错。"""
    if value is None:
        return None
    cleaned = _clean_int(value)
    if cleaned is None or cleaned < 0:
        raise ValueError("%s must be a non-negative integer" % name)
    return cleaned


def _optional_nonneg_float(value: Any, name: str) -> Optional[float]:
    if value is None:
        return None
    cleaned = _clean_float(value)
    if cleaned is None or cleaned < 0:
        raise ValueError("%s must be a non-negative number" % name)
    return cleaned


def _validate_event_keys(event: Dict[str, Any], allowed: set) -> None:
    """严格白名单：任何未知/敏感字段直接拒绝。"""
    if not isinstance(event, dict):
        raise ValueError("event must be a dict")
    for key in event:
        if not isinstance(key, str):
            raise ValueError("event keys must be strings")
        if _FORBIDDEN_FIELD_RE.search(key):
            raise ValueError("disallowed field: %s" % key)
    for key in event:
        if key not in allowed:
            raise ValueError("unexpected field: %s" % key)


def _event_type_of(event: Dict[str, Any]) -> str:
    raw = event.get("event_type") or event.get("type")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("event_type required")
    norm = (
        raw.strip()
        .lower()
        .replace("-", "_")
        .replace(" ", "_")
        .replace("/", "_")
        .lstrip("_")
    )
    mapping = {
        "tasks_start": "tasks/start",
        "task_start": "tasks/start",
        "start": "tasks/start",
        "tasks_end": "tasks/end",
        "task_end": "tasks/end",
        "end": "tasks/end",
        "requests_start": "requests/start",
        "request_start": "requests/start",
        "request_started": "requests/start",
        "requests_end": "requests/end",
        "request_end": "requests/end",
        "request_finished": "requests/end",
        "sources_heartbeat": "sources/heartbeat",
        "source_heartbeat": "sources/heartbeat",
        "heartbeat": "sources/heartbeat",
    }
    result = mapping.get(norm)
    if result is None:
        raise ValueError("unknown event type: %s" % raw)
    return result


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def _rows_to_dicts(rows: List[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# 事件字段白名单
# ---------------------------------------------------------------------------

_COMMON_EVENT_FIELDS = {"event_id", "source_id", "occurred_at", "event_type", "type"}

TASK_START_ALLOWED = _COMMON_EVENT_FIELDS | {
    "task_id",
    "external_task_id",
    "session_id",
    "account_id",
    "display_task",
    "model",
    "reasoning",
    "pid",
    "queue_reason",
}

TASK_END_ALLOWED = TASK_START_ALLOWED | {
    "ended_at",
    "exit_status",
    "exit_code",
    "result",
    "attribution_quality",
}

REQUEST_START_ALLOWED = _COMMON_EVENT_FIELDS | {
    "task_id",
    "external_task_id",
    "request_id",
    "external_request_id",
    "model",
}

REQUEST_END_ALLOWED = REQUEST_START_ALLOWED | {
    "ended_at",
    "status",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "upstream_cost",
    "currency",
    "error",
}

SOURCE_HEARTBEAT_ALLOWED = _COMMON_EVENT_FIELDS | {
    "kind",
    "display_name",
    "health",
}

_BALANCE_SNAPSHOT_FIELDS = frozenset(
    {
        "snapshot_id",
        "account_id",
        "balance_pool_id",
        "task_group_id",
        "reason",
        "fetched_at",
        "total_balance",
        "currency",
        "ok",
        "failure_reason",
    }
)


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS sources (
        source_id   TEXT PRIMARY KEY,
        kind        TEXT NOT NULL,
        display_name TEXT,
        enabled     INTEGER NOT NULL DEFAULT 1,
        last_seen_at TEXT,
        health      TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS accounts (
        account_id           TEXT PRIMARY KEY,
        balance_pool_id      TEXT,
        provider             TEXT NOT NULL,
        display_name         TEXT,
        keychain_service     TEXT,
        keychain_account     TEXT,
        currency             TEXT,
        low_balance_threshold REAL,
        enabled              INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id            TEXT PRIMARY KEY,
        source_id          TEXT NOT NULL REFERENCES sources(source_id),
        account_id         TEXT REFERENCES accounts(account_id),
        external_task_id   TEXT,
        session_id         TEXT,
        display_task       TEXT,
        model              TEXT,
        reasoning          TEXT,
        status             TEXT NOT NULL
                           CHECK(status IN ('queued','running','ended','cancelled')),
        started_at         TEXT,
        ended_at           TEXT,
        result             TEXT,
        attribution_quality TEXT,
        pid                INTEGER,
        exit_status        TEXT,
        exit_code          INTEGER,
        queue_reason       TEXT,
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS requests (
        request_id         TEXT PRIMARY KEY,
        task_id            TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        external_request_id TEXT,
        model              TEXT,
        started_at         TEXT,
        ended_at           TEXT,
        status             TEXT NOT NULL
                           CHECK(status IN ('running','ended','failed')),
        input_tokens       INTEGER,
        output_tokens      INTEGER,
        cached_tokens      INTEGER,
        upstream_cost      REAL,
        currency           TEXT,
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS balance_snapshots (
        snapshot_id      TEXT PRIMARY KEY,
        account_id       TEXT REFERENCES accounts(account_id),
        balance_pool_id  TEXT,
        task_group_id    TEXT,
        reason           TEXT,
        fetched_at       TEXT,
        total_balance    REAL,
        currency         TEXT,
        ok               INTEGER NOT NULL,
        failure_reason   TEXT,
        created_at       TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cost_results (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id        TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        method         TEXT NOT NULL
                       CHECK(method IN ('upstream_exact','token_local_estimate',
                                        'balance_delta_estimate','unavailable')),
        amount         REAL,
        currency       TEXT,
        confidence     REAL,
        account_delta  REAL,
        calculated_at  TEXT NOT NULL,
        reason         TEXT,
        uncertain      INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingested_events (
        event_id     TEXT PRIMARY KEY,
        source_id    TEXT NOT NULL,
        event_type   TEXT NOT NULL,
        occurred_at  TEXT,
        ingested_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version     INTEGER PRIMARY KEY,
        applied_at  TEXT NOT NULL
    )
    """,
)

_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_status_started ON tasks(status, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_source ON tasks(source_id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_account ON tasks(account_id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_ended ON tasks(ended_at)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_external ON tasks(source_id, external_task_id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_requests_task ON requests(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_requests_external ON requests(task_id, external_request_id)",
    "CREATE INDEX IF NOT EXISTS idx_requests_started ON requests(status, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_snapshots_account ON balance_snapshots(account_id)",
    "CREATE INDEX IF NOT EXISTS idx_snapshots_group ON balance_snapshots(task_group_id, fetched_at)",
    "CREATE INDEX IF NOT EXISTS idx_cost_task ON cost_results(task_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_cost_task_method ON cost_results(task_id, method)",
)


# ---------------------------------------------------------------------------
# UnifiedStore
# ---------------------------------------------------------------------------


class UnifiedStore:
    """阶段 A1 SQLite 存储引擎。

    db_path 缺省为 ~/Library/Application Support/DeepSeekWorkerMonitor/
    monitor.sqlite3；测试请显式传入临时路径。
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        *,
        size_limit_bytes: int = DEFAULT_SIZE_LIMIT_BYTES,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        sweep_on_open: bool = True,
    ):
        self.db_path = os.path.abspath(db_path or DEFAULT_DB_PATH)
        self.data_dir = os.path.dirname(self.db_path)
        os.makedirs(self.data_dir, exist_ok=True)
        self.size_limit_bytes = int(size_limit_bytes)
        self.retention_days = int(retention_days)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.lock = threading.RLock()
        self._ensure_schema()
        if sweep_on_open:
            self.sweep()

    # ------------------------------------------------------------ connections

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.db_path,
            timeout=max(1, self.busy_timeout_ms / 1000.0),
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=%d" % self.busy_timeout_ms)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    @contextlib.contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextlib.contextmanager
    def _write_transaction(self):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def _run(self, fn, write: bool):
        with self.lock:
            last_error = None
            for attempt in range(4):
                try:
                    context = (
                        self._write_transaction() if write else self._connection()
                    )
                    with context as connection:
                        return fn(connection)
                except sqlite3.OperationalError as exc:
                    last_error = exc
                    if "locked" not in str(exc).lower() or attempt == 3:
                        raise
                    time.sleep(0.05 * (attempt + 1))
            raise last_error  # pragma: no cover

    def _in_read(self, fn):
        return self._run(fn, write=False)

    def _in_write(self, fn):
        return self._run(fn, write=True)

    # ---------------------------------------------------------------- schema

    def _ensure_schema(self) -> None:
        def work(connection):
            for statement in _SCHEMA_SQL:
                connection.execute(statement)
            for statement in _INDEX_SQL:
                connection.execute(statement)
            self._ensure_accounting_columns(connection)
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
                "VALUES (?, ?)",
                (SCHEMA_VERSION_INITIAL, _format_dt(_now_utc())),
            )

        self._in_write(work)

    @staticmethod
    def _ensure_accounting_columns(connection) -> None:
        """增量列迁移：旧库补齐，新库由 DDL + 同一迁移路径创建。

        幂等：每次打开都检查 PRAGMA table_info，缺失才 ALTER；最后登记
        SCHEMA_VERSION_BALANCE_POOL，绝不删除/改写既有历史。
        """
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(cost_results)")
        }
        if "uncertain" not in columns:
            connection.execute(
                "ALTER TABLE cost_results "
                "ADD COLUMN uncertain INTEGER NOT NULL DEFAULT 0"
            )
        account_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(accounts)")
        }
        if "balance_pool_id" not in account_columns:
            connection.execute(
                "ALTER TABLE accounts ADD COLUMN balance_pool_id TEXT"
            )
        snapshot_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(balance_snapshots)")
        }
        if "balance_pool_id" not in snapshot_columns:
            connection.execute(
                "ALTER TABLE balance_snapshots "
                "ADD COLUMN balance_pool_id TEXT"
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_accounts_pool "
            "ON accounts(balance_pool_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_snapshots_pool "
            "ON balance_snapshots(balance_pool_id, fetched_at)"
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
            "VALUES (?, ?)",
            (SCHEMA_VERSION_BALANCE_POOL, _format_dt(_now_utc())),
        )

    def _migration_applied(self, version: int) -> bool:
        def read(connection):
            row = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
            ).fetchone()
            return row is not None

        return self._in_read(read)

    def schema_migrations(self) -> List[Dict[str, Any]]:
        def read(connection):
            rows = connection.execute(
                "SELECT version, applied_at FROM schema_migrations "
                "ORDER BY version ASC"
            ).fetchall()
            return _rows_to_dicts(rows)

        return self._in_read(read)

    # --------------------------------------------------- ensure source/account

    def _ensure_source_locked(
        self,
        connection,
        source_id: str,
        kind: str = "unknown",
        display_name: Optional[str] = None,
        health: Optional[str] = None,
        last_seen_at: Optional[str] = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO sources(source_id, kind, display_name, enabled,
                                last_seen_at, health)
            VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                kind = COALESCE(NULLIF(excluded.kind, 'unknown'), sources.kind),
                display_name = COALESCE(excluded.display_name, sources.display_name),
                last_seen_at = COALESCE(excluded.last_seen_at, sources.last_seen_at),
                health = COALESCE(excluded.health, sources.health)
            """,
            (
                source_id,
                kind,
                display_name,
                last_seen_at,
                health,
            ),
        )

    def ensure_source(
        self,
        source_id: str,
        kind: Optional[str] = None,
        display_name: Optional[str] = None,
        health: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_id = _clean_text(source_id, 128, collapse=False)
        if not clean_id:
            raise ValueError("source_id required")
        clean_kind = _clean_text(kind, 64, collapse=False) or "unknown"
        clean_name = _clean_text(display_name, 200)
        clean_health = _clean_text(health, 64, collapse=False) or "ok"

        def work(connection):
            self._ensure_source_locked(
                connection,
                clean_id,
                kind=clean_kind,
                display_name=clean_name,
                health=clean_health,
                last_seen_at=_format_dt(_now_utc()),
            )
            return {"ok": True, "source_id": clean_id}

        return self._in_write(work)

    def _ensure_account_locked(
        self,
        connection,
        account_id: str,
        balance_pool_id: Optional[str] = None,
        provider: Optional[str] = None,
        display_name: Optional[str] = None,
        keychain_service: Optional[str] = None,
        keychain_account: Optional[str] = None,
        currency: Optional[str] = None,
        low_balance_threshold: Optional[float] = None,
        enabled: bool = True,
    ) -> None:
        if not provider:
            provider = "unknown"
        connection.execute(
            """
            INSERT INTO accounts(account_id, balance_pool_id, provider, display_name,
                                 keychain_service, keychain_account, currency,
                                 low_balance_threshold, enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                balance_pool_id = COALESCE(excluded.balance_pool_id,
                                           accounts.balance_pool_id),
                provider = COALESCE(excluded.provider, accounts.provider),
                display_name = COALESCE(excluded.display_name, accounts.display_name),
                keychain_service = COALESCE(excluded.keychain_service,
                                            accounts.keychain_service),
                keychain_account = COALESCE(excluded.keychain_account,
                                            accounts.keychain_account),
                currency = COALESCE(excluded.currency, accounts.currency),
                low_balance_threshold = COALESCE(excluded.low_balance_threshold,
                                                 accounts.low_balance_threshold),
                enabled = excluded.enabled
            """,
            (
                account_id,
                balance_pool_id,
                provider,
                display_name,
                keychain_service,
                keychain_account,
                currency,
                low_balance_threshold,
                1 if enabled else 0,
            ),
        )

    def ensure_account(
        self,
        account_id: str,
        balance_pool_id: Optional[str] = None,
        provider: Optional[str] = None,
        display_name: Optional[str] = None,
        keychain_service: Optional[str] = None,
        keychain_account: Optional[str] = None,
        currency: Optional[str] = None,
        low_balance_threshold: Optional[float] = None,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        clean_id = _clean_text(account_id, 128, collapse=False)
        if not clean_id:
            raise ValueError("account_id required")
        threshold = _clean_float(low_balance_threshold)

        def work(connection):
            self._ensure_account_locked(
                connection,
                clean_id,
                balance_pool_id=_clean_text(
                    balance_pool_id, 128, collapse=False
                ),
                provider=_clean_text(provider, 64, collapse=False),
                display_name=_clean_text(display_name, 200),
                keychain_service=_clean_text(keychain_service, 128, collapse=False),
                keychain_account=_clean_text(keychain_account, 128, collapse=False),
                currency=_clean_text(currency, 16, collapse=False),
                low_balance_threshold=threshold,
                enabled=enabled,
            )
            return {"ok": True, "account_id": clean_id}

        return self._in_write(work)

    # ------------------------------------------------------------ event entry

    def apply_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """版本化事件入口，统一做白名单与幂等处理。"""
        if not isinstance(event, dict):
            raise ValueError("event must be a dict")
        event_type = _event_type_of(event)
        if event_type == "tasks/start":
            return self.task_start(event)
        if event_type == "tasks/end":
            return self.task_end(event)
        if event_type == "requests/start":
            return self.request_start(event)
        if event_type == "requests/end":
            return self.request_end(event)
        if event_type == "sources/heartbeat":
            return self.source_heartbeat(event)
        raise ValueError("unknown event type: %s" % event_type)  # pragma: no cover

    def _prepare_event(self, event: Dict[str, Any], allowed: set):
        _validate_event_keys(event, allowed)
        payload_bytes = len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
        if payload_bytes > MAX_EVENT_BYTES:
            raise ValueError("event too large")
        event_id = _clean_text(event.get("event_id"), 128, collapse=False)
        if not event_id:
            raise ValueError("event_id required")
        source_id = _clean_text(event.get("source_id"), 128, collapse=False)
        if not source_id:
            raise ValueError("source_id required")
        occurred_at = _format_dt(
            _parse_datetime(event.get("occurred_at")) or _now_utc()
        )
        return event_id, source_id, occurred_at

    def _mark_event_locked(
        self,
        connection,
        event_id: str,
        source_id: str,
        event_type: str,
        occurred_at: Optional[str],
        ingested_at: str,
    ) -> bool:
        """返回 True 表示首次摄入；False 表示重复。"""
        cursor = connection.execute(
            "INSERT OR IGNORE INTO ingested_events"
            "(event_id, source_id, event_type, occurred_at, ingested_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (event_id, source_id, event_type, occurred_at, ingested_at),
        )
        return cursor.rowcount > 0

    def _touch_source_locked(
        self, connection, source_id: str, occurred_at: str, health: Optional[str]
    ) -> None:
        connection.execute(
            "UPDATE sources SET last_seen_at = ?, health = COALESCE(?, health) "
            "WHERE source_id = ?",
            (occurred_at, health, source_id),
        )

    # ------------------------------------------------------------- task events

    def task_start(self, event: Dict[str, Any]) -> Dict[str, Any]:
        event_id, source_id, occurred_at = self._prepare_event(
            event, TASK_START_ALLOWED
        )
        external_task_id = _clean_text(
            event.get("external_task_id"), 256, collapse=False
        )
        provided_task_id = _clean_text(event.get("task_id"), 256, collapse=False)
        if not external_task_id and not provided_task_id:
            raise ValueError("task_id or external_task_id required")
        local_task_id = provided_task_id or "%s:%s" % (source_id, external_task_id)
        account_id = _clean_text(event.get("account_id"), 128, collapse=False)
        session_id = _clean_text(event.get("session_id"), 256, collapse=False)
        display_task = _clean_text(event.get("display_task"), 300)
        model = _clean_text(event.get("model"), 64, collapse=False)
        reasoning = _clean_text(event.get("reasoning"), 64, collapse=False)
        pid = _clean_int(event.get("pid"))
        queue_reason = _clean_text(event.get("queue_reason"), 64, collapse=False)
        now_iso = _format_dt(_now_utc())

        def work(connection):
            if not self._mark_event_locked(
                connection, event_id, source_id, "tasks/start", occurred_at, now_iso
            ):
                return {
                    "ok": True,
                    "duplicate": True,
                    "event_id": event_id,
                    "event_type": "tasks/start",
                    "task_id": local_task_id,
                }
            self._ensure_source_locked(
                connection, source_id, kind="unknown", last_seen_at=occurred_at
            )
            if account_id:
                self._ensure_account_locked(connection, account_id)
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (local_task_id,)
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO tasks(task_id, source_id, account_id,
                                      external_task_id, session_id, display_task,
                                      model, reasoning, status, started_at,
                                      ended_at, result, attribution_quality,
                                      pid, exit_status, exit_code, queue_reason,
                                      created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, NULL, NULL,
                            NULL, ?, NULL, NULL, ?, ?, ?)
                    """,
                    (
                        local_task_id,
                        source_id,
                        account_id,
                        external_task_id,
                        session_id,
                        display_task,
                        model,
                        reasoning,
                        occurred_at,
                        pid,
                        queue_reason,
                        now_iso,
                        now_iso,
                    ),
                )
            else:
                existing = dict(row)
                if existing.get("status") in ("ended", "cancelled"):
                    # 来源复用 task_id 重新开始：允许任务生命周期重开。
                    connection.execute(
                        """
                        UPDATE tasks SET source_id = ?, account_id = ?,
                            external_task_id = ?, session_id = ?,
                            display_task = ?, model = ?, reasoning = ?,
                            status = 'running', started_at = ?, ended_at = NULL,
                            result = NULL, attribution_quality = NULL,
                            pid = ?, exit_status = NULL, exit_code = NULL,
                            queue_reason = ?, updated_at = ?
                        WHERE task_id = ?
                        """,
                        (
                            source_id,
                            account_id or existing.get("account_id"),
                            external_task_id or existing.get("external_task_id"),
                            session_id or existing.get("session_id"),
                            display_task or existing.get("display_task"),
                            model or existing.get("model"),
                            reasoning or existing.get("reasoning"),
                            occurred_at,
                            pid or existing.get("pid"),
                            queue_reason,
                            now_iso,
                            local_task_id,
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE tasks SET source_id = ?, account_id = ?,
                            external_task_id = ?, session_id = ?,
                            display_task = ?, model = ?, reasoning = ?,
                            status = 'running',
                            started_at = COALESCE(?, started_at),
                            ended_at = NULL, result = NULL,
                            attribution_quality = NULL, pid = ?,
                            queue_reason = ?, updated_at = ?
                        WHERE task_id = ?
                        """,
                        (
                            source_id,
                            account_id or existing.get("account_id"),
                            external_task_id or existing.get("external_task_id"),
                            session_id or existing.get("session_id"),
                            display_task or existing.get("display_task"),
                            model or existing.get("model"),
                            reasoning or existing.get("reasoning"),
                            occurred_at,
                            pid or existing.get("pid"),
                            queue_reason,
                            now_iso,
                            local_task_id,
                        ),
                    )
            return {
                "ok": True,
                "duplicate": False,
                "event_id": event_id,
                "event_type": "tasks/start",
                "task_id": local_task_id,
                "source_id": source_id,
            }

        return self._in_write(work)

    def task_end(self, event: Dict[str, Any]) -> Dict[str, Any]:
        event_id, source_id, occurred_at = self._prepare_event(event, TASK_END_ALLOWED)
        external_task_id = _clean_text(
            event.get("external_task_id"), 256, collapse=False
        )
        provided_task_id = _clean_text(event.get("task_id"), 256, collapse=False)
        if not external_task_id and not provided_task_id:
            raise ValueError("task_id or external_task_id required")
        local_task_id = provided_task_id or "%s:%s" % (source_id, external_task_id)
        ended_at = _format_dt(
            _parse_datetime(event.get("ended_at")) or _now_utc()
        )
        exit_status = _clean_text(event.get("exit_status"), 64, collapse=False)
        exit_code = _clean_int(event.get("exit_code"))
        result = _clean_text(event.get("result"), 2000)
        quality = _clean_text(event.get("attribution_quality"), 32, collapse=False)
        if quality is not None and quality not in ("exact", "estimate", "uncertain"):
            raise ValueError("invalid attribution_quality: %s" % quality)
        account_id = _clean_text(event.get("account_id"), 128, collapse=False)
        session_id = _clean_text(event.get("session_id"), 256, collapse=False)
        display_task = _clean_text(event.get("display_task"), 300)
        model = _clean_text(event.get("model"), 64, collapse=False)
        reasoning = _clean_text(event.get("reasoning"), 64, collapse=False)
        now_iso = _format_dt(_now_utc())

        def work(connection):
            if not self._mark_event_locked(
                connection, event_id, source_id, "tasks/end", occurred_at, now_iso
            ):
                return {
                    "ok": True,
                    "duplicate": True,
                    "event_id": event_id,
                    "event_type": "tasks/end",
                    "task_id": local_task_id,
                }
            self._ensure_source_locked(
                connection, source_id, kind="unknown", last_seen_at=occurred_at
            )
            if account_id:
                self._ensure_account_locked(connection, account_id)
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (local_task_id,)
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO tasks(task_id, source_id, account_id,
                                      external_task_id, session_id, display_task,
                                      model, reasoning, status, started_at,
                                      ended_at, result, attribution_quality,
                                      pid, exit_status, exit_code, queue_reason,
                                      created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ended', NULL, ?, ?, ?, NULL,
                            ?, ?, ?, ?, ?)
                    """,
                    (
                        local_task_id,
                        source_id,
                        account_id,
                        external_task_id,
                        session_id,
                        display_task,
                        model,
                        reasoning,
                        ended_at,
                        result,
                        quality,
                        exit_status,
                        exit_code,
                        None,
                        now_iso,
                        now_iso,
                    ),
                )
                return {
                    "ok": True,
                    "duplicate": False,
                    "event_id": event_id,
                    "event_type": "tasks/end",
                    "task_id": local_task_id,
                }
            existing = dict(row)
            if existing.get("status") in ("ended", "cancelled"):
                return {
                    "ok": True,
                    "duplicate": True,
                    "event_id": event_id,
                    "event_type": "tasks/end",
                    "task_id": local_task_id,
                }
            connection.execute(
                """
                UPDATE tasks SET status = 'ended', ended_at = ?,
                    result = COALESCE(?, result),
                    attribution_quality = COALESCE(?, attribution_quality),
                    exit_status = COALESCE(?, exit_status),
                    exit_code = COALESCE(?, exit_code),
                    queue_reason = NULL, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    ended_at,
                    result,
                    quality,
                    exit_status,
                    exit_code,
                    now_iso,
                    local_task_id,
                ),
            )
            return {
                "ok": True,
                "duplicate": False,
                "event_id": event_id,
                "event_type": "tasks/end",
                "task_id": local_task_id,
            }

        return self._in_write(work)

    # ---------------------------------------------------------- request events

    def _resolve_task_locked(
        self, connection, source_id: str, task_id: Optional[str], external_task_id: Optional[str]
    ) -> Optional[str]:
        if task_id:
            row = connection.execute(
                "SELECT task_id FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is not None:
                return row["task_id"]
        if external_task_id:
            row = connection.execute(
                "SELECT task_id FROM tasks WHERE source_id = ? AND external_task_id = ?",
                (source_id, external_task_id),
            ).fetchone()
            if row is not None:
                return row["task_id"]
        return None

    def request_start(self, event: Dict[str, Any]) -> Dict[str, Any]:
        event_id, source_id, occurred_at = self._prepare_event(
            event, REQUEST_START_ALLOWED
        )
        provided_task_id = _clean_text(event.get("task_id"), 256, collapse=False)
        external_task_id = _clean_text(
            event.get("external_task_id"), 256, collapse=False
        )
        if not provided_task_id and not external_task_id:
            raise ValueError("task_id or external_task_id required for request")
        request_id = _clean_text(event.get("request_id"), 256, collapse=False)
        external_request_id = _clean_text(
            event.get("external_request_id"), 256, collapse=False
        )
        if not request_id and not external_request_id:
            raise ValueError("request_id or external_request_id required")
        local_request_id = request_id or "%s:%s" % (source_id, external_request_id)
        model = _clean_text(event.get("model"), 64, collapse=False)
        now_iso = _format_dt(_now_utc())

        def work(connection):
            if not self._mark_event_locked(
                connection,
                event_id,
                source_id,
                "requests/start",
                occurred_at,
                now_iso,
            ):
                return {
                    "ok": True,
                    "duplicate": True,
                    "event_id": event_id,
                    "event_type": "requests/start",
                    "request_id": local_request_id,
                }
            self._ensure_source_locked(
                connection, source_id, kind="unknown", last_seen_at=occurred_at
            )
            resolved_task_id = self._resolve_task_locked(
                connection, source_id, provided_task_id, external_task_id
            )
            if not resolved_task_id:
                raise ValueError("unknown task for request start")
            row = connection.execute(
                "SELECT * FROM requests WHERE request_id = ?", (local_request_id,)
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO requests(request_id, task_id, external_request_id,
                                         model, started_at, ended_at, status,
                                         input_tokens, output_tokens, cached_tokens,
                                         upstream_cost, currency, created_at,
                                         updated_at)
                    VALUES (?, ?, ?, ?, ?, NULL, 'running', NULL, NULL, NULL,
                            NULL, NULL, ?, ?)
                    """,
                    (
                        local_request_id,
                        resolved_task_id,
                        external_request_id,
                        model,
                        occurred_at,
                        now_iso,
                        now_iso,
                    ),
                )
            else:
                existing = dict(row)
                if existing.get("status") in ("ended", "failed"):
                    return {
                        "ok": True,
                        "duplicate": True,
                        "event_id": event_id,
                        "event_type": "requests/start",
                        "request_id": local_request_id,
                    }
                connection.execute(
                    """
                    UPDATE requests SET task_id = ?, external_request_id = ?,
                        model = COALESCE(?, model),
                        started_at = COALESCE(?, started_at),
                        updated_at = ?
                    WHERE request_id = ?
                    """,
                    (
                        resolved_task_id,
                        external_request_id or existing.get("external_request_id"),
                        model,
                        occurred_at,
                        now_iso,
                        local_request_id,
                    ),
                )
            return {
                "ok": True,
                "duplicate": False,
                "event_id": event_id,
                "event_type": "requests/start",
                "request_id": local_request_id,
                "task_id": resolved_task_id,
            }

        return self._in_write(work)

    def _resolve_request_locked(
        self,
        connection,
        source_id: str,
        request_id: Optional[str],
        external_request_id: Optional[str],
        task_id: Optional[str],
        external_task_id: Optional[str],
    ) -> Optional[sqlite3.Row]:
        if request_id:
            row = connection.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is not None:
                return row
        if external_request_id:
            if task_id:
                row = connection.execute(
                    "SELECT * FROM requests WHERE task_id = ? AND external_request_id = ?",
                    (task_id, external_request_id),
                ).fetchone()
                if row is not None:
                    return row
            elif external_task_id:
                row = connection.execute(
                    """
                    SELECT r.* FROM requests r
                    JOIN tasks t ON t.task_id = r.task_id
                    WHERE t.source_id = ? AND t.external_task_id = ?
                      AND r.external_request_id = ?
                    """,
                    (source_id, external_task_id, external_request_id),
                ).fetchone()
                if row is not None:
                    return row
        return None

    def request_end(self, event: Dict[str, Any]) -> Dict[str, Any]:
        event_id, source_id, occurred_at = self._prepare_event(
            event, REQUEST_END_ALLOWED
        )
        request_id = _clean_text(event.get("request_id"), 256, collapse=False)
        external_request_id = _clean_text(
            event.get("external_request_id"), 256, collapse=False
        )
        if not request_id and not external_request_id:
            raise ValueError("request_id or external_request_id required")
        provided_task_id = _clean_text(event.get("task_id"), 256, collapse=False)
        external_task_id = _clean_text(
            event.get("external_task_id"), 256, collapse=False
        )
        ended_at = _format_dt(
            _parse_datetime(event.get("ended_at")) or _now_utc()
        )
        status = _clean_text(event.get("status"), 16, collapse=False) or "ended"
        if status not in ("ended", "failed"):
            raise ValueError("request status must be ended or failed")
        input_tokens = _optional_nonneg_int(event.get("input_tokens"), "input_tokens")
        output_tokens = _optional_nonneg_int(event.get("output_tokens"), "output_tokens")
        cached_tokens = _optional_nonneg_int(event.get("cached_tokens"), "cached_tokens")
        upstream_cost = _optional_nonneg_float(
            event.get("upstream_cost"), "upstream_cost"
        )
        currency = _clean_text(event.get("currency"), 16, collapse=False)
        error = _clean_text(event.get("error"), 500)
        model = _clean_text(event.get("model"), 64, collapse=False)
        now_iso = _format_dt(_now_utc())

        def work(connection):
            if not self._mark_event_locked(
                connection, event_id, source_id, "requests/end", occurred_at, now_iso
            ):
                return {
                    "ok": True,
                    "duplicate": True,
                    "event_id": event_id,
                    "event_type": "requests/end",
                    "request_id": request_id or external_request_id,
                }
            self._ensure_source_locked(
                connection, source_id, kind="unknown", last_seen_at=occurred_at
            )
            row = self._resolve_request_locked(
                connection,
                source_id,
                request_id,
                external_request_id,
                provided_task_id,
                external_task_id,
            )
            if row is None:
                raise ValueError("unknown request for request end")
            existing = dict(row)
            if existing.get("status") in ("ended", "failed"):
                return {
                    "ok": True,
                    "duplicate": True,
                    "event_id": event_id,
                    "event_type": "requests/end",
                    "request_id": existing["request_id"],
                }
            connection.execute(
                """
                UPDATE requests SET ended_at = ?, status = ?,
                    input_tokens = COALESCE(?, input_tokens),
                    output_tokens = COALESCE(?, output_tokens),
                    cached_tokens = COALESCE(?, cached_tokens),
                    upstream_cost = COALESCE(?, upstream_cost),
                    currency = COALESCE(?, currency),
                    model = COALESCE(?, model),
                    updated_at = ?
                WHERE request_id = ?
                """,
                (
                    ended_at,
                    status,
                    input_tokens,
                    output_tokens,
                    cached_tokens,
                    upstream_cost,
                    currency,
                    model,
                    now_iso,
                    existing["request_id"],
                ),
            )
            return {
                "ok": True,
                "duplicate": False,
                "event_id": event_id,
                "event_type": "requests/end",
                "request_id": existing["request_id"],
                "task_id": existing["task_id"],
            }

        return self._in_write(work)

    # ------------------------------------------------------- source heartbeat

    def source_heartbeat(self, event: Dict[str, Any]) -> Dict[str, Any]:
        event_id, source_id, occurred_at = self._prepare_event(
            event, SOURCE_HEARTBEAT_ALLOWED
        )
        kind = _clean_text(event.get("kind"), 64, collapse=False) or "unknown"
        display_name = _clean_text(event.get("display_name"), 200)
        health = _clean_text(event.get("health"), 64, collapse=False) or "ok"
        now_iso = _format_dt(_now_utc())

        def work(connection):
            if not self._mark_event_locked(
                connection,
                event_id,
                source_id,
                "sources/heartbeat",
                occurred_at,
                now_iso,
            ):
                return {
                    "ok": True,
                    "duplicate": True,
                    "event_id": event_id,
                    "event_type": "sources/heartbeat",
                    "source_id": source_id,
                }
            self._ensure_source_locked(
                connection,
                source_id,
                kind=kind,
                display_name=display_name,
                health=health,
                last_seen_at=occurred_at,
            )
            return {
                "ok": True,
                "duplicate": False,
                "event_id": event_id,
                "event_type": "sources/heartbeat",
                "source_id": source_id,
            }

        return self._in_write(work)

    # --------------------------------------------------------- legacy import

    def import_legacy_state(self, path: str) -> Dict[str, Any]:
        """只读导入旧 MonitorStore 的 state.json（Codex Worker 历史）。

        绝不修改/重命名/删除原文件；迁移标记写入 schema_migrations 保证
        幂等。文件里出现任何未列入白名单的字段（如 prompt/api_key）都不会
        进入数据库。
        """
        if self._migration_applied(SCHEMA_VERSION_LEGACY_IMPORT):
            return {
                "ok": True,
                "imported": False,
                "skipped": True,
                "reason": "already_imported",
            }
        abs_path = os.path.abspath(path)
        if not os.path.isfile(abs_path):
            return {"ok": False, "imported": False, "reason": "missing"}
        try:
            if os.path.getsize(abs_path) > MAX_IMPORT_BYTES:
                return {"ok": False, "imported": False, "reason": "too_large"}
            with open(abs_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, TypeError):
            return {"ok": False, "imported": False, "reason": "unreadable"}
        if not isinstance(payload, dict):
            return {"ok": False, "imported": False, "reason": "invalid_shape"}

        source_id = "codex-worker"
        account_id = "codex-deepseek"

        def work(connection):
            self._ensure_source_locked(
                connection,
                source_id,
                kind="codex-worker",
                display_name="Codex Worker",
            )
            self._ensure_account_locked(
                connection,
                account_id,
                provider="deepseek",
                display_name="DeepSeek",
                keychain_service="codex-deepseek-api",
                keychain_account="deepseek",
            )
            imported_tasks = 0
            raw_tasks = payload.get("tasks")
            if isinstance(raw_tasks, dict):
                for run_id, raw in raw_tasks.items():
                    record = self._legacy_task_record(source_id, run_id, raw)
                    if record is None:
                        continue
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO tasks(
                            task_id, source_id, account_id, external_task_id,
                            session_id, display_task, model, reasoning, status,
                            started_at, ended_at, result, attribution_quality,
                            pid, exit_status, exit_code, queue_reason,
                            created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?,
                                ?, ?, ?, ?)
                        """,
                        record,
                    )
                    if connection.execute(
                        "SELECT changes() AS n"
                    ).fetchone()["n"] > 0:
                        imported_tasks += 1
            imported_snapshots = 0
            raw_balances = payload.get("balance_records")
            if isinstance(raw_balances, dict):
                for group_id, group_record in raw_balances.items():
                    if not isinstance(group_record, dict):
                        continue
                    for side in ("start", "end"):
                        snapshots = self._legacy_snapshot_records(
                            connection, group_id, side, group_record.get(side)
                        )
                        for snapshot in snapshots:
                            connection.execute(
                                """
                                INSERT OR IGNORE INTO balance_snapshots(
                                    snapshot_id, account_id, task_group_id,
                                    reason, fetched_at, total_balance, currency,
                                    ok, failure_reason, created_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                snapshot,
                            )
                            if connection.execute(
                                "SELECT changes() AS n"
                            ).fetchone()["n"] > 0:
                                imported_snapshots += 1
            now_iso = _format_dt(_now_utc())
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
                "VALUES (?, ?)",
                (SCHEMA_VERSION_LEGACY_IMPORT, now_iso),
            )
            return {
                "ok": True,
                "imported": True,
                "source_id": source_id,
                "account_id": account_id,
                "tasks": imported_tasks,
                "balance_snapshots": imported_snapshots,
            }

        return self._in_write(work)

    def _legacy_task_record(
        self, source_id: str, run_id: Any, raw: Any
    ) -> Optional[tuple]:
        if not isinstance(raw, dict):
            return None
        status = raw.get("status")
        if status not in ("queued", "running", "ended", "cancelled"):
            return None
        clean_run_id = _clean_text(str(run_id), 256, collapse=False)
        if not clean_run_id:
            return None
        local_task_id = "%s:%s" % (source_id, clean_run_id)
        display_task = _clean_text(raw.get("display_task"), 300)
        if not display_task:
            display_task = _clean_text(raw.get("task_summary"), 300)
        now_iso = _format_dt(_now_utc())
        return (
            local_task_id,
            source_id,
            "codex-deepseek",
            clean_run_id,
            _clean_text(raw.get("thread_id"), 256, collapse=False),
            display_task,
            _clean_text(raw.get("model"), 64, collapse=False),
            _clean_text(raw.get("reasoning"), 64, collapse=False),
            status,
            _format_dt(_parse_datetime(raw.get("started_at"))),
            _format_dt(_parse_datetime(raw.get("ended_at"))),
            _clean_text(raw.get("result"), 2000)
            or _clean_text(raw.get("exit_status"), 2000),
            _clean_int(raw.get("pid")),
            _clean_text(raw.get("exit_status"), 64, collapse=False),
            _clean_int(raw.get("exit_code")),
            _clean_text(raw.get("queue_reason"), 64, collapse=False),
            now_iso,
            now_iso,
        )

    def _legacy_snapshot_records(
        self, connection, group_id: Any, side: str, record: Any
    ) -> List[tuple]:
        if not isinstance(record, dict):
            return []
        clean_group = _clean_text(str(group_id), 128, collapse=False)
        if not clean_group:
            return []
        ok = record.get("ok") is True
        failure_reason = _clean_text(record.get("reason"), 256, collapse=False)
        payload = record.get("payload")
        fetched_at = None
        entries: List[Tuple[Optional[str], Optional[float]]] = []
        if isinstance(payload, dict):
            fetched_at = _format_dt(
                _parse_datetime(payload.get("fetched_at"))
                or _parse_datetime(record.get("fetched_at"))
            )
            raw_balances = payload.get("balances")
            if isinstance(raw_balances, list):
                for item in raw_balances:
                    if not isinstance(item, dict):
                        continue
                    currency = _clean_text(item.get("currency"), 16, collapse=False)
                    total = _clean_float(item.get("total_balance"))
                    if currency is not None and total is not None:
                        entries.append((currency, total))
        if not entries:
            entries.append((None, None))
        now_iso = _format_dt(_now_utc())
        results = []
        for currency, total in entries:
            safe_currency = currency or "unknown"
            snapshot_id = "legacy:%s:%s:%s" % (
                clean_group,
                side,
                safe_currency,
            )
            results.append(
                (
                    snapshot_id,
                    "codex-deepseek",
                    clean_group,
                    "legacy_import_%s" % side,
                    fetched_at,
                    total,
                    currency,
                    1 if ok else 0,
                    failure_reason,
                    now_iso,
                )
            )
        return results

    # ----------------------------------------------------------------- costs

    def record_cost_result(
        self,
        task_id: str,
        method: str,
        amount: Optional[float] = None,
        currency: Optional[str] = None,
        confidence: Optional[float] = None,
        account_delta: Optional[float] = None,
        reason: Optional[str] = None,
        uncertain: Optional[bool] = None,
    ) -> Dict[str, Any]:
        clean_task = _clean_text(task_id, 256, collapse=False)
        if not clean_task:
            raise ValueError("task_id required")
        if method not in _COST_METHODS:
            raise ValueError("invalid cost method: %s" % method)
        clean_amount = _clean_float(amount)
        clean_delta = _clean_float(account_delta)
        clean_confidence = _clean_float(confidence)
        if clean_confidence is not None and not 0.0 <= clean_confidence <= 1.0:
            raise ValueError("confidence must be within 0..1")
        clean_uncertain = bool(uncertain) if uncertain is not None else False

        def work(connection):
            task = connection.execute(
                "SELECT status FROM tasks WHERE task_id = ?", (clean_task,)
            ).fetchone()
            if task is None:
                raise ValueError("unknown task for cost result")
            if task["status"] in ("running", "queued"):
                raise ValueError("running task cannot be settled")
            now_iso = _format_dt(_now_utc())
            connection.execute(
                """
                INSERT INTO cost_results(task_id, method, amount, currency,
                                         confidence, account_delta, calculated_at,
                                         reason, uncertain)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, method) DO UPDATE SET
                    amount = excluded.amount,
                    currency = excluded.currency,
                    confidence = excluded.confidence,
                    account_delta = excluded.account_delta,
                    calculated_at = excluded.calculated_at,
                    reason = excluded.reason,
                    uncertain = excluded.uncertain
                """,
                (
                    clean_task,
                    method,
                    clean_amount,
                    _clean_text(currency, 16, collapse=False),
                    clean_confidence,
                    clean_delta,
                    now_iso,
                    _clean_text(reason, 256),
                    1 if clean_uncertain else 0,
                ),
            )
            return {
                "ok": True,
                "task_id": clean_task,
                "method": method,
                "uncertain": clean_uncertain,
            }

        return self._in_write(work)

    # ----------------------------------------------------- B2 核算持久化

    def record_balance_snapshots(
        self, snapshots: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """幂等写入余额快照；每币种独立一行，snapshot_id 冲突时忽略。

        每行只接受白名单字段；ok=False 时只记录分类原因（total_balance/
        currency 为 NULL），成功行必须同时给出余额与币种。
        """
        if not isinstance(snapshots, list):
            raise ValueError("snapshots must be a list")
        rows = []
        for snapshot in snapshots:
            if not isinstance(snapshot, dict):
                raise ValueError("snapshot must be a dict")
            for key in snapshot:
                if _FORBIDDEN_FIELD_RE.search(key):
                    raise ValueError("disallowed field: %s" % key)
                if key not in _BALANCE_SNAPSHOT_FIELDS:
                    raise ValueError("unexpected field: %s" % key)
            snapshot_id = _clean_text(snapshot.get("snapshot_id"), 256, collapse=False)
            account_id = _clean_text(snapshot.get("account_id"), 128, collapse=False)
            balance_pool_id = _clean_text(
                snapshot.get("balance_pool_id"), 128, collapse=False
            )
            if not snapshot_id or not account_id:
                raise ValueError("snapshot_id and account_id required")
            ok = snapshot.get("ok")
            if not isinstance(ok, bool):
                raise ValueError("ok must be a boolean")
            total = _clean_float(snapshot.get("total_balance"))
            currency = _clean_text(snapshot.get("currency"), 16, collapse=False)
            if ok and total is None:
                raise ValueError("successful snapshot requires total_balance")
            if ok and currency is None:
                raise ValueError("successful snapshot requires currency")
            fetched_at = _format_dt(_parse_datetime(snapshot.get("fetched_at")))
            if fetched_at is None:
                fetched_at = _format_dt(_now_utc())
            rows.append(
                (
                    snapshot_id,
                    account_id,
                    balance_pool_id,
                    _clean_text(snapshot.get("task_group_id"), 128, collapse=False),
                    _clean_text(snapshot.get("reason"), 64, collapse=False),
                    fetched_at,
                    total,
                    currency,
                    1 if ok else 0,
                    _clean_text(snapshot.get("failure_reason"), 256, collapse=False),
                    _format_dt(_now_utc()),
                )
            )

        def work(connection):
            inserted = 0
            for row in rows:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO balance_snapshots(
                        snapshot_id, account_id, balance_pool_id, task_group_id, reason,
                        fetched_at, total_balance, currency, ok,
                        failure_reason, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )
                inserted += cursor.rowcount
            return {
                "ok": True,
                "inserted": inserted,
                "ignored": len(rows) - inserted,
            }

        return self._in_write(work)

    def latest_ok_balance(
        self,
        account_id: str,
        at_or_before: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """返回账户最近一次成功余额快照的全部币种行（同一 fetched_at）。

        at_or_before 可限定最晚时间；失败快照绝不参与，供 stale 视图使用。
        """
        clean_id = _clean_text(account_id, 128, collapse=False)
        if not clean_id:
            raise ValueError("account_id required")
        bound = (
            _format_dt(_parse_datetime(at_or_before))
            if at_or_before is not None
            else None
        )

        def read(connection):
            if bound is None:
                rows = connection.execute(
                    """
                    SELECT * FROM balance_snapshots
                    WHERE account_id = ? AND ok = 1
                      AND fetched_at IS NOT NULL
                    ORDER BY fetched_at DESC, snapshot_id ASC
                    """,
                    (clean_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM balance_snapshots
                    WHERE account_id = ? AND ok = 1
                      AND fetched_at IS NOT NULL AND fetched_at <= ?
                    ORDER BY fetched_at DESC, snapshot_id ASC
                    """,
                    (clean_id, bound),
                ).fetchall()
            if not rows:
                return []
            latest = rows[0]["fetched_at"]
            return [dict(row) for row in rows if row["fetched_at"] == latest]

        return self._in_read(read)

    def update_task_attribution_quality(
        self, task_id: str, quality: str
    ) -> Dict[str, Any]:
        """幂等更新已结束任务的 attribution_quality；运行中任务拒绝。"""
        clean_task = _clean_text(task_id, 256, collapse=False)
        if not clean_task:
            raise ValueError("task_id required")
        clean_quality = _clean_text(quality, 32, collapse=False)
        if clean_quality not in ("exact", "estimate", "uncertain"):
            raise ValueError("invalid attribution_quality: %s" % quality)

        def work(connection):
            row = connection.execute(
                "SELECT status FROM tasks WHERE task_id = ?", (clean_task,)
            ).fetchone()
            if row is None:
                raise ValueError("unknown task for attribution quality")
            if row["status"] in ("running", "queued"):
                raise ValueError("running task cannot be updated")
            connection.execute(
                """
                UPDATE tasks SET attribution_quality = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (clean_quality, _format_dt(_now_utc()), clean_task),
            )
            return {
                "ok": True,
                "task_id": clean_task,
                "attribution_quality": clean_quality,
            }

        return self._in_write(work)

    # ------------------------------------------------------------- cleanup

    def database_size(self) -> int:
        return self._database_size()

    def _database_size(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(self.db_path + suffix)
            except OSError:
                pass
        return total

    def _has_active_tasks(self) -> bool:
        def read(connection):
            row = connection.execute(
                "SELECT 1 FROM tasks WHERE status IN ('running','queued') LIMIT 1"
            ).fetchone()
            return row is not None

        return self._in_read(read)

    def _delete_oldest_ended_requests(
        self, connection, batch_size: int
    ) -> List[str]:
        """按开始时间从旧到新删除已结束请求，返回被删 request_id 列表。"""
        rows = connection.execute(
            """
            SELECT r.request_id
            FROM requests r
            JOIN tasks t ON t.task_id = r.task_id
            WHERE t.status IN ('ended','cancelled')
            ORDER BY r.started_at IS NULL, r.started_at ASC, r.request_id ASC
            LIMIT ?
            """,
            (int(batch_size),),
        ).fetchall()
        ids = [row["request_id"] for row in rows]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        connection.execute(
            "DELETE FROM requests WHERE request_id IN (%s)" % placeholders, ids
        )
        return ids

    def _delete_old_balance_snapshots(
        self, connection, batch_size: int
    ) -> List[str]:
        """保留最近快照，从最旧开始删除，返回被删 snapshot_id 列表。"""
        cutoff = _format_dt(_now_utc() - _dt.timedelta(days=RECENT_SNAPSHOT_DAYS))
        rows = connection.execute(
            """
            SELECT snapshot_id FROM balance_snapshots
            WHERE fetched_at IS NOT NULL AND fetched_at < ?
            ORDER BY fetched_at ASC, snapshot_id ASC
            LIMIT ?
            """,
            (cutoff, int(batch_size)),
        ).fetchall()
        ids = [row["snapshot_id"] for row in rows]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        connection.execute(
            "DELETE FROM balance_snapshots WHERE snapshot_id IN (%s)" % placeholders,
            ids,
        )
        return ids

    def sweep(self, batch_size: int = CLEANUP_BATCH_SIZE) -> Dict[str, Any]:
        """90 天与 300 MB 双阈值清理；运行中任务绝不清理。"""
        report = {
            "ok": True,
            "retention_days": self.retention_days,
            "size_limit_bytes": self.size_limit_bytes,
            "database_size": self._database_size(),
            "deleted_requests_retention": 0,
            "deleted_tasks_retention": 0,
            "deleted_requests_size": 0,
            "deleted_snapshots_size": 0,
            "active_tasks": 0,
            "checkpointed": False,
            "vacuumed": False,
        }
        cutoff = _format_dt(_now_utc() - _dt.timedelta(days=self.retention_days))

        def retention_work(connection):
            # 1) 先删超过保留期的已结束请求明细。
            deleted_requests = connection.execute(
                """
                DELETE FROM requests WHERE request_id IN (
                    SELECT r.request_id
                    FROM requests r
                    JOIN tasks t ON t.task_id = r.task_id
                    WHERE t.status IN ('ended','cancelled')
                      AND r.started_at IS NOT NULL AND r.started_at < ?
                )
                """,
                (cutoff,),
            ).rowcount
            # 2) 再删孤立已结束任务（无剩余请求；运行中任务永不触碰）。
            deleted_tasks = connection.execute(
                """
                DELETE FROM tasks WHERE task_id IN (
                    SELECT t.task_id
                    FROM tasks t
                    WHERE t.status IN ('ended','cancelled')
                      AND t.ended_at IS NOT NULL AND t.ended_at < ?
                      AND NOT EXISTS (
                          SELECT 1 FROM requests r WHERE r.task_id = t.task_id
                      )
                )
                """,
                (cutoff,),
            ).rowcount
            return deleted_requests, deleted_tasks

        deleted_retention, deleted_tasks = self._in_write(retention_work)
        report["deleted_requests_retention"] = deleted_retention
        report["deleted_tasks_retention"] = deleted_tasks
        report["active_tasks"] = self._count_active_tasks()

        # 3) 超过大小阈值：从最旧已结束请求分批清理，保留任务汇总。
        while self._database_size() > self.size_limit_bytes:
            deleted = self._in_write(
                lambda connection: self._delete_oldest_ended_requests(
                    connection, batch_size
                )
            )
            if not deleted:
                break
            report["deleted_requests_size"] += len(deleted)

        # 4) 仍超限时删除旧余额快照，保留最近快照；任务永不删除。
        while self._database_size() > self.size_limit_bytes:
            deleted = self._in_write(
                lambda connection: self._delete_old_balance_snapshots(
                    connection, batch_size
                )
            )
            if not deleted:
                break
            report["deleted_snapshots_size"] += len(deleted)

        total_deletions = (
            report["deleted_requests_retention"]
            + report["deleted_tasks_retention"]
            + report["deleted_requests_size"]
            + report["deleted_snapshots_size"]
        )
        if total_deletions:
            with self.lock:
                with self._connection() as connection:
                    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            report["checkpointed"] = True
            # VACUUM 只在无任务运行时执行。
            if (
                not self._has_active_tasks()
                and self._database_size() > self.size_limit_bytes
            ):
                with self.lock:
                    with self._connection() as connection:
                        connection.execute("VACUUM")
                report["vacuumed"] = True
        report["database_size"] = self._database_size()
        return report

    def _count_active_tasks(self) -> int:
        def read(connection):
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE status IN ('running','queued')"
            ).fetchone()
            return int(row["n"])

        return self._in_read(read)

    # -------------------------------------------------------------- queries

    def status(self) -> Dict[str, Any]:
        def read(connection):
            counts = {}
            for table in REQUIRED_TABLES + ("ingested_events",):
                row = connection.execute(
                    "SELECT COUNT(*) AS n FROM %s" % table
                ).fetchone()
                counts[table] = int(row["n"])
            schema_row = connection.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations"
            ).fetchone()
            journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
            fk = connection.execute("PRAGMA foreign_keys").fetchone()[0]
            timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
            return {
                "ok": True,
                "db_path": self.db_path,
                "database_size_bytes": self._database_size(),
                "journal_mode": str(journal).lower(),
                "foreign_keys": int(fk),
                "busy_timeout_ms": int(timeout),
                "schema_version": int(schema_row["v"]),
                "retention_days": self.retention_days,
                "size_limit_bytes": self.size_limit_bytes,
                "counts": counts,
                "active_tasks": int(
                    connection.execute(
                        "SELECT COUNT(*) AS n FROM tasks "
                        "WHERE status IN ('running','queued')"
                    ).fetchone()["n"]
                ),
            }

        return self._in_read(read)

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        def read(connection):
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return _row_to_dict(row)

        return self._in_read(read)

    def reclaim_orphaned_tasks(
        self, grace_seconds: int = ORPHAN_TASK_GRACE_SECONDS
    ) -> List[str]:
        """将长时间无活动（updated_at 早于阈值）的 running/queued 任务标记为
        ended（exit_status='orphaned'）。来源进程崩溃/被强杀导致 tasks/end 未
        上报时，靠它兜底回收，避免任务永久卡在 running。返回被回收的 task_id。
        """
        cutoff = _format_dt(
            _now_utc() - _dt.timedelta(seconds=grace_seconds)
        )

        def work(connection):
            rows = connection.execute(
                "SELECT task_id FROM tasks "
                "WHERE status IN ('running','queued') AND updated_at < ?",
                (cutoff,),
            ).fetchall()
            now_iso = _format_dt(_now_utc())
            reclaimed = []
            for row in rows:
                task_id = row["task_id"]
                connection.execute(
                    "UPDATE tasks SET status = 'ended', ended_at = ?, "
                    "exit_status = 'orphaned', "
                    "result = 'orphaned: no activity for %d seconds', "
                    "updated_at = ? WHERE task_id = ?"
                    % grace_seconds,
                    (now_iso, now_iso, task_id),
                )
                reclaimed.append(task_id)
            return reclaimed

        return self._in_write(work)

    def list_tasks(
        self,
        source_id: Optional[str] = None,
        account_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 1000,
        offset: int = 0,
        day_start: Any = None,
        day_end: Any = None,
    ) -> List[Dict[str, Any]]:
        """按白名单过滤查询任务；支持单日 UTC 半开区间与分页。

        ``day_start``/``day_end`` 为可选 UTC 时刻；任务归属日按
        ``COALESCE(ended_at, started_at, updated_at, created_at)`` 计算，
        区间为 [day_start, day_end)。``status`` 接受单个状态、逗号分隔列表
        或序列；不带任何过滤时与旧调用完全兼容。
        """
        statuses = _normalize_status_filter(status)
        clause, params = _task_filter_sql(
            source_id, account_id, statuses, day_start, day_end
        )
        params.append(int(limit))
        params.append(max(0, int(offset)))

        def read(connection):
            rows = connection.execute(
                "SELECT * FROM tasks%s "
                "ORDER BY COALESCE(ended_at, started_at, updated_at, "
                "created_at) DESC, task_id ASC LIMIT ? OFFSET ?" % clause,
                params,
            ).fetchall()
            return _rows_to_dicts(rows)

        return self._in_read(read)

    def count_tasks(
        self,
        source_id: Optional[str] = None,
        account_id: Optional[str] = None,
        status: Optional[str] = None,
        day_start: Any = None,
        day_end: Any = None,
    ) -> int:
        """与 list_tasks 同过滤条件的准确总数（单日计数不会跨日）。"""
        statuses = _normalize_status_filter(status)
        clause, params = _task_filter_sql(
            source_id, account_id, statuses, day_start, day_end
        )

        def read(connection):
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM tasks%s" % clause, params
            ).fetchone()
            return int(row["n"])

        return self._in_read(read)

    def list_requests(
        self,
        task_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 1000,
    ) -> List[Dict[str, Any]]:
        where, params = [], []
        if task_id is not None:
            where.append("task_id = ?")
            params.append(task_id)
        if status is not None:
            where.append("status = ?")
            params.append(status)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        params.append(int(limit))

        def read(connection):
            rows = connection.execute(
                "SELECT * FROM requests%s "
                "ORDER BY COALESCE(started_at, created_at) DESC, request_id ASC "
                "LIMIT ?" % clause,
                params,
            ).fetchall()
            return _rows_to_dicts(rows)

        return self._in_read(read)

    def list_sources(self) -> List[Dict[str, Any]]:
        def read(connection):
            rows = connection.execute(
                "SELECT * FROM sources ORDER BY source_id ASC"
            ).fetchall()
            return _rows_to_dicts(rows)

        return self._in_read(read)

    def list_accounts(self) -> List[Dict[str, Any]]:
        def read(connection):
            rows = connection.execute(
                "SELECT * FROM accounts ORDER BY account_id ASC"
            ).fetchall()
            return _rows_to_dicts(rows)

        return self._in_read(read)

    def list_balance_snapshots(
        self,
        account_id: Optional[str] = None,
        balance_pool_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        where, params = [], []
        if account_id is not None:
            where.append("account_id = ?")
            params.append(account_id)
        if balance_pool_id is not None:
            where.append("balance_pool_id = ?")
            params.append(balance_pool_id)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        params.append(int(limit))

        def read(connection):
            rows = connection.execute(
                "SELECT * FROM balance_snapshots%s "
                "ORDER BY COALESCE(fetched_at, created_at) DESC, snapshot_id ASC "
                "LIMIT ?" % clause,
                params,
            ).fetchall()
            return _rows_to_dicts(rows)

        return self._in_read(read)

    def latest_ok_balance_pool(
        self,
        balance_pool_id: str,
        at_or_before: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """返回共享池最近一次成功余额快照，按币种去重（每币种一行）。

        池内每个成员账户在同一 fetched_at 写有相同的行，这里按币种去重，
        避免同一余额被重复计入结算/展示。
        """
        clean_id = _clean_text(balance_pool_id, 128, collapse=False)
        if not clean_id:
            raise ValueError("balance_pool_id required")
        bound = (
            _format_dt(_parse_datetime(at_or_before))
            if at_or_before is not None
            else None
        )

        def read(connection):
            if bound is None:
                rows = connection.execute(
                    """
                    SELECT * FROM balance_snapshots
                    WHERE balance_pool_id = ? AND ok = 1
                      AND fetched_at IS NOT NULL
                    ORDER BY fetched_at DESC, currency ASC, snapshot_id ASC
                    """,
                    (clean_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM balance_snapshots
                    WHERE balance_pool_id = ? AND ok = 1
                      AND fetched_at IS NOT NULL AND fetched_at <= ?
                    ORDER BY fetched_at DESC, currency ASC, snapshot_id ASC
                    """,
                    (clean_id, bound),
                ).fetchall()
            if not rows:
                return []
            latest = rows[0]["fetched_at"]
            seen_currencies: Set[str] = set()
            result: List[Dict[str, Any]] = []
            for row in rows:
                if row["fetched_at"] != latest:
                    break
                if row["currency"] in seen_currencies:
                    continue
                seen_currencies.add(row["currency"])
                result.append(dict(row))
            return result

        return self._in_read(read)

    def list_cost_results(
        self, task_id: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        where, params = [], []
        if task_id is not None:
            where.append("task_id = ?")
            params.append(task_id)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        params.append(int(limit))

        def read(connection):
            rows = connection.execute(
                "SELECT * FROM cost_results%s "
                "ORDER BY calculated_at DESC, id ASC LIMIT ?" % clause,
                params,
            ).fetchall()
            return _rows_to_dicts(rows)

        return self._in_read(read)


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _now_iso_ago(days: int) -> str:
    return _format_dt(_now_utc() - _dt.timedelta(days=days))


def _test_schema(tmp: str) -> None:
    db = os.path.join(tmp, "schema", "monitor.sqlite3")
    store = UnifiedStore(db, sweep_on_open=False)

    def read(connection):
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for required in REQUIRED_TABLES:
            _check(required in tables, "missing table: %s" % required)
        _check("ingested_events" in tables, "missing idempotency table")
        _check(
            connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal",
            "journal_mode is not WAL",
        )
        _check(
            connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1,
            "foreign_keys is not enabled",
        )
        _check(
            connection.execute("PRAGMA busy_timeout").fetchone()[0] > 0,
            "busy_timeout is not set",
        )
        for table, columns in REQUIRED_COLUMNS.items():
            present = {
                row[1] for row in connection.execute("PRAGMA table_info(%s)" % table)
            }
            for column in columns:
                _check(column in present, "missing column %s.%s" % (table, column))
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        for index in (
            "idx_tasks_status_started",
            "idx_tasks_source",
            "idx_tasks_account",
            "idx_tasks_external",
            "idx_requests_task",
            "idx_requests_external",
            "uq_cost_task_method",
        ):
            _check(index in indexes, "missing index: %s" % index)

    store._in_read(read)
    status = store.status()
    _check(status["journal_mode"] == "wal", "status journal_mode mismatch")
    _check(status["foreign_keys"] == 1, "status foreign_keys mismatch")
    _check(status["schema_version"] == 3, "schema version mismatch")


def _test_lifecycle(tmp: str) -> None:
    db = os.path.join(tmp, "lifecycle", "monitor.sqlite3")
    store = UnifiedStore(db, sweep_on_open=False)
    store.ensure_account("codex-deepseek", provider="deepseek")
    store.source_heartbeat(
        {
            "event_id": "h-1",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(0),
            "kind": "codex-worker",
            "display_name": "Codex Worker",
            "health": "ok",
        }
    )
    store.task_start(
        {
            "event_id": "ts-1",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(0),
            "external_task_id": "run-1",
            "account_id": "codex-deepseek",
            "display_task": "  生成文档\n第二行  ",
            "model": "deepseek-v4-flash",
            "reasoning": "max",
        }
    )
    store.request_start(
        {
            "event_id": "rs-1",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(0),
            "external_task_id": "run-1",
            "external_request_id": "req-1",
            "model": "deepseek-v4-flash",
        }
    )
    store.request_end(
        {
            "event_id": "re-1",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(0),
            "external_task_id": "run-1",
            "external_request_id": "req-1",
            "status": "ended",
            "input_tokens": 100,
            "output_tokens": 50,
            "cached_tokens": 10,
            "upstream_cost": 0.01,
            "currency": "CNY",
        }
    )
    store.task_end(
        {
            "event_id": "te-1",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(0),
            "external_task_id": "run-1",
            "ended_at": _now_iso_ago(0),
            "exit_status": "ok",
            "exit_code": 0,
            "result": "任务完成",
            "attribution_quality": "uncertain",
        }
    )
    tasks = store.list_tasks()
    _check(len(tasks) == 1, "expected one task")
    task = tasks[0]
    _check(task["status"] == "ended", "task should be ended")
    _check(task["display_task"] == "生成文档 第二行", "display_task not cleaned")
    _check(task["model"] == "deepseek-v4-flash", "model mismatch")
    _check(task["attribution_quality"] == "uncertain", "attribution mismatch")
    requests = store.list_requests(task_id=task["task_id"])
    _check(len(requests) == 1, "expected one request")
    request = requests[0]
    _check(request["input_tokens"] == 100, "input_tokens mismatch")
    _check(request["output_tokens"] == 50, "output_tokens mismatch")
    _check(request["cached_tokens"] == 10, "cached_tokens mismatch")
    _check(abs(request["upstream_cost"] - 0.01) < 1e-9, "cost mismatch")
    _check(request["currency"] == "CNY", "currency mismatch")
    _check(request["status"] == "ended", "request status mismatch")
    _check(store.list_sources()[0]["source_id"] == "codex-worker", "source missing")
    _check(store.list_accounts()[0]["account_id"] == "codex-deepseek", "account missing")


def _test_event_idempotency(tmp: str) -> None:
    db = os.path.join(tmp, "idem", "monitor.sqlite3")
    store = UnifiedStore(db, sweep_on_open=False)
    start_event = {
        "event_id": "ts-dup",
        "event_type": "tasks/start",
        "source_id": "codex-worker",
        "occurred_at": _now_iso_ago(0),
        "external_task_id": "run-dup",
        "display_task": "重复开始",
    }
    first = store.apply_event(dict(start_event))
    second = store.apply_event(dict(start_event))
    _check(first["ok"] and not first["duplicate"], "first start should ingest")
    _check(second["ok"] and second["duplicate"], "duplicate start must be idempotent")
    _check(len(store.list_tasks()) == 1, "duplicate start created a second task")
    store.request_start(
        {
            "event_id": "rs-dup",
            "source_id": "codex-worker",
            "external_task_id": "run-dup",
            "external_request_id": "req-dup",
        }
    )
    end_request = {
        "event_id": "re-dup",
        "event_type": "requests/end",
        "source_id": "codex-worker",
        "external_task_id": "run-dup",
        "external_request_id": "req-dup",
        "input_tokens": 7,
    }
    store.apply_event(dict(end_request))
    duplicate_end = store.apply_event(dict(end_request))
    _check(duplicate_end["duplicate"], "duplicate request end must be idempotent")
    requests = store.list_requests()
    _check(len(requests) == 1 and requests[0]["input_tokens"] == 7, "request mutated")
    task_end = {
        "event_id": "te-dup",
        "event_type": "tasks/end",
        "source_id": "codex-worker",
        "external_task_id": "run-dup",
        "ended_at": _now_iso_ago(0),
        "exit_status": "ok",
    }
    store.apply_event(dict(task_end))
    second_end = store.apply_event(dict(task_end))
    _check(second_end["duplicate"], "duplicate task end must be idempotent")
    # 来源复用同一 external_task_id 重新开始（新 event_id）允许任务生命周期重开。
    restart = store.task_start(
        {
            "event_id": "ts-restart",
            "source_id": "codex-worker",
            "external_task_id": "run-dup",
            "display_task": "重新开始",
        }
    )
    _check(not restart["duplicate"], "restart should not be duplicate")
    task = store.get_task(restart["task_id"])
    _check(task["status"] == "running", "restart should set running")


def _test_legacy_import(tmp: str) -> None:
    db = os.path.join(tmp, "import", "monitor.sqlite3")
    store = UnifiedStore(db, sweep_on_open=False)
    state_path = os.path.join(tmp, "import", "state.json")
    fixture = {
        "schema_version": 1,
        "updated_at": "2026-08-08T10:00:00+08:00",
        "tasks": {
            "run-old": {
                "status": "ended",
                "started_at": "2026-01-01T01:00:00+08:00",
                "ended_at": "2026-01-01T02:00:00+08:00",
                "model": "deepseek-v4-flash",
                "reasoning": "max",
                "task_summary": "内部 brief",
                "display_task": "中文说明",
                "thread_id": "thr-1",
                "thread_title": "旧对话标题",
                "exit_status": "ok",
                "exit_code": 0,
                "prompt": "应该被忽略的秘密提示词",
                "api_key": "sk-import-secret",
            },
            "run-running": {
                "status": "running",
                "started_at": "2026-08-08T09:00:00+08:00",
                "model": "deepseek-v4-flash",
                "display_task": "正在跑",
                "thread_id": "thr-2",
            },
            "run-junk": "not a dict",
        },
        "balance_records": {
            "run-old": {
                "start": {
                    "ok": True,
                    "reason": None,
                    "payload": {
                        "is_available": True,
                        "fetched_at": "2026-01-01T01:00:00+08:00",
                        "balances": [
                            {
                                "currency": "CNY",
                                "total_balance": "100.5",
                                "granted_balance": "0",
                                "topped_up_balance": "100.5",
                            }
                        ],
                    },
                },
                "end": {
                    "ok": True,
                    "reason": None,
                    "payload": {
                        "is_available": True,
                        "fetched_at": "2026-01-01T02:00:00+08:00",
                        "balances": [
                            {
                                "currency": "CNY",
                                "total_balance": "99.5",
                                "granted_balance": "0",
                                "topped_up_balance": "99.5",
                            }
                        ],
                    },
                },
            },
            "run-running": {
                "start": {
                    "ok": True,
                    "reason": None,
                    "payload": {
                        "fetched_at": "2026-08-08T09:00:00+08:00",
                        "balances": [
                            {
                                "currency": "CNY",
                                "total_balance": "99.5",
                                "granted_balance": "0",
                                "topped_up_balance": "99.5",
                            }
                        ],
                    },
                }
            },
        },
    }
    with open(state_path, "w", encoding="utf-8") as handle:
        json.dump(fixture, handle, ensure_ascii=False, indent=2)
    before_bytes = open(state_path, "rb").read()
    before_mtime = os.stat(state_path).st_mtime_ns
    result = store.import_legacy_state(state_path)
    _check(result["ok"] and result["imported"], "first import should import")
    _check(result["tasks"] == 2, "expected 2 imported tasks")
    _check(result["balance_snapshots"] == 3, "expected 3 imported snapshots")
    tasks = {task["external_task_id"]: task for task in store.list_tasks()}
    _check(set(tasks) == {"run-old", "run-running"}, "imported task ids mismatch")
    _check(tasks["run-old"]["status"] == "ended", "old task status mismatch")
    _check(tasks["run-running"]["status"] == "running", "running task status mismatch")
    _check(tasks["run-old"]["display_task"] == "中文说明", "display_task import mismatch")
    _check(
        tasks["run-old"]["session_id"] == "thr-1", "thread_id import mismatch"
    )
    # 幂等：第二次导入跳过，数据不变。
    again = store.import_legacy_state(state_path)
    _check(again["skipped"] is True, "second import should be skipped")
    _check(
        len(store.list_tasks()) == 2 and len(store.list_balance_snapshots()) == 3,
        "second import changed data",
    )
    # 只读：原文件字节与 mtime 完全不变，未改名未删除。
    after_bytes = open(state_path, "rb").read()
    after_mtime = os.stat(state_path).st_mtime_ns
    _check(before_bytes == after_bytes, "state.json content changed")
    _check(before_mtime == after_mtime, "state.json mtime changed")
    versions = [row["version"] for row in store.schema_migrations()]
    _check(2 in versions, "legacy import marker missing")
    snapshots = store.list_balance_snapshots()
    _check(
        all(snapshot["account_id"] == "codex-deepseek" for snapshot in snapshots),
        "snapshot account mismatch",
    )
    total_by_reason = {}
    for snapshot in snapshots:
        total_by_reason.setdefault(snapshot["reason"], []).append(snapshot["total_balance"])
    _check(
        "legacy_import_start" in total_by_reason
        and "legacy_import_end" in total_by_reason,
        "missing legacy snapshot reasons",
    )
    # 隐私：敏感字段永不入库。
    _assert_db_clean(store, ("sk-import-secret", "应该被忽略的秘密提示词"))


def _assert_db_clean(store: UnifiedStore, secrets: Tuple[str, ...]) -> None:
    def read(connection):
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in tables:
            columns = [
                row[1] for row in connection.execute("PRAGMA table_info(%s)" % table)
            ]
            for column in columns:
                if column.lower() in ("prompt", "response", "api_key", "authorization"):
                    raise AssertionError("sensitive column exists: %s.%s" % (table, column))
                rows = connection.execute(
                    "SELECT %s FROM %s" % (column, table)
                ).fetchall()
                for row in rows:
                    value = row[0]
                    if value is None:
                        continue
                    text = str(value)
                    for secret in secrets:
                        if secret in text:
                            raise AssertionError(
                                "secret leaked into %s.%s" % (table, column)
                            )

    store._in_read(read)


def _test_privacy(tmp: str) -> None:
    db = os.path.join(tmp, "privacy", "monitor.sqlite3")
    store = UnifiedStore(db, sweep_on_open=False)
    secret = "sk-live-secret-999"
    for bad in (
        {
            "event_id": "bad-1",
            "source_id": "codex-worker",
            "external_task_id": "t-1",
            "prompt": secret,
        },
        {
            "event_id": "bad-2",
            "source_id": "codex-worker",
            "external_task_id": "t-2",
            "response": secret,
        },
        {
            "event_id": "bad-3",
            "source_id": "codex-worker",
            "external_task_id": "t-3",
            "api_key": secret,
        },
        {
            "event_id": "bad-4",
            "source_id": "codex-worker",
            "external_task_id": "t-4",
            "messages": [{"role": "user", "content": secret}],
        },
    ):
        try:
            store.task_start(bad)
            raise AssertionError("sensitive event was not rejected")
        except ValueError:
            pass
    _check(len(store.list_tasks()) == 0, "rejected events left data behind")
    store.task_start(
        {
            "event_id": "clean-1",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(0),
            "external_task_id": "clean",
            "display_task": "开始\x00\x1b任务\n" + ("很长" * 200) + secret,
        }
    )
    task = store.list_tasks()[0]
    _check(len(task["display_task"]) <= 300, "display_task not truncated")
    _check(
        "\x00" not in task["display_task"]
        and "\x1b" not in task["display_task"]
        and "\n" not in task["display_task"],
        "control characters survived cleaning",
    )
    _check(secret not in task["display_task"], "secret survived truncation")
    _assert_db_clean(store, (secret,))


def _test_retention_90d(tmp: str) -> None:
    db = os.path.join(tmp, "retention", "monitor.sqlite3")
    store = UnifiedStore(
        db, retention_days=90, size_limit_bytes=300 * 1024 * 1024, sweep_on_open=False
    )
    store.ensure_source("codex-worker", kind="codex-worker")

    def ended_task(event_id, external_id, age_days):
        store.task_start(
            {
                "event_id": event_id + "-s",
                "source_id": "codex-worker",
                "occurred_at": _now_iso_ago(age_days + 1),
                "external_task_id": external_id,
                "display_task": external_id,
            }
        )
        store.request_start(
            {
                "event_id": event_id + "-rs",
                "source_id": "codex-worker",
                "occurred_at": _now_iso_ago(age_days + 1),
                "external_task_id": external_id,
                "external_request_id": external_id + "-req",
            }
        )
        store.request_end(
            {
                "event_id": event_id + "-re",
                "source_id": "codex-worker",
                "external_task_id": external_id,
                "external_request_id": external_id + "-req",
                "input_tokens": 1,
            }
        )
        store.task_end(
            {
                "event_id": event_id + "-e",
                "source_id": "codex-worker",
                "external_task_id": external_id,
                "ended_at": _now_iso_ago(age_days),
            }
        )

    ended_task("t-old", "old", age_days=100)
    ended_task("t-recent", "recent", age_days=5)
    store.task_start(
        {
            "event_id": "t-run-s",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(0),
            "external_task_id": "running",
            "display_task": "运行中",
        }
    )
    store.request_start(
        {
            "event_id": "t-run-rs",
            "source_id": "codex-worker",
            "external_task_id": "running",
            "external_request_id": "running-req",
        }
    )
    report = store.sweep()
    _check(report["deleted_requests_retention"] == 1, "old request should be deleted")
    _check(report["deleted_tasks_retention"] == 1, "orphan old task should be deleted")
    remaining = {task["external_task_id"] for task in store.list_tasks()}
    _check(remaining == {"recent", "running"}, "wrong tasks remain after 90d sweep")
    requests = store.list_requests()
    remaining_requests = {request["external_request_id"] for request in requests}
    _check(
        remaining_requests == {"recent-req", "running-req"},
        "running/recent request protection failed",
    )


def _test_size_limit(tmp: str) -> None:
    db = os.path.join(tmp, "size", "monitor.sqlite3")
    store = UnifiedStore(
        db,
        retention_days=90,
        size_limit_bytes=4096,
        sweep_on_open=False,
    )
    store.ensure_source("codex-worker", kind="codex-worker")
    store.ensure_account("codex-deepseek", provider="deepseek")
    # 小型夹具：两个已结束任务 + 一个运行中任务，时间都在保留期内。
    for external_id, age_days in (("older", 2), ("newer", 1)):
        store.task_start(
            {
                "event_id": "sz-%s-s" % external_id,
                "source_id": "codex-worker",
                "occurred_at": _now_iso_ago(age_days),
                "external_task_id": external_id,
                "display_task": external_id,
                "account_id": "codex-deepseek",
            }
        )
        store.request_start(
            {
                "event_id": "sz-%s-rs" % external_id,
                "source_id": "codex-worker",
                "occurred_at": _now_iso_ago(age_days),
                "external_task_id": external_id,
                "external_request_id": external_id + "-req",
            }
        )
        store.request_end(
            {
                "event_id": "sz-%s-re" % external_id,
                "source_id": "codex-worker",
                "external_task_id": external_id,
                "external_request_id": external_id + "-req",
                "input_tokens": 5,
            }
        )
        store.task_end(
            {
                "event_id": "sz-%s-e" % external_id,
                "source_id": "codex-worker",
                "external_task_id": external_id,
                "ended_at": _now_iso_ago(age_days - 0.5),
            }
        )
    store.task_start(
        {
            "event_id": "sz-run-s",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(0),
            "external_task_id": "running",
            "display_task": "运行中",
            "account_id": "codex-deepseek",
        }
    )
    store.request_start(
        {
            "event_id": "sz-run-rs",
            "source_id": "codex-worker",
            "external_task_id": "running",
            "external_request_id": "running-req",
        }
    )
    # 旧/新余额快照：验证“保留最近快照”。
    now_iso = _format_dt(_now_utc())
    old_snapshot = (
        "snap-old",
        "codex-deepseek",
        "group-old",
        "manual",
        _now_iso_ago(100),
        50.0,
        "CNY",
        1,
        None,
        now_iso,
    )
    recent_snapshot = (
        "snap-recent",
        "codex-deepseek",
        "group-recent",
        "manual",
        _now_iso_ago(1),
        49.0,
        "CNY",
        1,
        None,
        now_iso,
    )
    for snapshot in (old_snapshot, recent_snapshot):
        store._in_write(
            lambda connection, s=snapshot: connection.execute(
                """
                INSERT INTO balance_snapshots(
                    snapshot_id, account_id, task_group_id, reason, fetched_at,
                    total_balance, currency, ok, failure_reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                s,
            )
        )
    # 逐批删除必须从最旧开始。
    first_batch = store._in_write(
        lambda connection: store._delete_oldest_ended_requests(connection, 1)
    )
    _check(first_batch == ["codex-worker:older-req"], "oldest-first ordering broken")
    before_tasks = {task["external_task_id"] for task in store.list_tasks()}
    _check(before_tasks == {"older", "newer", "running"}, "fixture tasks missing")
    report = store.sweep()
    _check(report["deleted_requests_size"] > 0, "size cleanup deleted nothing")
    after_tasks = {task["external_task_id"] for task in store.list_tasks()}
    _check(after_tasks == before_tasks, "size cleanup deleted task summaries")
    running = store.get_task(
        "codex-worker:running"
    )
    _check(running is not None and running["status"] == "running", "running task gone")
    running_requests = store.list_requests(task_id="codex-worker:running")
    _check(
        len(running_requests) == 1
        and running_requests[0]["external_request_id"] == "running-req",
        "running task request deleted by size cleanup",
    )
    snapshots = {
        snapshot["snapshot_id"]: snapshot
        for snapshot in store.list_balance_snapshots()
    }
    _check("snap-recent" in snapshots, "recent snapshot not preserved")
    _check("snap-old" not in snapshots, "old snapshot not pruned")
    _check(report["vacuumed"] is False, "VACUUM ran while a task was running")
    _check(
        store.database_size() < 1024 * 1024,
        "size test fixture grew beyond 1 MB",
    )


def _test_running_protection(tmp: str) -> None:
    db = os.path.join(tmp, "protect", "monitor.sqlite3")
    store = UnifiedStore(
        db,
        retention_days=90,
        size_limit_bytes=1,
        sweep_on_open=False,
    )
    store.task_start(
        {
            "event_id": "protect-s",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(200),
            "external_task_id": "ancient-running",
            "display_task": "古老运行中",
        }
    )
    store.request_start(
        {
            "event_id": "protect-rs",
            "source_id": "codex-worker",
            "occurred_at": _now_iso_ago(200),
            "external_task_id": "ancient-running",
            "external_request_id": "ancient-req",
        }
    )
    report = store.sweep()
    tasks = store.list_tasks()
    _check(len(tasks) == 1 and tasks[0]["status"] == "running", "running task deleted")
    requests = store.list_requests()
    _check(len(requests) == 1, "running task request deleted")
    _check(report["deleted_requests_retention"] == 0, "running request touched")
    _check(report["deleted_tasks_retention"] == 0, "running task touched")


def _test_pool_migration(tmp: str) -> None:
    db = os.path.join(tmp, "pool-migrate", "monitor.sqlite3")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    connection = sqlite3.connect(db)
    connection.execute(
        """
        CREATE TABLE accounts (
            account_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            display_name TEXT,
            keychain_service TEXT,
            keychain_account TEXT,
            currency TEXT,
            low_balance_threshold REAL,
            enabled INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE balance_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            account_id TEXT,
            task_group_id TEXT,
            reason TEXT,
            fetched_at TEXT,
            total_balance REAL,
            currency TEXT,
            ok INTEGER NOT NULL,
            failure_reason TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        "INSERT INTO accounts(account_id, provider, enabled) "
        "VALUES ('codex-deepseek', 'deepseek', 1)"
    )
    connection.execute(
        """
        INSERT INTO balance_snapshots(
            snapshot_id, account_id, task_group_id, reason, fetched_at,
            total_balance, currency, ok, failure_reason, created_at)
        VALUES ('old-snap', 'codex-deepseek', NULL, 'legacy', '2026-08-07T00:00:00+00:00',
                42.0, 'CNY', 1, NULL, '2026-08-07T00:00:00+00:00')
        """
    )
    connection.commit()
    connection.close()

    store = UnifiedStore(db, sweep_on_open=False)
    account_columns = {
        row[1]
        for row in store._in_read(
            lambda c: c.execute("PRAGMA table_info(accounts)").fetchall()
        )
    }
    snapshot_columns = {
        row[1]
        for row in store._in_read(
            lambda c: c.execute("PRAGMA table_info(balance_snapshots)").fetchall()
        )
    }
    _check("balance_pool_id" in account_columns, "accounts pool column missing")
    _check(
        "balance_pool_id" in snapshot_columns,
        "balance_snapshots pool column missing",
    )
    rows = store.latest_ok_balance("codex-deepseek")
    _check(
        len(rows) == 1
        and abs(rows[0]["total_balance"] - 42.0) < 1e-9,
        "old history was lost by migration",
    )
    _check(rows[0]["balance_pool_id"] is None, "old row pool id must stay NULL")
    versions = [row["version"] for row in store.schema_migrations()]
    _check(3 in versions, "balance pool migration marker missing")

    # 幂等：再次打开同一库不报错、不重复迁移、历史仍保留。
    store2 = UnifiedStore(db, sweep_on_open=False)
    rows2 = store2.latest_ok_balance("codex-deepseek")
    _check(len(rows2) == 1, "reopen lost history")
    versions2 = [row["version"] for row in store2.schema_migrations()]
    _check(versions2.count(3) == 1, "migration marker duplicated")


def _test_pool_snapshots(tmp: str) -> None:
    db = os.path.join(tmp, "pool-snap", "monitor.sqlite3")
    store = UnifiedStore(db, sweep_on_open=False)
    store.ensure_account(
        "codex-deepseek",
        balance_pool_id="deepseek-main",
        provider="deepseek",
        keychain_service="whale-monitor-balance",
        keychain_account="deepseek-main",
        currency="CNY",
    )
    store.ensure_account(
        "hermes-deepseek",
        balance_pool_id="deepseek-main",
        provider="deepseek",
        keychain_service="whale-monitor-balance",
        keychain_account="deepseek-main",
        currency="CNY",
    )
    store.ensure_account(
        "other-account",
        provider="deepseek",
        keychain_service="other-svc",
        keychain_account="other-user",
        currency="CNY",
    )
    now_iso = "2026-08-08T10:00:00+00:00"
    rows = []
    for member in ("codex-deepseek", "hermes-deepseek"):
        rows.append(
            {
                "snapshot_id": "pool:%s:%s:manual" % ("deepseek-main", member),
                "account_id": member,
                "balance_pool_id": "deepseek-main",
                "task_group_id": None,
                "reason": "manual",
                "fetched_at": now_iso,
                "total_balance": 88.0,
                "currency": "CNY",
                "ok": True,
                "failure_reason": None,
            }
        )
    recorded = store.record_balance_snapshots(rows)
    _check(recorded["inserted"] == 2, "pool rows not recorded")
    pool_rows = store.latest_ok_balance_pool("deepseek-main")
    _check(
        len(pool_rows) == 1
        and abs(pool_rows[0]["total_balance"] - 88.0) < 1e-9,
        "pool dedup failed (duplicate balance rows)",
    )
    per_account = store.latest_ok_balance("codex-deepseek")
    _check(len(per_account) == 1, "per-account view missing")
    _check(
        per_account[0]["balance_pool_id"] == "deepseek-main",
        "account row lost pool id",
    )
    _check(
        store.latest_ok_balance_pool("other-account") == [],
        "non-pool account leaked into pool lookup",
    )
    store.record_balance_snapshots(
        [
            {
                "snapshot_id": "other:manual",
                "account_id": "other-account",
                "balance_pool_id": None,
                "task_group_id": None,
                "reason": "manual",
                "fetched_at": now_iso,
                "total_balance": 50.0,
                "currency": "CNY",
                "ok": True,
                "failure_reason": None,
            }
        ]
    )
    _check(
        store.latest_ok_balance_pool("deepseek-main")[0]["total_balance"] == 88.0,
        "other pool polluted shared pool",
    )
    listed = store.list_balance_snapshots(balance_pool_id="deepseek-main")
    _check(len(listed) == 2, "pool snapshot listing mismatch")


def _test_day_bounded_queries(tmp: str) -> None:
    db = os.path.join(tmp, "day", "monitor.sqlite3")
    store = UnifiedStore(db, sweep_on_open=False)

    def start(task_id: str, source_id: str, account_id: str, started_at: str) -> None:
        store.task_start(
            {
                "event_id": "day-s-%s" % task_id,
                "event_type": "tasks/start",
                "source_id": source_id,
                "account_id": account_id,
                "external_task_id": "run-%s" % task_id,
                "occurred_at": started_at,
            }
        )

    def end(task_id: str, source_id: str, ended_at: str) -> None:
        store.task_end(
            {
                "event_id": "day-e-%s" % task_id,
                "event_type": "tasks/end",
                "source_id": source_id,
                "external_task_id": "run-%s" % task_id,
                "occurred_at": ended_at,
                "ended_at": ended_at,
                "exit_status": "ok",
            }
        )

    # 北京时区（tz_offset=-480，UTC+8）本地日 2026-08-08 = [08-07T16:00Z,
    # 08-08T16:00Z)。before 落在本地 08-07 23:59，after 落在 08-09 00:05。
    start("before", "codex-worker", "codex-deepseek", "2026-08-07T15:50:00+00:00")
    end("before", "codex-worker", "2026-08-07T15:59:00+00:00")
    start("first", "codex-worker", "codex-deepseek", "2026-08-07T15:55:00+00:00")
    end("first", "codex-worker", "2026-08-07T16:05:00+00:00")
    start("last", "hermes", "hermes-codex", "2026-08-08T15:50:00+00:00")
    end("last", "hermes", "2026-08-08T15:59:00+00:00")
    start("after", "codex-worker", "codex-deepseek", "2026-08-08T16:00:00+00:00")
    end("after", "codex-worker", "2026-08-08T16:05:00+00:00")
    # 无 ended_at 的旧任务：按 started_at 回退归属本日。
    start("noend", "codex-worker", "codex-deepseek", "2026-08-08T02:00:00+00:00")

    # 直接插入仅 updated_at/created_at 的最老记录，验证时间字段回退。
    store._in_write(
        lambda conn: conn.execute(
            "INSERT INTO tasks(task_id, source_id, account_id, external_task_id, "
            "display_task, model, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "task-manual",
                "codex-worker",
                "codex-deepseek",
                "run-manual",
                "仅 updated_at",
                "deepseek-v4-flash",
                "ended",
                "2026-08-08T04:00:00+00:00",
                "2026-08-08T04:00:00+00:00",
            ),
        )
    )

    start_bound, end_bound = local_day_bounds("2026-08-08", -480)
    _check(
        start_bound.isoformat() == "2026-08-07T16:00:00+00:00",
        "beijing day start mismatch",
    )
    _check(
        end_bound.isoformat() == "2026-08-08T16:00:00+00:00",
        "beijing day end mismatch",
    )

    day_rows = store.list_tasks(day_start=start_bound, day_end=end_bound)
    day_names = {row["external_task_id"] for row in day_rows}
    _check(
        day_names == {"run-first", "run-last", "run-noend", "run-manual"},
        "day list must not cross into neighbors",
    )
    _check(
        store.count_tasks(day_start=start_bound, day_end=end_bound) == 4,
        "day count must be exact",
    )
    _check(
        "run-before" not in day_names and "run-after" not in day_names,
        "adjacent-day tasks leaked",
    )

    # 来源 + 账户 + 状态 + 日期组合过滤。
    combined = store.list_tasks(
        source_id="codex-worker",
        account_id="codex-deepseek",
        status="ended,cancelled",
        day_start=start_bound,
        day_end=end_bound,
    )
    _check(
        {row["external_task_id"] for row in combined}
        == {"run-first", "run-manual"},
        "combined source/account/status/date filters mismatch",
    )
    _check(
        store.count_tasks(
            source_id="codex-worker",
            account_id="codex-deepseek",
            status="ended,cancelled",
            day_start=start_bound,
            day_end=end_bound,
        )
        == 2,
        "combined count mismatch",
    )

    # 不带日期参数兼容旧调用。
    _check(len(store.list_tasks()) == 6, "no-date call must return all tasks")

    # 同日分页不跨日：分页并集与整日集合一致，越界页明确为空。
    paged_names = set()
    offset = 0
    while True:
        page = store.list_tasks(
            limit=2,
            offset=offset,
            day_start=start_bound,
            day_end=end_bound,
        )
        if not page:
            break
        paged_names.update(row["external_task_id"] for row in page)
        offset += len(page)
        _check(offset <= 20, "pagination must terminate within the day")
    _check(paged_names == day_names, "pagination crossed day boundaries")
    _check(
        store.list_tasks(
            limit=2, offset=999, day_start=start_bound, day_end=end_bound
        )
        == [],
        "past-end page must be empty",
    )

    # 跨零点（tz_offset=+60，即 UTC-1）：本地 08-08 = [08-08T01:00Z,
    # 08-09T01:00Z)。00:30Z 属于本地 07-08 的 23:30，必须排除。
    start("cross-before", "codex-worker", "codex-deepseek", "2026-08-08T00:20:00+00:00")
    end("cross-before", "codex-worker", "2026-08-08T00:30:00+00:00")
    start("cross-in", "codex-worker", "codex-deepseek", "2026-08-08T01:20:00+00:00")
    end("cross-in", "codex-worker", "2026-08-08T01:30:00+00:00")
    c_start, c_end = local_day_bounds("2026-08-08", 60)
    _check(
        c_start.isoformat() == "2026-08-08T01:00:00+00:00",
        "utc-1 day start mismatch",
    )
    cross = store.list_tasks(day_start=c_start, day_end=c_end)
    cross_names = {row["external_task_id"] for row in cross}
    _check(
        "run-cross-in" in cross_names,
        "cross-midnight task must stay in its local day",
    )
    _check(
        "run-cross-before" not in cross_names,
        "cross-midnight neighbor must not leak",
    )

    # 非法日期/偏移必须拒绝，绝不回退猜测。
    for bad_date, bad_offset in (
        ("2026-02-30", 0),
        ("abc", 0),
        ("2026-8-8", 0),
        ("", 0),
        ("2026-08-08", 99999),
        ("2026-08-08", -99999),
        ("2026-08-08", "abc"),
        ("2026-08-08", True),
    ):
        try:
            local_day_bounds(bad_date, bad_offset)
            _check(False, "invalid date/offset must raise")
        except ValueError:
            pass


_SELF_CHECK_TESTS = (
    ("schema", _test_schema),
    ("balance pool migration", _test_pool_migration),
    ("balance pool snapshots & isolation", _test_pool_snapshots),
    ("task/request lifecycle", _test_lifecycle),
    ("event idempotency", _test_event_idempotency),
    ("legacy state import idempotency", _test_legacy_import),
    ("privacy cleaning", _test_privacy),
    ("90-day retention", _test_retention_90d),
    ("300 MB policy simulation", _test_size_limit),
    ("running task protection", _test_running_protection),
    ("day-bounded task queries", _test_day_bounded_queries),
)


def run_self_check() -> int:
    tmp = tempfile.mkdtemp(prefix="unified-store-selfcheck-")
    results = []
    try:
        for name, test in _SELF_CHECK_TESTS:
            try:
                test(tmp)
                results.append((name, True, ""))
                print("PASS: %s" % name)
            except Exception as exc:  # noqa: BLE001 - 自检必须捕获全部
                results.append((name, False, traceback.format_exc()))
                print("FAIL: %s: %s" % (name, exc))
        failed = [item for item in results if not item[1]]
        print("self-check: %d/%d passed" % (len(results) - len(failed), len(results)))
        if failed:
            for name, ok, trace in failed:
                print("---- %s ----" % name, file=sys.stderr)
                print(trace, file=sys.stderr)
            return 1
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--self-check" in argv:
        return run_self_check()
    print(
        "usage: python3 monitor-source/unified_store.py --self-check",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
