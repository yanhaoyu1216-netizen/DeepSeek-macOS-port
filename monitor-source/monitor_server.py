#!/usr/bin/env python3
"""DeepSeek Worker Monitor - secure local backend (macOS).

Serves the static UI (index.html, styles.css, app.js) and loopback-only APIs:

  GET  /api/balance        - DeepSeek account balance (existing behavior)
  GET  /api/worker-status  - local DeepSeek Worker process check (existing)
  GET  /api/monitor-presence - whether at least one Monitor page is open
  POST /api/monitor-presence/heartbeat - renew one Monitor page presence lease
  POST /api/monitor-presence/close - release one Monitor page presence lease
  POST /api/events         - start/end events from run-deepseek-worker.ps1
  GET  /api/tasks          - current tasks + 30-day history for the UI
  POST /api/slots/acquire  - request one of N project-aware worker slots
  POST /api/slots/release  - release a slot after the worker finishes
  POST /api/slots/heartbeat- renew a slot lease and refresh its PID
  GET  /api/slots/status   - polling helper for queued runners

Stage A2 unified-regulation layer (backed by UnifiedStore / monitor.sqlite3):

  POST /api/v1/tasks/start        - versioned task start event
  POST /api/v1/tasks/end          - versioned task end event
  POST /api/v1/requests/start     - versioned request start event
  POST /api/v1/requests/end       - versioned request end event
  POST /api/v1/sources/heartbeat  - versioned source heartbeat
  GET  /api/v1/status             - unified store status merged with the live
                                    local DeepSeek Worker process
  GET  /api/v1/tasks              - unified task rows (supports source_id/
                                    account_id/status/limit/offset/date/
                                    tz_offset filters; date is a strict single
                                    local day (YYYY-MM-DD + browser UTC offset,
                                    [00:00, next 00:00)); returns exact total
                                    and has_more; each row carries read-only
                                    usage/cost views; a live local DeepSeek
                                    Worker process is merged as one read-only
                                    running row, deduplicated against any
                                    active codex-worker task, and never mixed
                                    into a date-bounded query)
  GET  /api/v1/sources            - unified source rows

Stage B3 account accounting layer (AccountingCoordinator wiring):

  GET  /api/v1/accounts                   - non-sensitive account views + alerts
                                            (balance_pools 数组把共享余额池
                                            显示为一张卡；旧 accounts 视图保留
                                            兼容)
  POST /api/v1/balance-pools/{id}/refresh - refresh one shared balance pool
  POST /api/v1/accounts/{id}/refresh      - refresh one account's balance
  GET  /api/v1/status                     - adds latest_active/other_active_count/
                                            low_balance_alerts aggregation and
                                            merges the live local DeepSeek Worker
                                            process (deduplicated against any
                                            active codex-worker task)
  GET  /api/v1/tasks                      - supports source_id/account_id/status
                                            query filters plus strict single-day
                                            date/tz_offset filtering, offset
                                            pagination, exact total/has_more

Versioned event POSTs require X-Whale-Monitor-Token backed by an atomic
data-dir/ingress-token (0600, secrets module, constant-time comparison).
The old /api/events endpoint stays loopback-only and token-free during the
migration period; its mirrored tasks are fixed to account_id=codex-deepseek and
enter the same AccountingCoordinator lifecycle.

The old /api/events stream is mirrored into the unified store as
source_id=codex-worker after the legacy store has accepted it, using
deterministic legacy event ids so replays are idempotent.  The old state.json
is imported read-only once (migration marker guarded) and is never renamed,
rewritten, or deleted.

Data lives in ~/Library/Application Support/DeepSeekWorkerMonitor (or the
DEEPSEEK_WORKER_MONITOR_DATA / --data-dir override, which the staged runner
also honors). The API key is read only from the macOS Keychain generic-password
item for account "deepseek" and service "codex-deepseek-api"; it is never
logged, stored, or exposed. Full conversation bodies are never stored or
logged; only run_id, thread_id + the thread-title snapshot, task summary
(bounded), and optional Chinese display_task are persisted.

Concurrent tasks form balance groups: the first task of a group reads the
balance once, the last task to finish reads it again, and each task receives a
duration-weighted share of the group delta. Balance delta takes priority over
local token estimates; if any snapshot is missing, stale, zero, or the balance
increased, the engine falls back to a legal local token estimate when official
pricing is available, and only shows "暂不可核算" when neither source exists.
"""

import argparse
import contextlib
import email.message
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

try:
    from unified_store import UnifiedStore, local_day_bounds
except ImportError:  # pragma: no cover - script dir is normally on sys.path
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from unified_store import UnifiedStore, local_day_bounds

from accounting import (
    AccountConfig,
    AccountRegistry,
    BalanceEntry,
    BalanceResult,
    BalanceService,
    DeepSeekBalanceProvider,
    ERROR_CATEGORY_OK,
    KeychainCredential,
    MacOSKeychainReader,
)
from accounting_service import AccountingCoordinator


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4174

CREDENTIAL_TARGET = "codex-deepseek-api"
BALANCE_ENDPOINT = "https://api.deepseek.com/user/balance"
UPSTREAM_TIMEOUT_SECONDS = 10.0

STATIC_DIR = os.path.dirname(os.path.abspath(__file__))
EXTENSION_ALLOWLIST = {".html", ".css", ".js", ".png"}
STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "pet-working.png": "image/png",
    "pet-resting.png": "image/png",
    "pet-disconnected.png": "image/png",
    "sleep-z.png": "image/png",
}

DEFAULT_MAX_SLOTS = 3
DEFAULT_LEASE_SECONDS = 90
RETENTION_DAYS = 30
MAX_REQUEST_BODY = 65536
MONITOR_PRESENCE_TTL_SECONDS = 90
IDLE_REFRESH_GRACE_SECONDS = 600.0
_PRESENCE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_WORKER_EXEC_PROFILE_RE = re.compile(
    r"\bexec\s+(?:-p|--profile)(?:\s+|=)deepseek\b"
)

_FAR_FUTURE = datetime.max.replace(tzinfo=timezone.utc)

V1_EVENT_TOKEN_HEADER = "X-Whale-Monitor-Token"
V1_EVENT_TOKEN_FILENAME = "ingress-token"
_V1_EVENT_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_ACCOUNT_REFRESH_PATH_RE = re.compile(
    r"^/api/v1/accounts/([A-Za-z0-9._~-]{1,128})/refresh$"
)
_BALANCE_POOL_REFRESH_PATH_RE = re.compile(
    r"^/api/v1/balance-pools/([A-Za-z0-9._~-]{1,128})/refresh$"
)
LEGACY_EVENT_ACCOUNT_ID = "codex-deepseek"
LIVE_WORKER_DISPLAY_TASK = "DeepSeek Worker 正在执行任务"
_COST_METHOD_PRIORITY = (
    "upstream_exact",
    "token_local_estimate",
    "balance_delta_estimate",
    "unavailable",
)


def _log(message):
    """Write one generic, secret-free line to stderr (no files are created)."""
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass


def _now():
    """Current UTC time; factored out so self-checks can inject a clock."""
    return datetime.now(timezone.utc)


def _parse_iso(value):
    """Parse an ISO-8601 string into an aware UTC datetime, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _clean_str(value, limit):
    """Return a trimmed, bounded string or None."""
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        text = str(value).strip()
    else:
        return None
    if not text:
        return None
    return text[:limit] or None


def _truncate(value, limit):
    """Bounded text with an ellipsis when cut; never stringifies objects."""
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        text = str(value).strip()
    else:
        return None
    if not text:
        return None
    if len(text) > limit:
        return text[: limit - 1] + "\u2026"
    return text


def _clean_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (ValueError, AttributeError):
            return None
    return None


def read_api_key():
    """Read the user-created Keychain item; return its value or None.

    ``security`` writes the secret only to this process's captured stdout.  No
    exception, command output, or value is ever logged or persisted.
    """
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-a", "deepseek",
             "-s", CREDENTIAL_TARGET, "-w"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="strict",
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _safe_text(value):
    """Normalize a whitelisted scalar to text; never stringify untrusted objects."""
    if value is None:
        return ""
    if isinstance(value, (str, int, float)):
        return str(value)
    return ""


def filter_balance(payload):
    """Return only the documented balance fields, or None if the shape is wrong."""
    if not isinstance(payload, dict) or not isinstance(payload.get("balance_infos"), list):
        return None
    balances = []
    for item in payload["balance_infos"]:
        if not isinstance(item, dict):
            continue
        entry = {}
        for field in ("currency", "total_balance", "granted_balance", "topped_up_balance"):
            entry[field] = _safe_text(item.get(field))
        balances.append(entry)
    return {
        "is_available": payload.get("is_available") is True,
        "balances": balances,
        "fetched_at": _now().isoformat(),
    }


def fetch_filtered_balance(api_key):
    """GET the DeepSeek balance endpoint and return the filtered payload or None."""
    request = Request(
        BALANCE_ENDPOINT,
        headers={
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=UPSTREAM_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
        return filter_balance(json.loads(body))
    except Exception:
        return None


def _fetch_balance_record():
    """Fetch and shape a durable balance snapshot record (no secrets inside)."""
    api_key = read_api_key()
    if api_key is None:
        _log("balance snapshot: credential unavailable")
        return {"ok": False, "reason": "credential", "payload": None}
    payload = fetch_filtered_balance(api_key)
    if payload is None:
        _log("balance snapshot: upstream unavailable")
        return {"ok": False, "reason": "upstream", "payload": None}
    _log("balance snapshot: recorded")
    return {"ok": True, "reason": None, "payload": payload}


def _task_hint(command_line):
    """Return a compact local-only task summary without logging it."""
    if not isinstance(command_line, str):
        return ""
    match = re.search(r'--color\s+never\s+"((?:[^"\\]|\\.)*)"\s*$', command_line)
    summary = match.group(1) if match else ""
    summary = re.sub(r"\s+", " ", summary).strip()
    return summary[:160] + ("\u2026" if len(summary) > 160 else "")


def _worker_command_matches(command_line):
    """True when the command line invokes the DeepSeek worker profile.

    Both documented spellings are recognized: ``codex exec -p deepseek`` and
    ``codex exec --profile deepseek``.  The match targets the actual CLI
    invocation, not arbitrary text that merely mentions codex.
    """
    if not isinstance(command_line, str):
        return False
    return (
        re.search(r"(?:^|/)codex(?:\s|$)", command_line) is not None
        and _WORKER_EXEC_PROFILE_RE.search(command_line) is not None
    )


def get_worker_status(lines=None):
    """Inspect only the local DeepSeek Codex process; never log its command line.

    ``lines`` is an optional list of ``ps -axo pid=,command=`` output lines
    used by self-checks to avoid touching the real process table.
    """
    if lines is None:
        try:
            result = subprocess.run(
                ["/bin/ps", "-axo", "pid=,command="],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4,
                check=False,
            )
            if result.returncode != 0:
                return {"is_available": False, "active": False}
            lines = result.stdout.splitlines()
        except Exception:
            return {"is_available": False, "active": False}
    for line in lines:
        match = re.match(r"\s*(\d+)\s+(.*)$", line)
        if not match:
            continue
        pid, command_line = int(match.group(1)), match.group(2)
        if _worker_command_matches(command_line):
            return {
                "is_available": True,
                "active": True,
                "pid": pid,
                "task_hint": _task_hint(command_line),
            }
    return {"is_available": True, "active": False}


def _worker_status_with_unified(status, unified_store):
    """Project unified-store activity onto the legacy worker-status shape."""
    if status.get("active") or unified_store is None:
        return status
    try:
        if unified_store.has_active_tasks():
            projected = dict(status)
            projected["is_available"] = True
            projected["active"] = True
            return projected
    except Exception:
        pass
    return status


def _process_alive(pid):
    """Read-only macOS PID liveness check; it neither signals nor opens it."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def resolve_static_path(url_path):
    """Map a URL path to one of the three allowed files inside STATIC_DIR, or None."""
    decoded = unquote(url_path).replace("\\", "/")
    if not decoded.startswith("/"):
        return None
    if decoded == "/":
        return os.path.join(STATIC_DIR, "index.html")
    segments = [part for part in decoded.split("/") if part not in ("", ".")]
    if len(segments) != 1 or ".." in segments:
        return None
    name = segments[0]
    extension = os.path.splitext(name)[1].lower()
    if name not in STATIC_FILES or extension not in EXTENSION_ALLOWLIST:
        return None
    candidate = os.path.realpath(os.path.join(STATIC_DIR, name))
    root = os.path.realpath(STATIC_DIR)
    if os.path.commonpath([root, candidate]) != root:
        return None
    if not os.path.isfile(candidate):
        return None
    return candidate


def _normalize_project_key(value):
    """Normalize a project path/name for same-project scheduling checks."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().strip('"')
    if text.lower().startswith("project:"):
        text = text[len("project:") :].strip()
    text = os.path.expandvars(os.path.expanduser(text))
    has_path_marker = (
        ":" in text
        or text.startswith(("/", "\\"))
        or text.startswith(".")
        or text.startswith("~")
    )
    if has_path_marker:
        try:
            text = os.path.abspath(text)
        except Exception:
            pass
    normalized = text.replace("\\", "/").rstrip("/")
    return normalized.lower() or None


def _default_state_db_candidates():
    """Read-only source-of-truth locations for thread titles."""
    candidates = []
    override = os.environ.get("DEEPSEEK_WORKER_STATE_DB")
    if override:
        candidates.append(override)
    home = os.path.expanduser("~")
    candidates.append(os.path.join(home, ".codex", "state_5.sqlite"))
    candidates.append(os.path.join(home, ".codex", "state.sqlite"))
    candidates.append(os.path.join(home, "Library", "Application Support", "Codex", "state_5.sqlite"))
    return candidates


def make_thread_lookup(candidates=None):
    """Return a read-only threads(id,title) title resolver, or a None-returning stub."""
    paths = list(candidates) if candidates is not None else _default_state_db_candidates()
    db_path = next(
        (p for p in paths if isinstance(p, str) and p and os.path.isfile(p)),
        None,
    )
    cache = {}

    def lookup(thread_id):
        if not thread_id or not db_path:
            return None
        if thread_id in cache:
            return cache[thread_id]
        title = None
        try:
            # mode=ro guarantees the monitor can never write to Codex state.
            connection = sqlite3.connect(
                "file:%s?mode=ro" % db_path.replace("\\", "/"),
                uri=True,
                timeout=3,
            )
            try:
                row = connection.execute(
                    "SELECT title FROM threads WHERE id = ?", (thread_id,)
                ).fetchone()
                if row and row[0]:
                    title = str(row[0]).strip()[:500] or None
            finally:
                connection.close()
        except Exception:
            title = None
        cache[thread_id] = title
        if len(cache) > 256:
            cache.clear()
        return title

    return lookup


def _atomic_write(path, payload):
    """Write JSON atomically (temp file + os.replace) to survive crashes."""
    temp_path = path + ".tmp"
    with open(temp_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_path, path)


def _display_of(task):
    """Human-readable one-liner; prefers display_task, falls back to summary."""
    display_task = task.get("display_task")
    if display_task:
        return {"text": _truncate(display_task, 200) or "任务", "source": "provided"}
    summary = task.get("task_summary") or ""
    summary = re.sub(r"\s+", " ", summary).strip()
    if summary:
        return {"text": "未提供中文说明：" + _truncate(summary, 160), "source": "summary"}
    return {"text": "未提供中文说明", "source": "summary"}


def _intervals_overlap(task_a, task_b):
    a_start = _parse_iso(task_a.get("started_at"))
    b_start = _parse_iso(task_b.get("started_at"))
    if a_start is None or b_start is None:
        return False
    a_end = _parse_iso(task_a.get("ended_at")) if task_a.get("ended_at") else _FAR_FUTURE
    b_end = _parse_iso(task_b.get("ended_at")) if task_b.get("ended_at") else _FAR_FUTURE
    return a_start < b_end and b_start < a_end


def _balances_to_totals(payload):
    """Map a filtered balance payload to {currency: float}; None if malformed."""
    if not isinstance(payload, dict):
        return None
    items = payload.get("balances")
    if not isinstance(items, list):
        return None
    totals = {}
    for item in items:
        if not isinstance(item, dict):
            return None
        currency = _safe_text(item.get("currency")).strip()
        if not currency:
            return None
        try:
            totals[currency] = float(_safe_text(item.get("total_balance")))
        except (TypeError, ValueError):
            return None
    return totals or None


class MonitorStore:
    """Single-writer in-memory store backed by one atomic state.json."""

    def __init__(
        self,
        data_dir,
        max_slots=None,
        balance_fetcher=None,
        thread_lookup=None,
    ):
        self.data_dir = os.path.abspath(data_dir)
        self.pending_dir = os.path.join(self.data_dir, "pending")
        self.state_path = os.path.join(self.data_dir, "state.json")
        os.makedirs(self.pending_dir, exist_ok=True)
        env_slots = os.environ.get("DEEPSEEK_WORKER_MAX_SLOTS")
        try:
            parsed_slots = int(env_slots) if env_slots else None
        except ValueError:
            parsed_slots = None
        self.max_slots = max_slots or parsed_slots or DEFAULT_MAX_SLOTS
        self.lock = threading.RLock()
        self.state = {"tasks": {}, "balance_records": {}}
        self.balance_fetcher = balance_fetcher or _fetch_balance_record
        self.thread_lookup = thread_lookup or make_thread_lookup()
        self._load()
        self.sweep()

    # ------------------------------------------------------------------ state

    def _load(self):
        payload = None
        if os.path.isfile(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
            except Exception:
                backup = self.state_path + ".corrupt-" + str(int(time.time()))
                try:
                    os.replace(self.state_path, backup)
                except OSError:
                    pass
                _log("state file unreadable; started fresh")
        tasks = {}
        if isinstance(payload, dict):
            raw_tasks = payload.get("tasks")
            if isinstance(raw_tasks, dict):
                for run_id, raw in raw_tasks.items():
                    task = self._sanitize_task(run_id, raw)
                    if task is not None:
                        tasks[run_id] = task
            raw_balances = payload.get("balance_records")
            if isinstance(raw_balances, dict):
                self.state["balance_records"] = {
                    str(key): value
                    for key, value in raw_balances.items()
                    if isinstance(value, dict)
                }
        self.state["tasks"] = tasks
        self._recompute_group_ids_locked()
        _log("state loaded (%d task(s))" % len(tasks))

    @staticmethod
    def _sanitize_task(run_id, raw):
        if not isinstance(raw, dict):
            return None
        status = raw.get("status")
        if status not in ("running", "queued", "ended", "cancelled"):
            return None
        started_at = _parse_iso(raw.get("started_at"))
        ended_at = _parse_iso(raw.get("ended_at"))
        queued_at = _parse_iso(raw.get("queued_at"))
        acquired_at = _parse_iso(raw.get("acquired_at"))
        lease_expires_at = _parse_iso(raw.get("lease_expires_at"))
        slot_released_at = _parse_iso(raw.get("slot_released_at"))
        task = {
            "run_id": str(run_id)[:128],
            "status": status,
            "started_at": started_at.isoformat() if started_at else None,
            "ended_at": ended_at.isoformat() if ended_at else None,
            "exit_status": _clean_str(raw.get("exit_status"), 32),
            "exit_code": _clean_int(raw.get("exit_code")),
            "model": _clean_str(raw.get("model"), 64),
            "reasoning": _clean_str(raw.get("reasoning"), 64),
            "task_summary": _truncate(raw.get("task_summary"), 2000),
            "display_task": _truncate(raw.get("display_task"), 300),
            "thread_id": _clean_str(raw.get("thread_id"), 128),
            "thread_title": _clean_str(raw.get("thread_title"), 500),
            "project_key": _normalize_project_key(raw.get("project_key")),
            "group_id": _clean_str(raw.get("group_id"), 128),
            "queued_at": queued_at.isoformat() if queued_at else None,
            "queue_reason": _clean_str(raw.get("queue_reason"), 64),
            "promotable": raw.get("promotable") is True,
            "acquired_at": acquired_at.isoformat() if acquired_at else None,
            "pid": _clean_int(raw.get("pid")),
            "lease_expires_at": (
                lease_expires_at.isoformat() if lease_expires_at else None
            ),
            "slot_released_at": slot_released_at.isoformat() if slot_released_at else None,
            "slot_source": _clean_str(raw.get("slot_source"), 16),
            "slot_note": _clean_str(raw.get("slot_note"), 200),
        }
        return task

    def _save_locked(self):
        payload = {
            "schema_version": 1,
            "updated_at": _now().isoformat(),
            "tasks": self.state["tasks"],
            "balance_records": self.state["balance_records"],
        }
        try:
            _atomic_write(self.state_path, payload)
        except OSError:
            _log("state save failed")

    def _recompute_group_ids_locked(self):
        """Union-find over running/ended intervals; returns {group_id: [run_ids]}."""
        tasks = list(self.state["tasks"].values())
        started = [task for task in tasks if task.get("started_at")]
        parent = {task["run_id"]: task["run_id"] for task in started}

        def find(run_id):
            while parent[run_id] != run_id:
                parent[run_id] = parent[parent[run_id]]
                run_id = parent[run_id]
            return run_id

        def union(a, b):
            root_a = find(a)
            root_b = find(b)
            if root_a != root_b:
                parent[root_b] = root_a

        for index_a in range(len(started)):
            for index_b in range(index_a + 1, len(started)):
                if _intervals_overlap(started[index_a], started[index_b]):
                    union(started[index_a]["run_id"], started[index_b]["run_id"])

        components = {}
        for task in started:
            components.setdefault(find(task["run_id"]), []).append(task)
        groups = {}
        for members in components.values():
            earliest = min(
                members,
                key=lambda task: (task["started_at"], task["run_id"]),
            )
            group_id = earliest["run_id"]
            for task in members:
                task["group_id"] = group_id
            groups[group_id] = [task["run_id"] for task in members]
        return groups

    def _fetch_record_locked(self):
        return self.balance_fetcher()

    def _derive_costs_locked(self):
        """Per-task cost from balance records; never fabricates amounts."""
        groups = self._recompute_group_ids_locked()
        costs = {}
        tasks = self.state["tasks"]
        for group_id, run_ids in groups.items():
            record = self.state["balance_records"].get(group_id) or {}
            start = record.get("start")
            end = record.get("end")
            finished = all(tasks[rid].get("ended_at") for rid in run_ids)
            if not finished:
                for rid in run_ids:
                    costs[rid] = {
                        "status": "waiting_group",
                        "reason": None,
                        "estimated_consumption": None,
                        "currency": None,
                        "group_delta": None,
                    }
                continue

            status = "unavailable"
            reason = None
            delta = None
            currency = None
            start_totals = None
            end_totals = None
            if not (start and start.get("ok")):
                reason = "balance_start_unavailable"
            elif not (end and end.get("ok")):
                reason = "balance_end_unavailable"
            else:
                start_totals = _balances_to_totals(start.get("payload"))
                end_totals = _balances_to_totals(end.get("payload"))
                if start_totals is None or end_totals is None:
                    reason = "balance_incomplete"
                elif set(start_totals) != set(end_totals):
                    reason = "balance_incomplete"
                else:
                    deltas = {
                        cur: start_totals[cur] - end_totals[cur]
                        for cur in start_totals
                    }
                    if any(value < -0.0001 for value in deltas.values()):
                        reason = "balance_increased"
                    else:
                        delta = round(sum(max(0.0, value) for value in deltas.values()), 6)
                        currency = "CNY" if "CNY" in start_totals else next(iter(start_totals))
                        status = "settled"

            total_seconds = 0.0
            per_task_seconds = {}
            if status == "settled":
                for rid in run_ids:
                    seconds = self._elapsed_seconds_locked(tasks[rid])
                    per_task_seconds[rid] = seconds
                    total_seconds += seconds
                if total_seconds <= 0:
                    status = "unavailable"
                    reason = "zero_duration"
            for rid in run_ids:
                if status == "settled":
                    estimate = (
                        delta * per_task_seconds[rid] / total_seconds
                        if total_seconds > 0
                        else 0.0
                    )
                    costs[rid] = {
                        "status": "settled",
                        "reason": None,
                        "estimated_consumption": round(estimate, 6),
                        "currency": currency,
                        "group_delta": delta,
                    }
                else:
                    costs[rid] = {
                        "status": "unavailable",
                        "reason": reason,
                        "estimated_consumption": None,
                        "currency": currency,
                        "group_delta": None,
                    }
        return costs

    @staticmethod
    def _elapsed_seconds_locked(task):
        started_at = _parse_iso(task.get("started_at"))
        if started_at is None:
            return 0.0
        ended_at = _parse_iso(task.get("ended_at")) if task.get("ended_at") else _now()
        return max(0.0, (ended_at - started_at).total_seconds())

    def _settle_completed_groups_locked(self):
        """Take a final balance snapshot once every fully ended overlap group."""
        groups = self._recompute_group_ids_locked()
        for group_id, run_ids in groups.items():
            if not all(self.state["tasks"][rid].get("ended_at") for rid in run_ids):
                continue
            record = self.state["balance_records"].get(group_id)
            if not record or record.get("end"):
                continue
            start = record.get("start")
            if not (start and start.get("ok")):
                record["end"] = {
                    "ok": False,
                    "reason": "missing_start",
                    "payload": None,
                }
            else:
                record["end"] = self._fetch_record_locked()

    # --------------------------------------------------------------- events

    def apply_start_event(self, event):
        run_id = _clean_str(event.get("run_id"), 128)
        if not run_id:
            raise ValueError("run_id required")
        started_at = _parse_iso(event.get("started_at"))
        if started_at is None:
            raise ValueError("started_at required")
        with self.lock:
            task = self.state["tasks"].get(run_id)
            if task is not None and task.get("status") in ("ended", "cancelled"):
                return {"ok": True, "run_id": run_id, "duplicate": True}
            if task is not None and task.get("started_at"):
                return {"ok": True, "run_id": run_id, "duplicate": True}
            if task is None:
                task = self._new_task(run_id)
                self.state["tasks"][run_id] = task

            task["status"] = "running"
            task["started_at"] = started_at.isoformat()
            task["ended_at"] = None
            task["exit_status"] = None
            task["exit_code"] = None
            task["model"] = _clean_str(event.get("model"), 64) or task.get("model")
            task["reasoning"] = (
                _clean_str(event.get("reasoning"), 64) or task.get("reasoning")
            )
            task["task_summary"] = _truncate(event.get("task_summary"), 2000)
            task["display_task"] = _truncate(event.get("display_task"), 300)
            task["thread_id"] = (
                _clean_str(event.get("thread_id"), 128) or task.get("thread_id")
            )
            project_input = event.get("project_path") or event.get("project")
            task["project_key"] = (
                _normalize_project_key(project_input) or task.get("project_key")
            )
            if task.get("thread_id") and not task.get("thread_title"):
                task["thread_title"] = self.thread_lookup(task["thread_id"])

            # Join an overlapping group or open a new one (fetching start balance).
            join_group = None
            for other in self.state["tasks"].values():
                if other is task or not other.get("started_at"):
                    continue
                if _intervals_overlap(task, other):
                    join_group = other.get("group_id")
                    break
            if join_group:
                task["group_id"] = join_group
            else:
                task["group_id"] = run_id
                record = self.state["balance_records"].setdefault(
                    run_id, {"start": None, "end": None}
                )
                if record["start"] is None:
                    record["start"] = self._fetch_record_locked()

            # A queued task that started without waiting: keep it truthful.
            if task.get("slot_source") == "slot" and not task.get("acquired_at"):
                task["slot_source"] = "event"
            task["queued_at"] = None
            task["queue_reason"] = None
            task["promotable"] = False
            self._save_locked()
            return {"ok": True, "run_id": run_id}

    def apply_end_event(self, event):
        run_id = _clean_str(event.get("run_id"), 128)
        if not run_id:
            raise ValueError("run_id required")
        ended_at = _parse_iso(event.get("ended_at"))
        if ended_at is None:
            raise ValueError("ended_at required")
        with self.lock:
            task = self.state["tasks"].get(run_id)
            if task is None:
                task = self._new_task(run_id)
                self.state["tasks"][run_id] = task
            elif task.get("status") == "ended" and task.get("ended_at"):
                return {"ok": True, "run_id": run_id, "duplicate": True}

            task["status"] = "ended"
            task["ended_at"] = ended_at.isoformat()
            task["exit_status"] = _clean_str(event.get("exit_status"), 32)
            task["exit_code"] = _clean_int(event.get("exit_code"))
            task["queued_at"] = None
            task["queue_reason"] = None
            task["promotable"] = False
            if task.get("slot_source") == "slot" and not task.get("slot_released_at"):
                task["slot_released_at"] = task["ended_at"]

            self._settle_completed_groups_locked()
            self._promote_locked()
            self._save_locked()
            return {"ok": True, "run_id": run_id}

    @staticmethod
    def _new_task(run_id):
        return {
            "run_id": run_id,
            "status": "queued",
            "started_at": None,
            "ended_at": None,
            "exit_status": None,
            "exit_code": None,
            "model": None,
            "reasoning": None,
            "task_summary": None,
            "display_task": None,
            "thread_id": None,
            "thread_title": None,
            "project_key": None,
            "group_id": None,
            "queued_at": None,
            "queue_reason": None,
            "promotable": False,
            "acquired_at": None,
            "pid": None,
            "lease_expires_at": None,
            "slot_released_at": None,
            "slot_source": None,
            "slot_note": None,
        }

    # ------------------------------------------------------------- scheduler

    def _running_slots_count_locked(self):
        count = 0
        for task in self.state["tasks"].values():
            if task.get("status") != "running":
                continue
            if task.get("slot_source") == "slot" and task.get("slot_released_at"):
                continue
            count += 1
        return count

    def _project_busy_locked(self, project_key, exclude_run_id):
        if not project_key:
            return False
        for task in self.state["tasks"].values():
            if task.get("run_id") == exclude_run_id:
                continue
            if task.get("status") != "running":
                continue
            if task.get("slot_source") == "slot" and task.get("slot_released_at"):
                continue
            if task.get("project_key") == project_key:
                return True
        return False

    def _can_run_locked(self, task):
        if self._running_slots_count_locked() >= self.max_slots:
            return False
        if self._project_busy_locked(task.get("project_key"), task.get("run_id")):
            return False
        return True

    def _promote_locked(self):
        queued = [
            task
            for task in self.state["tasks"].values()
            if task.get("status") == "queued"
        ]
        queued.sort(key=lambda task: task.get("queued_at") or "")
        for task in queued:
            if self._project_busy_locked(task.get("project_key"), task.get("run_id")):
                task["queue_reason"] = "waiting_same_project"
                task["promotable"] = False
            elif self._running_slots_count_locked() >= self.max_slots:
                task["queue_reason"] = "waiting_slot"
                task["promotable"] = False
            else:
                task["queue_reason"] = None
                task["promotable"] = True

    def _grant_locked(self, task, now, pid, lease_seconds):
        task["status"] = "running"
        task["queued_at"] = None
        task["queue_reason"] = None
        task["promotable"] = False
        task["acquired_at"] = now.isoformat()
        task["pid"] = pid
        task["lease_expires_at"] = (now + timedelta(seconds=lease_seconds)).isoformat()
        task["slot_released_at"] = None
        task["slot_source"] = "slot"
        task["slot_note"] = None

    def _queue_position_locked(self, task):
        queued_at = task.get("queued_at") or ""
        return 1 + sum(
            1
            for other in self.state["tasks"].values()
            if other.get("status") == "queued"
            and (other.get("queued_at") or "") < queued_at
        )

    def _queued_result(self, task):
        return {
            "ok": True,
            "granted": False,
            "status": "queued",
            "run_id": task["run_id"],
            "queue_reason": task.get("queue_reason"),
            "queue_position": self._queue_position_locked(task),
            "promotable": task.get("promotable") is True,
        }

    def acquire(self, params):
        run_id = _clean_str(params.get("run_id"), 128)
        if not run_id:
            raise ValueError("run_id required")
        project_key = _normalize_project_key(
            params.get("project_path") or params.get("project")
        )
        display_task = _truncate(params.get("display_task"), 300)
        thread_id = _clean_str(params.get("thread_id"), 128)
        pid = _clean_int(params.get("pid"))
        try:
            lease_seconds = int(params.get("lease_seconds") or DEFAULT_LEASE_SECONDS)
        except (TypeError, ValueError):
            lease_seconds = DEFAULT_LEASE_SECONDS
        lease_seconds = max(15, min(600, lease_seconds))

        with self.lock:
            now = _now()
            task = self.state["tasks"].get(run_id)
            if task is not None and task.get("status") in ("ended", "cancelled"):
                return {
                    "ok": True,
                    "granted": False,
                    "status": task["status"],
                    "run_id": run_id,
                }
            if task is not None and task.get("status") == "running":
                if not task.get("started_at"):
                    task["pid"] = pid or task.get("pid")
                    task["lease_expires_at"] = (
                        now + timedelta(seconds=lease_seconds)
                    ).isoformat()
                    self._save_locked()
                return {
                    "ok": True,
                    "granted": True,
                    "status": "running",
                    "run_id": run_id,
                }
            if task is not None and task.get("status") == "queued":
                if self._can_run_locked(task):
                    self._grant_locked(task, now, pid, lease_seconds)
                    self._promote_locked()
                    self._save_locked()
                    return {
                        "ok": True,
                        "granted": True,
                        "status": "running",
                        "run_id": run_id,
                    }
                return self._queued_result(task)

            task = self._new_task(run_id)
            task["project_key"] = project_key
            task["display_task"] = display_task
            task["thread_id"] = thread_id
            task["thread_title"] = self.thread_lookup(thread_id) if thread_id else None
            self.state["tasks"][run_id] = task

            if self._can_run_locked(task):
                self._grant_locked(task, now, pid, lease_seconds)
                self._promote_locked()
                self._save_locked()
                return {
                    "ok": True,
                    "granted": True,
                    "status": "running",
                    "run_id": run_id,
                }

            task["queued_at"] = now.isoformat()
            task["queue_reason"] = (
                "waiting_same_project"
                if self._project_busy_locked(project_key, run_id)
                else "waiting_slot"
            )
            self._promote_locked()
            self._save_locked()
            return self._queued_result(task)

    def release(self, run_id):
        run_id = _clean_str(run_id, 128)
        if not run_id:
            raise ValueError("run_id required")
        with self.lock:
            task = self.state["tasks"].get(run_id)
            if task is None:
                return {"ok": True, "released": False, "run_id": run_id}
            if task.get("status") == "queued":
                task["status"] = "cancelled"
                task["queued_at"] = None
                task["queue_reason"] = None
                task["promotable"] = False
                self._promote_locked()
                self._save_locked()
                return {"ok": True, "released": True, "run_id": run_id}
            if task.get("status") == "running":
                if not task.get("slot_released_at"):
                    task["slot_released_at"] = _now().isoformat()
                self._promote_locked()
                self._save_locked()
                return {"ok": True, "released": True, "run_id": run_id}
            return {"ok": True, "released": False, "run_id": run_id}

    def heartbeat(self, params):
        run_id = _clean_str(params.get("run_id"), 128)
        if not run_id:
            raise ValueError("run_id required")
        pid = _clean_int(params.get("pid"))
        try:
            lease_seconds = int(params.get("lease_seconds") or DEFAULT_LEASE_SECONDS)
        except (TypeError, ValueError):
            lease_seconds = DEFAULT_LEASE_SECONDS
        lease_seconds = max(15, min(600, lease_seconds))
        with self.lock:
            task = self.state["tasks"].get(run_id)
            if task is None:
                return {"ok": True, "status": "unknown", "run_id": run_id}
            if task.get("status") == "running" and task.get("slot_source") == "slot":
                if pid:
                    task["pid"] = pid
                task["lease_expires_at"] = (
                    _now() + timedelta(seconds=lease_seconds)
                ).isoformat()
                self._save_locked()
                return {
                    "ok": True,
                    "status": "running",
                    "granted": True,
                    "run_id": run_id,
                }
            if task.get("status") == "queued":
                return self._queued_result(task)
            return {"ok": True, "status": task.get("status"), "run_id": run_id}

    def slot_status(self, run_id):
        run_id = _clean_str(run_id, 128)
        if not run_id:
            raise ValueError("run_id required")
        with self.lock:
            task = self.state["tasks"].get(run_id)
            if task is None:
                return {"ok": True, "status": "unknown", "run_id": run_id}
            if task.get("status") == "queued":
                return self._queued_result(task)
            if task.get("status") == "running":
                return {
                    "ok": True,
                    "granted": True,
                    "status": "running",
                    "run_id": run_id,
                }
            return {
                "ok": True,
                "granted": False,
                "status": task.get("status"),
                "run_id": run_id,
            }

    def sweep(self, now=None):
        """Release dead/expired slots, promote queues, and clean 30-day history."""
        now = now or _now()
        changed = False
        with self.lock:
            for task in self.state["tasks"].values():
                if task.get("status") != "running":
                    continue
                # A pre-upgrade monitor may already have released the slot while
                # leaving the task marked running.  Continue checking those rows:
                # they still need a terminal state so they can leave Current Tasks.
                if task.get("slot_source") != "slot":
                    continue
                pid = task.get("pid")
                lease_expires = (
                    _parse_iso(task.get("lease_expires_at"))
                    if task.get("lease_expires_at")
                    else None
                )
                if pid and not _process_alive(pid):
                    task["status"] = "ended"
                    task["ended_at"] = now.isoformat()
                    task["exit_status"] = "unknown"
                    task["exit_code"] = None
                    task["slot_released_at"] = now.isoformat()
                    task["slot_note"] = "process_gone"
                    changed = True
                    _log("sweep: ended task after disappeared process")
                elif pid is None and lease_expires and lease_expires < now:
                    task["status"] = "ended"
                    task["ended_at"] = now.isoformat()
                    task["exit_status"] = "unknown"
                    task["exit_code"] = None
                    task["slot_released_at"] = now.isoformat()
                    task["slot_note"] = "lease_expired"
                    changed = True
                    _log("sweep: ended task after expired lease")

            cutoff = now - timedelta(days=RETENTION_DAYS)
            for run_id, task in list(self.state["tasks"].items()):
                if task.get("status") != "ended" or not task.get("ended_at"):
                    continue
                ended_at = _parse_iso(task.get("ended_at"))
                if ended_at is not None and ended_at < cutoff:
                    del self.state["tasks"][run_id]
                    changed = True
            if changed:
                self._settle_completed_groups_locked()
                valid_groups = {
                    task.get("group_id")
                    for task in self.state["tasks"].values()
                    if task.get("group_id")
                }
                for group_id in list(self.state["balance_records"]):
                    if group_id not in valid_groups:
                        del self.state["balance_records"][group_id]
                self._promote_locked()
                self._save_locked()

    def import_pending(self):
        """Import durable events written by the runner while the monitor was down."""
        imported = 0
        try:
            names = sorted(os.listdir(self.pending_dir))
        except OSError:
            return 0
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(self.pending_dir, name)
            try:
                if os.path.getsize(path) > MAX_REQUEST_BODY:
                    continue
                with open(path, "r", encoding="utf-8") as handle:
                    event = json.load(handle)
                if not isinstance(event, dict):
                    continue
                event_type = event.get("type")
                if event_type == "start":
                    self.apply_start_event(event)
                elif event_type == "end":
                    self.apply_end_event(event)
                else:
                    continue
                os.remove(path)
                imported += 1
            except (ValueError, OSError):
                continue
        return imported

    # ------------------------------------------------------------ snapshot

    def _public_task(self, task, cost, now):
        display = _display_of(task)
        public = {
            "run_id": task.get("run_id"),
            "status": task.get("status"),
            "display": display["text"],
            "display_source": display["source"],
            "thread_title": task.get("thread_title"),
            "thread_id": task.get("thread_id"),
            "project_key": task.get("project_key"),
            "model": task.get("model"),
            "reasoning": task.get("reasoning"),
            "started_at": task.get("started_at"),
            "ended_at": task.get("ended_at"),
            "elapsed_seconds": None,
            "exit_status": task.get("exit_status"),
            "exit_code": task.get("exit_code"),
            "queued_at": task.get("queued_at"),
            "queue_reason": task.get("queue_reason"),
            "queue_position": None,
            "slot_source": task.get("slot_source"),
            "slot_released": bool(task.get("slot_released_at")),
            "slot_note": task.get("slot_note"),
            "cost_status": "not_started",
            "cost_reason": None,
            "estimated_consumption": None,
            "cost_currency": None,
            "group_delta": None,
        }
        if cost:
            public["cost_status"] = cost.get("status")
            public["cost_reason"] = cost.get("reason")
            public["estimated_consumption"] = cost.get("estimated_consumption")
            public["cost_currency"] = cost.get("currency")
            public["group_delta"] = cost.get("group_delta")
        if task.get("started_at"):
            if task.get("status") == "running":
                started_at = _parse_iso(task.get("started_at"))
                public["elapsed_seconds"] = (
                    round(max(0.0, (now - started_at).total_seconds()), 1)
                    if started_at
                    else None
                )
            elif task.get("ended_at"):
                public["elapsed_seconds"] = round(
                    self._elapsed_seconds_locked(task), 1
                )
        if task.get("status") == "queued":
            public["queue_position"] = self._queue_position_locked(task)
        return public

    def snapshot(self):
        with self.lock:
            now = _now()
            costs = self._derive_costs_locked()
            current = []
            history = []
            for task in self.state["tasks"].values():
                public = self._public_task(
                    task, costs.get(task.get("run_id")), now
                )
                if task.get("status") in ("running", "queued"):
                    current.append(public)
                elif task.get("status") == "ended" and task.get("started_at"):
                    history.append(public)
            # Newest task first within each visible state. Keep active work
            # above queued work, while preserving the newest-first order from
            # the stable first sort.
            current.sort(
                key=lambda item: (
                    item.get("started_at") or item.get("queued_at") or "",
                    item.get("run_id") or "",
                ),
                reverse=True,
            )
            current.sort(key=lambda item: 0 if item["status"] == "running" else 1)
            history.sort(key=lambda item: item.get("ended_at") or "", reverse=True)
            return {
                "ok": True,
                "generated_at": now.isoformat(),
                "max_slots": self.max_slots,
                "current": current,
                "history": history,
            }


_store = None
_unified_store = None
_unified_store_lock = threading.Lock()
_accounting_coordinator = None
_accounting_coordinator_lock = threading.Lock()


class _UnifiedStoreAdapter(UnifiedStore):
    """Monitor-facing view of UnifiedStore with the query helpers the API needs."""

    def has_active_tasks(self):
        return self._has_active_tasks()


def _mirror_legacy_event(event, unified_store=None, coordinator=None):
    """Best-effort idempotent mirror of one old start/end event.

    Runs only after the legacy store has accepted the event.  The event id is
    derived from the run id and timestamp, so a replayed old event is deduped
    by the unified store while a genuinely restarted run still gets its own
    lifecycle.  Mirrored tasks are fixed to account_id=codex-deepseek and enter
    the same AccountingCoordinator lifecycle.  Failures never affect the
    legacy API result.
    """
    if not isinstance(event, dict):
        return
    event_type = event.get("type")
    run_id = event.get("run_id")
    if event_type not in ("start", "end"):
        return
    if not isinstance(run_id, str) or not run_id.strip():
        return
    clean_run_id = run_id.strip()[:128]
    if event_type == "start":
        started_at = _parse_iso(event.get("started_at"))
        if started_at is None:
            return
        occurred = started_at.isoformat()
        mirror = {
            "event_id": "legacy:start:%s:%s" % (clean_run_id, occurred),
            "event_type": "tasks/start",
            "source_id": "codex-worker",
            "account_id": LEGACY_EVENT_ACCOUNT_ID,
            "occurred_at": occurred,
            "external_task_id": clean_run_id,
            "session_id": _clean_str(event.get("thread_id"), 128),
            "display_task": _clean_str(event.get("display_task"), 300),
            "model": _clean_str(event.get("model"), 64),
            "reasoning": _clean_str(event.get("reasoning"), 64),
            "pid": _clean_int(event.get("pid")),
            "queue_reason": _clean_str(event.get("queue_reason"), 64),
        }
    else:
        ended_at = _parse_iso(event.get("ended_at"))
        if ended_at is None:
            return
        occurred = ended_at.isoformat()
        mirror = {
            "event_id": "legacy:end:%s:%s" % (clean_run_id, occurred),
            "event_type": "tasks/end",
            "source_id": "codex-worker",
            "account_id": LEGACY_EVENT_ACCOUNT_ID,
            "occurred_at": occurred,
            "external_task_id": clean_run_id,
            "ended_at": occurred,
            "exit_status": _clean_str(event.get("exit_status"), 64),
            "exit_code": _clean_int(event.get("exit_code")),
        }
    try:
        store = unified_store if unified_store is not None else _get_unified_store()
        result = store.apply_event(mirror)
        if result.get("duplicate"):
            return
        coord = coordinator if coordinator is not None else _accounting_coordinator
        if coord is not None:
            task_id = result.get("task_id") or "%s:%s" % (
                "codex-worker",
                clean_run_id,
            )
            if event_type == "start":
                coord.on_task_start(task_id)
            else:
                coord.on_task_end(task_id)
    except Exception:
        _log("legacy mirror skipped")


class _LegacyMirrorMonitorStore(MonitorStore):
    """MonitorStore with a read-only unified-store mirror on accepted events."""

    def __init__(self, *args, **kwargs):
        self.unified_store = kwargs.pop("unified_store", None)
        self.accounting_coordinator = kwargs.pop("coordinator", None)
        super(_LegacyMirrorMonitorStore, self).__init__(*args, **kwargs)

    def apply_start_event(self, event):
        result = super(_LegacyMirrorMonitorStore, self).apply_start_event(event)
        _mirror_legacy_event(
            event, self.unified_store, self.accounting_coordinator
        )
        return result

    def apply_end_event(self, event):
        result = super(_LegacyMirrorMonitorStore, self).apply_end_event(event)
        _mirror_legacy_event(
            event, self.unified_store, self.accounting_coordinator
        )
        return result


class MonitorPresence:
    """Ephemeral, loopback-only browser page presence with automatic expiry."""

    def __init__(self, ttl_seconds=MONITOR_PRESENCE_TTL_SECONDS, clock=None):
        self.ttl_seconds = ttl_seconds
        self.clock = clock or time.monotonic
        self.lock = threading.Lock()
        self.tokens = {}

    @staticmethod
    def _valid_token(token):
        return isinstance(token, str) and _PRESENCE_TOKEN_RE.fullmatch(token) is not None

    def _prune_locked(self, now):
        expired = [
            token
            for token, seen_at in self.tokens.items()
            if now - seen_at >= self.ttl_seconds
        ]
        for token in expired:
            self.tokens.pop(token, None)

    def heartbeat(self, token):
        if not self._valid_token(token):
            return False
        now = self.clock()
        with self.lock:
            self._prune_locked(now)
            self.tokens[token] = now
        return True

    def close(self, token):
        if not self._valid_token(token):
            return False
        with self.lock:
            self.tokens.pop(token, None)
        return True

    def is_open(self):
        now = self.clock()
        with self.lock:
            self._prune_locked(now)
            return bool(self.tokens)


_monitor_presence = MonitorPresence()


def _resolve_data_dir():
    override = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
    if override:
        return override
    return os.path.join(
        os.path.expanduser("~"), "Library", "Application Support", "DeepSeekWorkerMonitor"
    )


def _get_store():
    global _store
    if _store is None:
        _store = _LegacyMirrorMonitorStore(_resolve_data_dir())
    return _store


def _get_unified_store():
    """Lazily open monitor.sqlite3 and run the guarded read-only state import."""
    global _unified_store
    if _unified_store is None:
        with _unified_store_lock:
            if _unified_store is None:
                data_dir = _resolve_data_dir()
                unified = _UnifiedStoreAdapter(
                    os.path.join(data_dir, "monitor.sqlite3"),
                    sweep_on_open=False,
                )
                unified.import_legacy_state(os.path.join(data_dir, "state.json"))
                unified.ensure_source(
                    "codex-worker",
                    kind="codex-worker",
                    display_name="Codex Worker",
                )
                unified.sweep()
                _unified_store = unified
    return _unified_store


def _get_accounting_coordinator():
    """Lazily build the production AccountingCoordinator.

    Production uses the same UnifiedStore as the v1 API plus data-dir
    accounts.json/pricing.json with the real MacOSKeychainReader and DeepSeek
    provider.  Tests inject their own coordinator (or provider/keychain) by
    replacing the global before any lazy creation happens.
    """
    global _accounting_coordinator
    if _accounting_coordinator is None:
        with _accounting_coordinator_lock:
            if _accounting_coordinator is None:
                _accounting_coordinator = AccountingCoordinator(
                    store=_get_unified_store(),
                    data_dir=_resolve_data_dir(),
                )
    return _accounting_coordinator


_ingress_token_cache = {}
_ingress_token_cache_lock = threading.Lock()


def _read_or_create_ingress_token(path):
    """Read a valid token or atomically create one (0600, secrets module)."""
    try:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="ascii") as handle:
                    token = handle.read().strip()
            except OSError:
                token = ""
            if _V1_EVENT_TOKEN_RE.fullmatch(token or ""):
                return token
        token = secrets.token_urlsafe(48)
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        descriptor, temp_path = tempfile.mkstemp(
            prefix=".ingress-token-", dir=directory
        )
        try:
            with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                handle.write(token + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)
            raise
        return token
    except OSError:
        return None


def _get_ingress_token():
    """Return the stable data-dir ingress token; never logged or exposed."""
    path = os.path.join(_resolve_data_dir(), V1_EVENT_TOKEN_FILENAME)
    with _ingress_token_cache_lock:
        token = _ingress_token_cache.get(path)
        if token is None:
            token = _read_or_create_ingress_token(path)
            if token is not None:
                _ingress_token_cache[path] = token
        return token


def _ingress_token_ok(provided):
    """Constant-time comparison against the on-disk ingress token."""
    expected = _get_ingress_token()
    if not isinstance(provided, str) or not provided or not expected:
        return False
    return hmac.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    )


def _safe_active_task_view(task):
    """Non-sensitive projection of one active task for status aggregation."""
    return {
        "task_id": task.get("task_id"),
        "source_id": task.get("source_id"),
        "account_id": task.get("account_id"),
        "external_task_id": task.get("external_task_id"),
        "status": task.get("status"),
        "display_task": task.get("display_task"),
        "model": task.get("model"),
        "started_at": task.get("started_at"),
        "ended_at": task.get("ended_at"),
    }


def _v1_worker_projection(worker_status):
    """Non-sensitive v1 projection of the live local DeepSeek Worker process.

    Used only when the unified store has no active ``codex-worker`` task to
    deduplicate against.  It emits only the existing latest_active whitelist
    fields plus a legal positive PID; the process command line and the task
    hint (a bounded copy of the brief) are deliberately never exposed.
    """
    if not isinstance(worker_status, dict) or not worker_status.get("active"):
        return None
    pid = worker_status.get("pid")
    return {
        "task_id": None,
        "source_id": "codex-worker",
        "account_id": LEGACY_EVENT_ACCOUNT_ID,
        "external_task_id": None,
        "status": "running",
        "display_task": None,
        "model": None,
        "started_at": None,
        "ended_at": None,
        "pid": pid if isinstance(pid, int) and pid > 0 else None,
    }


def _unified_active_tasks(store):
    """Persisted running/queued task rows (newest first), read-only."""
    return [
        task
        for task in store.list_tasks(limit=10000)
        if task.get("status") in ("running", "queued")
    ]


def _v1_activity_merge(store, worker_status=None):
    """Merge the live local DeepSeek Worker process into the unified active set.

    Returns ``(active_tasks, latest_active, other_active_count)``.  A detected
    worker process counts as exactly one active unit, but never twice: when
    the unified store already has an active ``codex-worker`` task (its
    mirrored or versioned representation), the process is treated as that
    task and no synthetic row is added.  The synthetic latest_active view
    carries only whitelisted fields plus a legal positive PID.
    """
    active = _unified_active_tasks(store)
    active.sort(
        key=lambda task: (
            task.get("started_at") or task.get("created_at") or "",
            task.get("task_id") or "",
        ),
        reverse=True,
    )
    if worker_status is None:
        try:
            worker_status = get_worker_status()
        except Exception:
            worker_status = None
    projection = _v1_worker_projection(worker_status)
    worker_already_counted = any(
        task.get("source_id") == "codex-worker" for task in active
    )
    if projection is not None and not worker_already_counted:
        latest = projection
        active_tasks = len(active) + 1
    else:
        latest = _safe_active_task_view(active[0]) if active else None
        active_tasks = len(active)
    return (
        active_tasks,
        latest,
        max(0, active_tasks - (1 if latest else 0)),
    )


def _v1_live_worker_task_row(store):
    """Read-only synthetic v1 task row for the live local DeepSeek Worker.

    Returns None when the process is not active (or has no legal PID), when
    the unified store already has an active ``codex-worker`` task (existing
    persistent tasks take priority, same dedupe semantics as
    ``_v1_activity_merge``), or when the process scan is unavailable.  The
    row is never persisted and disappears as soon as the process does; it
    carries a fixed non-leaking display hint instead of any command detail.
    """
    try:
        worker_status = get_worker_status()
    except Exception:
        return None
    projection = _v1_worker_projection(worker_status)
    if projection is None or projection.get("pid") is None:
        return None
    if any(
        task.get("source_id") == "codex-worker"
        for task in _unified_active_tasks(store)
    ):
        return None
    row = dict(projection)
    row["display_task"] = LIVE_WORKER_DISPLAY_TASK
    return _v1_task_view(row, store)


def _select_cost_view(costs):
    """按核算优先级选取任务的 cost_results 展示视图（只读，不改核算）。"""
    if not isinstance(costs, list) or not costs:
        return None
    ordered = {method: None for method in _COST_METHOD_PRIORITY}
    for row in costs:
        if not isinstance(row, dict):
            continue
        method = row.get("method")
        if method in ordered and ordered[method] is None:
            ordered[method] = row
    for method in _COST_METHOD_PRIORITY:
        row = ordered[method]
        if row is None:
            continue
        return {
            "method": row.get("method"),
            "amount": row.get("amount"),
            "currency": row.get("currency"),
            "confidence": row.get("confidence"),
            "uncertain": bool(row.get("uncertain")),
            "reason": row.get("reason"),
            "account_delta": row.get("account_delta"),
            "calculated_at": row.get("calculated_at"),
        }
    return None


def _v1_task_view(task, store):
    """给 v1 任务行附加只读 usage/cost 视图，供 UI 显示；不写库。

    实时合成行没有 task_id，不能把全库请求误当成该任务的用量，因此无
    task_id 时直接给出空视图。
    """
    view = dict(task) if isinstance(task, dict) else {"task_id": None}
    task_id = view.get("task_id")
    requests = []
    if task_id is not None:
        try:
            requests = store.list_requests(task_id=task_id, limit=1000)
        except Exception:
            requests = []
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "request_count": len(requests),
        "ended_request_count": 0,
    }
    for req in requests:
        if not isinstance(req, dict):
            continue
        if req.get("status") in ("ended", "failed"):
            usage["ended_request_count"] += 1
        for field in ("input_tokens", "output_tokens", "cached_tokens"):
            try:
                usage[field] += max(int(req.get(field) or 0), 0)
            except (TypeError, ValueError):
                continue
    view["usage"] = usage
    costs = []
    if task_id is not None:
        try:
            costs = store.list_cost_results(task_id=task_id, limit=100)
        except Exception:
            costs = []
    view["cost_results"] = costs if isinstance(costs, list) else []
    view["cost"] = _select_cost_view(view["cost_results"])
    return view


def _low_balance_alerts(coordinator):
    """Per-account/currency low-balance alerts from non-sensitive views."""
    alerts = []
    try:
        accounts = {
            account.account_id: account for account in coordinator.accounts
        }
        for view in coordinator.accounts_view():
            account = accounts.get(view.get("account_id"))
            snapshot = view.get("last_snapshot") or {}
            if account is None or not account.enabled or not snapshot.get("ok"):
                continue
            for entry in snapshot.get("entries") or []:
                currency = entry.get("currency")
                threshold = account.threshold_for(currency)
                if threshold is None:
                    continue
                try:
                    balance = Decimal(str(entry.get("total_balance")))
                    low = balance < threshold
                except (InvalidOperation, TypeError, ValueError, AttributeError):
                    continue
                if low:
                    alerts.append(
                        {
                            "account_id": account.account_id,
                            "currency": currency,
                            "balance": str(balance),
                            "threshold": str(threshold),
                            "low": True,
                        }
                    )
    except Exception:
        _log("low balance alerts unavailable")
    return alerts

class MonitorHandler(BaseHTTPRequestHandler):
    server_version = "DeepSeekWorkerMonitor/2.0"

    def log_message(self, fmt, *args):
        # Deliberately silent: request lines may carry URLs/query strings.
        pass

    def handle_error(self, request, client_address):
        # Never print a traceback (it could include request-specific detail).
        _log("request failed")

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super(MonitorHandler, self).end_headers()

    def _origin_allowed(self):
        """Loopback-only Host/Origin guard (127.0.0.1 or localhost, port)."""
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in (
            "127.0.0.1:%d" % port,
            "localhost:%d" % port,
        ):
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return origin.strip().lower() in (
            "http://127.0.0.1:%d" % port,
            "http://localhost:%d" % port,
        )

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status, text):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _method_not_allowed(self):
        self.send_response(405)
        self.send_header("Allow", "GET, POST")
        self.end_headers()
        self.wfile.write(b"Method Not Allowed")

    def _read_json_body(self):
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return None, "missing_content_length"
        try:
            length = int(length_header)
        except (TypeError, ValueError):
            return None, "bad_content_length"
        if length <= 0 or length > MAX_REQUEST_BODY:
            return None, "body_too_large"
        try:
            raw = self.rfile.read(length)
        except OSError:
            return None, "read_failed"
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, "invalid_json"
        if not isinstance(body, dict):
            return None, "invalid_json"
        return body, None

    def _handle_balance(self):
        api_key = read_api_key()
        if api_key is None:
            _log("balance: credential unavailable")
            self._send_json(
                200,
                {"is_available": False, "error": "credential_unavailable"},
            )
            return
        payload = fetch_filtered_balance(api_key)
        if payload is None:
            _log("balance: upstream unavailable")
            self._send_json(
                503,
                {"is_available": False, "error": "balance_unavailable"},
            )
            return
        _log("balance: ok")
        self._send_json(200, payload)

    def _handle_worker_status(self):
        status = get_worker_status()
        try:
            unified_store = _get_unified_store()
        except Exception:
            unified_store = None
        self._send_json(200, _worker_status_with_unified(status, unified_store))

    def _handle_tasks(self):
        self._send_json(200, _get_store().snapshot())

    def _handle_v1_status(self):
        try:
            store = _get_unified_store()
            payload = store.status()
            active_tasks, latest, other_active_count = _v1_activity_merge(store)
            payload["active_tasks"] = active_tasks
            payload["latest_active"] = latest
            payload["other_active_count"] = other_active_count
            payload["low_balance_alerts"] = []
            try:
                payload["low_balance_alerts"] = _low_balance_alerts(
                    _get_accounting_coordinator()
                )
            except Exception:
                pass
            self._send_json(200, payload)
        except Exception:
            self._send_json(503, {"ok": False, "error": "unified_unavailable"})

    def _handle_v1_tasks(self):
        try:
            query = parse_qs(urlparse(self.path).query)
            source_id = (query.get("source_id") or [""])[0].strip() or None
            account_id = (query.get("account_id") or [""])[0].strip() or None
            raw_status = (query.get("status") or [""])[0].strip() or None
            statuses = None
            if raw_status is not None:
                statuses = [
                    part.strip()
                    for part in raw_status.split(",")
                    if part.strip()
                ]
                if not statuses or any(
                    item not in ("queued", "running", "ended", "cancelled")
                    for item in statuses
                ):
                    self._send_json(400, {"ok": False, "error": "invalid_status"})
                    return
            try:
                limit = int((query.get("limit") or [""])[0].strip() or 1000)
            except ValueError:
                limit = 1000
            limit = max(1, min(limit, 2000))
            try:
                offset = int((query.get("offset") or [""])[0].strip() or 0)
            except ValueError:
                offset = 0
            offset = max(0, min(offset, 100000))
            date_key = (query.get("date") or [""])[0].strip() or None
            tz_raw = (query.get("tz_offset") or [""])[0].strip() or None
            tz_offset = 0
            day_start = day_end = None
            if date_key is not None or tz_raw:
                if (
                    date_key is None
                    or (tz_raw is not None and re.fullmatch(r"[+-]?\d+", tz_raw) is None)
                ):
                    self._send_json(400, {"ok": False, "error": "invalid_date"})
                    return
                if tz_raw:
                    tz_offset = int(tz_raw)
                try:
                    day_start, day_end = local_day_bounds(date_key, tz_offset)
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_date"})
                    return
            store = _get_unified_store()
            tasks = store.list_tasks(
                source_id=source_id,
                account_id=account_id,
                status=statuses,
                limit=limit,
                offset=offset,
                day_start=day_start,
                day_end=day_end,
            )
            rows = [_v1_task_view(task, store) for task in tasks]
            total = store.count_tasks(
                source_id=source_id,
                account_id=account_id,
                status=statuses,
                day_start=day_start,
                day_end=day_end,
            )
            if (
                day_start is None
                and (statuses is None or statuses == ["running"])
                and source_id in (None, "codex-worker")
                and account_id in (None, LEGACY_EVENT_ACCOUNT_ID)
            ):
                live_row = _v1_live_worker_task_row(store)
                if live_row is not None:
                    # 与 /api/v1/status 的 latest_active 语义一致：检测到的
                    # Worker 进程视为最新活跃单元，排在列表头部后再套用 limit。
                    rows.insert(0, live_row)
                    rows = rows[:limit]
            payload = {
                "ok": True,
                "generated_at": _now().isoformat(),
                "tasks": rows,
                "total": int(total),
                "has_more": bool(offset + len(rows) < total),
                "date": date_key,
                "tz_offset": tz_offset,
            }
            self._send_json(200, payload)
        except Exception:
            self._send_json(503, {"ok": False, "error": "unified_unavailable"})

    def _handle_v1_accounts(self):
        try:
            coordinator = _get_accounting_coordinator()
            self._send_json(
                200,
                {
                    "ok": True,
                    "generated_at": _now().isoformat(),
                    "accounts": coordinator.accounts_view(),
                    "balance_pools": coordinator.balance_pools_view(),
                    "low_balance_alerts": _low_balance_alerts(coordinator),
                },
            )
        except Exception:
            self._send_json(503, {"ok": False, "error": "unified_unavailable"})

    def _handle_v1_balance_pool_refresh(self, pool_id):
        try:
            result = _get_accounting_coordinator().refresh_pool(pool_id)
            if result.get("reason") == "unknown_pool":
                self._send_json(404, {"ok": False, "error": "unknown_pool"})
                return
            self._send_json(200, result)
        except Exception:
            self._send_json(503, {"ok": False, "error": "unified_unavailable"})

    def _handle_v1_account_refresh(self, account_id):
        try:
            result = _get_accounting_coordinator().refresh_account(account_id)
            if result.get("reason") == "unknown_account":
                self._send_json(404, {"ok": False, "error": "unknown_account"})
                return
            self._send_json(200, result)
        except Exception:
            self._send_json(503, {"ok": False, "error": "unified_unavailable"})

    def _handle_v1_sources(self):
        try:
            payload = {
                "ok": True,
                "generated_at": _now().isoformat(),
                "sources": _get_unified_store().list_sources(),
            }
            self._send_json(200, payload)
        except Exception:
            self._send_json(503, {"ok": False, "error": "unified_unavailable"})

    def _handle_v1_event(self, event_type):
        if not _ingress_token_ok(self.headers.get(V1_EVENT_TOKEN_HEADER)):
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        body, error = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": error})
            return
        handlers = {
            "tasks/start": lambda store, event: store.task_start(event),
            "tasks/end": lambda store, event: store.task_end(event),
            "requests/start": lambda store, event: store.request_start(event),
            "requests/end": lambda store, event: store.request_end(event),
            "sources/heartbeat": lambda store, event: store.source_heartbeat(event),
        }
        try:
            result = handlers[event_type](_get_unified_store(), body)
            if (
                event_type in ("tasks/start", "tasks/end")
                and not result.get("duplicate")
            ):
                task_id = result.get("task_id")
                if task_id:
                    try:
                        coordinator = _get_accounting_coordinator()
                        if event_type == "tasks/start":
                            coordinator.on_task_start(task_id)
                        else:
                            coordinator.on_task_end(task_id)
                    except Exception:
                        _log("accounting coordination skipped")
            self._send_json(200, result)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_event"})
        except Exception:
            self._send_json(503, {"ok": False, "error": "unified_unavailable"})

    def _handle_monitor_presence(self):
        self._send_json(200, {"open": _monitor_presence.is_open()})

    def _handle_monitor_presence_heartbeat(self):
        body, error = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": error})
            return
        if not _monitor_presence.heartbeat(body.get("token")):
            self._send_json(400, {"ok": False, "error": "invalid_request"})
            return
        self._send_json(200, {"ok": True})

    def _handle_monitor_presence_close(self):
        body, error = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": error})
            return
        if not _monitor_presence.close(body.get("token")):
            self._send_json(400, {"ok": False, "error": "invalid_request"})
            return
        self._send_json(200, {"ok": True})

    def _handle_events(self):
        body, error = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": error})
            return
        event_type = body.get("type")
        store = _get_store()
        try:
            if event_type == "start":
                result = store.apply_start_event(body)
            elif event_type == "end":
                result = store.apply_end_event(body)
            else:
                self._send_json(400, {"ok": False, "error": "invalid_event_type"})
                return
            _log("event accepted")
            self._send_json(200, result)
        except ValueError:
            _log("event rejected")
            self._send_json(400, {"ok": False, "error": "invalid_event"})

    def _handle_acquire(self):
        body, error = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": error})
            return
        try:
            self._send_json(200, _get_store().acquire(body))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_request"})

    def _handle_release(self):
        body, error = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": error})
            return
        try:
            self._send_json(200, _get_store().release(body.get("run_id")))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_request"})

    def _handle_heartbeat(self):
        body, error = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": error})
            return
        try:
            self._send_json(200, _get_store().heartbeat(body))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_request"})

    def _handle_slot_status(self):
        query = parse_qs(urlparse(self.path).query)
        run_id = (query.get("run_id") or [""])[0]
        try:
            self._send_json(200, _get_store().slot_status(run_id))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_request"})

    def _serve_static(self, path):
        target = resolve_static_path(path)
        if target is None:
            self._send_text(404, "Not Found")
            return
        try:
            with open(target, "rb") as handle:
                body = handle.read()
        except OSError:
            self._send_text(404, "Not Found")
            return
        self.send_response(200)
        self.send_header("Content-Type", STATIC_FILES[os.path.basename(target)])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._origin_allowed():
            self._send_text(403, "Forbidden")
            return
        path = urlparse(self.path).path
        if path == "/api/balance":
            self._handle_balance()
            return
        if path == "/api/worker-status":
            self._handle_worker_status()
            return
        if path == "/api/monitor-presence":
            self._handle_monitor_presence()
            return
        if path == "/api/tasks":
            self._handle_tasks()
            return
        if path == "/api/v1/status":
            self._handle_v1_status()
            return
        if path == "/api/v1/tasks":
            self._handle_v1_tasks()
            return
        if path == "/api/v1/accounts":
            self._handle_v1_accounts()
            return
        if path == "/api/v1/sources":
            self._handle_v1_sources()
            return
        if path == "/api/slots/status":
            self._handle_slot_status()
            return
        if path.startswith("/api/"):
            self._send_json(404, {"error": "not_found"})
            return
        self._serve_static(path)

    def do_HEAD(self):
        self._method_not_allowed()

    def do_POST(self):
        if not self._origin_allowed():
            self._send_text(403, "Forbidden")
            return
        path = urlparse(self.path).path
        if path == "/api/events":
            self._handle_events()
            return
        if path == "/api/v1/tasks/start":
            self._handle_v1_event("tasks/start")
            return
        if path == "/api/v1/tasks/end":
            self._handle_v1_event("tasks/end")
            return
        if path == "/api/v1/requests/start":
            self._handle_v1_event("requests/start")
            return
        if path == "/api/v1/requests/end":
            self._handle_v1_event("requests/end")
            return
        if path == "/api/v1/sources/heartbeat":
            self._handle_v1_event("sources/heartbeat")
            return
        refresh_match = _ACCOUNT_REFRESH_PATH_RE.match(path)
        if refresh_match is not None:
            self._handle_v1_account_refresh(unquote(refresh_match.group(1)))
            return
        pool_refresh_match = _BALANCE_POOL_REFRESH_PATH_RE.match(path)
        if pool_refresh_match is not None:
            self._handle_v1_balance_pool_refresh(
                unquote(pool_refresh_match.group(1))
            )
            return
        if path == "/api/monitor-presence/heartbeat":
            self._handle_monitor_presence_heartbeat()
            return
        if path == "/api/monitor-presence/close":
            self._handle_monitor_presence_close()
            return
        if path == "/api/slots/acquire":
            self._handle_acquire()
            return
        if path == "/api/slots/release":
            self._handle_release()
            return
        if path == "/api/slots/heartbeat":
            self._handle_heartbeat()
            return
        if path.startswith("/api/"):
            self._send_json(404, {"error": "not_found"})
            return
        self._send_text(404, "Not Found")

    def do_PUT(self):
        self._method_not_allowed()

    def do_DELETE(self):
        self._method_not_allowed()

    def do_PATCH(self):
        self._method_not_allowed()

    def do_OPTIONS(self):
        self._method_not_allowed()

    def do_CONNECT(self):
        self._method_not_allowed()

    def do_TRACE(self):
        self._method_not_allowed()


class _IdleRefreshGate:
    """Defer the first background idle refresh for the full startup grace.

    At service start every account has no balance snapshot yet, so
    BalanceScheduler would treat it as immediately due and the first 5-second
    loop cycle would call ``idle_tick``, touching the real Keychain and the
    balance network.  This gate withholds idle refresh checks until a full
    ``interval_seconds`` (default 600) has elapsed since the background thread
    started, then re-arms for the same interval so short loop cycles never
    repeat the check.  Per-account 10-minute spacing continues to be enforced
    by BalanceScheduler inside ``AccountingCoordinator.idle_tick``.

    ``clock`` is injectable (default ``time.monotonic``) so self-checks can
    prove the 0/599/600-second behavior without sleeping.
    """

    def __init__(
        self,
        clock=time.monotonic,
        interval_seconds=IDLE_REFRESH_GRACE_SECONDS,
    ):
        if not callable(clock):
            raise TypeError("clock must be callable")
        interval = float(interval_seconds)
        if interval <= 0:
            raise ValueError("interval_seconds must be positive")
        self._clock = clock
        self._interval = interval
        self._next_allowed_at = clock() + interval

    def due(self):
        """True once per interval; the first interval starts at gate creation."""
        now = self._clock()
        if now < self._next_allowed_at:
            return False
        self._next_allowed_at = now + self._interval
        return True


def _run_background_maintenance(store, idle_gate):
    """Run one background maintenance pass; failures stay isolated.

    Returns True when an idle refresh check was actually invoked.
    """
    try:
        store.sweep()
        imported = store.import_pending()
        if imported:
            _log("imported %d pending event(s)" % imported)
    except Exception:
        _log("background maintenance failed")
    try:
        _get_unified_store().sweep()
    except Exception:
        _log("unified maintenance failed")
    ran_idle = False
    try:
        if idle_gate.due():
            _get_accounting_coordinator().idle_tick()
            ran_idle = True
    except Exception:
        _log("accounting maintenance failed")
    return ran_idle


def _background_loop(store, idle_gate=None):
    if idle_gate is None:
        idle_gate = _IdleRefreshGate()
    while True:
        time.sleep(5)
        _run_background_maintenance(store, idle_gate)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="DeepSeek Worker Monitor local backend (loopback only)"
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="bind address (only 127.0.0.1 is accepted)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="bind port (default: %(default)s)",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="override the monitor data directory (same override the runner honors)",
    )
    parser.add_argument(
        "--max-slots",
        type=int,
        default=None,
        help="global worker concurrency limit (default: 3)",
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="run focused in-process tests and exit",
    )
    args = parser.parse_args(argv)

    if args.self_check:
        return run_self_check()

    if args.host != DEFAULT_HOST:
        print("host must be exactly 127.0.0.1", file=sys.stderr)
        return 2
    if not 1 <= args.port <= 65535:
        print("port must be between 1 and 65535", file=sys.stderr)
        return 2
    if args.data_dir:
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = args.data_dir
    if args.max_slots is not None:
        os.environ["DEEPSEEK_WORKER_MAX_SLOTS"] = str(args.max_slots)

    store = _get_store()
    _get_unified_store()
    try:
        _get_accounting_coordinator()
    except Exception as exc:
        # 非法共享池成员等配置错误必须在启动时明确拒绝，不能带病继续。
        print(
            "accounting coordinator unavailable: %s" % exc,
            file=sys.stderr,
        )
        return 1
    store.import_pending()
    try:
        server = ThreadingHTTPServer((args.host, args.port), MonitorHandler)
    except OSError:
        print("could not bind server", file=sys.stderr)
        return 1

    server.daemon_threads = True
    worker = threading.Thread(
        target=_background_loop,
        args=(store,),
        name="monitor-maintenance",
        daemon=True,
    )
    worker.start()
    _log("started on http://127.0.0.1:%d/" % args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        _log("stopped")
    return 0


class _FakeBalanceFetcher:
    """Deterministic balance snapshot source used by --self-check."""

    def __init__(self, totals):
        self.totals = list(totals)
        self.calls = 0

    def __call__(self):
        total = self.totals[min(self.calls, len(self.totals) - 1)]
        self.calls += 1
        if total is None:
            return {
                "ok": False,
                "reason": "fake_failure",
                "payload": None,
            }
        return {
            "ok": True,
            "reason": None,
            "payload": {
                "is_available": True,
                "balances": [
                    {
                        "currency": "CNY",
                        "total_balance": str(total),
                        "granted_balance": "0",
                        "topped_up_balance": str(total),
                    }
                ],
                "fetched_at": _now().isoformat(),
            },
        }


def _event_start(run_id, started_at, **extra):
    event = {
        "type": "start",
        "run_id": run_id,
        "started_at": started_at,
        "model": "deepseek-v4-flash",
        "reasoning": "max",
        "task_summary": "brief for " + run_id,
    }
    event.update(extra)
    return event


def _event_end(run_id, ended_at, **extra):
    event = {
        "type": "end",
        "run_id": run_id,
        "ended_at": ended_at,
        "exit_status": "success",
        "exit_code": 0,
    }
    event.update(extra)
    return event


def _call_handler(method, path, body=None, headers=None):
    """Drive one MonitorHandler request without binding a socket."""
    handler = MonitorHandler.__new__(MonitorHandler)
    handler.command = method
    handler.path = path
    handler.requestline = "%s %s HTTP/1.1" % (method, path)
    handler.request_version = "HTTP/1.1"
    handler.protocol_version = "HTTP/1.1"
    request_headers = email.message.Message()
    if headers:
        for key, value in headers.items():
            request_headers[key] = value
    if "Host" not in request_headers:
        request_headers["Host"] = "127.0.0.1:4174"
    payload = b""
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if "Content-Type" not in request_headers:
            request_headers["Content-Type"] = "application/json"
        if "Content-Length" not in request_headers:
            request_headers["Content-Length"] = str(len(payload))
    handler.headers = request_headers
    handler.rfile = io.BytesIO(payload)
    handler.wfile = io.BytesIO()
    handler.server = types.SimpleNamespace(server_address=("127.0.0.1", 4174))
    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    else:
        raise AssertionError("unexpected test method %s" % method)
    raw = handler.wfile.getvalue()
    head, _, body_bytes = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0]
    status_code = int(status_line.split(b" ", 2)[1])
    parsed = None
    if body_bytes:
        try:
            parsed = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = None
    return status_code, parsed


class _FakeAccountingCoordinator:
    """Handler-test coordinator: records lifecycle calls, returns views."""

    def __init__(self):
        self.calls = []
        self.views = []

    def on_task_start(self, task_id, now=None):
        self.calls.append(("start", task_id))
        return {"ok": True, "task_id": task_id}

    def on_task_end(self, task_id, now=None):
        self.calls.append(("end", task_id))
        return {"ok": True, "task_id": task_id}

    def refresh_account(
        self, account_id, now=None, reason="manual", task_group_id=None
    ):
        self.calls.append(("refresh", account_id))
        return {"ok": True, "account_id": account_id, "entries": []}

    def refresh_pool(
        self, pool_id, now=None, reason="manual", task_group_id=None
    ):
        self.calls.append(("refresh_pool", pool_id))
        return {"ok": True, "pool_id": pool_id, "entries": []}

    def balance_pools_view(self):
        return []

    def accounts_view(self):
        return list(self.views)

    def idle_tick(self, now=None):
        self.calls.append(("idle",))
        return {"ok": True}

    @property
    def accounts(self):
        return []


class _FakeKeychainReader:
    def __init__(self, secret="sk-monitor-test-secret-9f3c2a71"):
        self._secret = secret
        self.calls = []

    def read(self, service, account):
        self.calls.append((service, account))
        return KeychainCredential(self._secret)


class _FakeBalanceProvider:
    provider = "deepseek"

    def __init__(self, balances=None, failures=None):
        self._balances = {
            key: list(value) for key, value in (balances or {}).items()
        }
        self._failures = dict(failures or {})
        self.calls = []

    def fetch(self, account, keychain, now=None):
        self.calls.append(account.account_id)
        if account.account_id in self._failures:
            category, reason = self._failures[account.account_id]
            return BalanceResult(
                account_id=account.account_id,
                provider=account.provider,
                entries=(),
                fetched_at=None,
                ok=False,
                error_category=category,
                stale=False,
                reason=reason,
            )
        queue = self._balances.get(account.account_id) or []
        if not queue:
            raise AssertionError(
                "no fake balance queued for %s" % account.account_id
            )
        entries = tuple(
            BalanceEntry(currency, Decimal(str(balance)), True)
            for currency, balance in queue.pop(0)
        )
        return BalanceResult(
            account_id=account.account_id,
            provider=account.provider,
            entries=entries,
            fetched_at=None,
            ok=True,
            error_category=ERROR_CATEGORY_OK,
            stale=False,
            reason=None,
        )


def run_self_check():
    """Focused in-process tests; no network, no credentials, no real state."""
    checks = []

    def check(name, function):
        checks.append((name, function))

    def make_store(data_dir, **kwargs):
        return MonitorStore(
            data_dir,
            balance_fetcher=kwargs.pop("balance_fetcher", _FakeBalanceFetcher([None])),
            thread_lookup=kwargs.pop("thread_lookup", lambda thread_id: None),
            **kwargs
        )

    check("event round-trip persists and restores", lambda: _test_roundtrip(make_store))
    check(
        "overlap group shares duration-weighted delta",
        lambda: _test_overlap_allocation(make_store),
    )
    check(
        "non-overlap tasks form separate groups",
        lambda: _test_separate_groups(make_store),
    )
    check(
        "balance increase stays unaccountable",
        lambda: _test_balance_increase(make_store),
    )
    check(
        "missing start snapshot stays unaccountable",
        lambda: _test_missing_snapshot(make_store),
    )
    check(
        "30-day cleanup keeps running tasks",
        lambda: _test_cleanup(make_store),
    )
    check(
        "project-aware 3-slot scheduler queues correctly",
        lambda: _test_scheduler(make_store),
    )
    check(
        "lease expiry releases slots after restart sweep",
        lambda: _test_lease_expiry(make_store),
    )
    check(
        "read-only thread title lookup",
        lambda: _test_thread_lookup(make_store),
    )
    check(
        "pending events are imported after downtime",
        lambda: _test_pending_import(make_store),
    )
    check(
        "display_task hides internal brief and logs stay clean",
        lambda: _test_privacy(make_store),
    )
    check(
        "static path traversal is rejected",
        lambda: _test_static_paths(),
    )
    check(
        "monitor page presence expires safely",
        lambda: _test_monitor_presence(),
    )
    check(
        "v1 task/request/source routes and unified status",
        lambda: _test_v1_routes(),
    )
    check(
        "v1 status merges live DeepSeek Worker and deduplicates codex-worker tasks",
        lambda: _test_v1_status_worker_merge(),
    )
    check(
        "v1 tasks merge live DeepSeek Worker with filters, liveness, and dedupe",
        lambda: _test_v1_tasks_live_worker_merge(),
    )
    check(
        "old events dual-write idempotently into unified store",
        lambda: _test_old_event_dual_write(),
    )
    check(
        "legacy state.json import is read-only and idempotent",
        lambda: _test_legacy_state_import(),
    )
    check(
        "worker process detection accepts -p and --profile spellings",
        lambda: _test_worker_profile_detection(),
    )
    check(
        "unified active tasks project worker-status active",
        lambda: _test_unified_active_projection(),
    )
    check(
        "accounting coordinator production defaults",
        _test_accounting_production_defaults,
    )
    check(
        "v1 accounts view and refresh endpoint",
        _test_v1_accounts_and_refresh,
    )
    check(
        "v1 shared balance pool single card and single refresh",
        _test_v1_balance_pools,
    )
    check(
        "startup rejects illegal shared pool members",
        _test_main_rejects_illegal_pool,
    )
    check(
        "v1 task boundaries coordinate once and replay is idempotent",
        _test_v1_boundary_coordination,
    )
    check(
        "old events coordinate as codex-deepseek account",
        _test_old_event_codex_account_coordination,
    )
    check(
        "idle tick refreshes only after 10 minutes",
        _test_idle_10min,
    )
    check(
        "startup idle gate waits 600s and never repeats on short cycles",
        _test_idle_startup_gate,
    )
    check(
        "background idle grace avoids Keychain/balance before 600s",
        _test_background_idle_grace_no_network,
    )
    check(
        "background maintenance failures stay isolated",
        _test_background_maintenance_failure_isolation,
    )
    check(
        "account refresh failures are isolated",
        _test_account_failure_isolation,
    )
    check(
        "low balance alerts surface on v1 accounts",
        _test_low_balance_alerts,
    )
    check(
        "ingress token permissions, reuse, and rejection",
        _test_ingress_token_permissions_reuse_reject,
    )
    check(
        "host/origin allowlist rejects foreign requests",
        _test_host_origin_guard,
    )
    check(
        "v1 tasks support source/account/status filters",
        _test_v1_task_filters,
    )
    check(
        "v1 tasks enforce day-bounded date filters and pagination",
        _test_v1_task_day_filters,
    )
    check(
        "v1 tasks attach read-only usage and cost views",
        _test_v1_task_usage_and_cost_views,
    )

    failed = 0
    for name, function in checks:
        try:
            function()
            print("PASS  " + name)
        except Exception as exc:  # noqa: BLE001 - self-check reports any failure
            failed += 1
            print("FAIL  %s: %s" % (name, exc))
    total = len(checks)
    print("%d/%d self-checks passed" % (total - failed, total))
    return 1 if failed else 0


def _test_roundtrip(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        store = make_store(data_dir)
        store.apply_start_event(
            _event_start(
                "r1",
                "2026-08-07T01:00:00Z",
                thread_id="t-1",
                display_task="中文任务说明",
            )
        )
        store.apply_end_event(
            _event_end("r1", "2026-08-07T01:05:00Z", exit_status="failure", exit_code=1)
        )
        first = store.snapshot()
        assert len(first["history"]) == 1, "history should contain one task"
        item = first["history"][0]
        assert item["display"] == "中文任务说明"
        assert item["exit_status"] == "failure" and item["exit_code"] == 1
        assert item["thread_title"] is None
        assert item["elapsed_seconds"] == 300.0

        reloaded = make_store(data_dir)
        second = reloaded.snapshot()
        assert second["history"] == first["history"], "state did not survive reload"


def _test_overlap_allocation(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        fetcher = _FakeBalanceFetcher(["100.00", "95.00"])
        store = make_store(data_dir, balance_fetcher=fetcher)
        store.apply_start_event(_event_start("r1", "2026-08-07T10:00:00Z"))
        store.apply_start_event(_event_start("r2", "2026-08-07T10:05:00Z"))
        store.apply_end_event(_event_end("r2", "2026-08-07T10:15:00Z"))
        store.apply_end_event(_event_end("r1", "2026-08-07T10:20:00Z"))
        assert fetcher.calls == 2, "start + end snapshot expected"
        snapshot = store.snapshot()
        tasks = {item["run_id"]: item for item in snapshot["history"]}
        assert tasks["r1"]["cost_status"] == "settled"
        assert tasks["r2"]["cost_status"] == "settled"
        assert abs(tasks["r1"]["estimated_consumption"] - 10.0 / 3.0) < 0.001
        assert abs(tasks["r2"]["estimated_consumption"] - 5.0 / 3.0) < 0.001
        total = tasks["r1"]["estimated_consumption"] + tasks["r2"]["estimated_consumption"]
        assert abs(total - 5.0) < 0.001, "shares must sum to group delta"
        assert tasks["r1"]["group_delta"] == 5.0


def _test_separate_groups(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        fetcher = _FakeBalanceFetcher(["100.00", "99.00", "98.00", "97.00"])
        store = make_store(data_dir, balance_fetcher=fetcher)
        store.apply_start_event(_event_start("r1", "2026-08-07T10:00:00Z"))
        store.apply_end_event(_event_end("r1", "2026-08-07T10:05:00Z"))
        store.apply_start_event(_event_start("r2", "2026-08-07T10:10:00Z"))
        store.apply_end_event(_event_end("r2", "2026-08-07T10:15:00Z"))
        assert fetcher.calls == 4, "two groups need 2+2 snapshots"
        snapshot = store.snapshot()
        tasks = {item["run_id"]: item for item in snapshot["history"]}
        assert tasks["r1"]["estimated_consumption"] == 1.0
        assert tasks["r2"]["estimated_consumption"] == 1.0


def _test_balance_increase(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        fetcher = _FakeBalanceFetcher(["100.00", "105.00"])
        store = make_store(data_dir, balance_fetcher=fetcher)
        store.apply_start_event(_event_start("r1", "2026-08-07T10:00:00Z"))
        store.apply_end_event(_event_end("r1", "2026-08-07T10:05:00Z"))
        item = store.snapshot()["history"][0]
        assert item["cost_status"] == "unavailable"
        assert item["cost_reason"] == "balance_increased"
        assert item["estimated_consumption"] is None


def _test_missing_snapshot(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        store = make_store(data_dir)
        store.apply_start_event(_event_start("r1", "2026-08-07T10:00:00Z"))
        store.apply_end_event(_event_end("r1", "2026-08-07T10:05:00Z"))
        item = store.snapshot()["history"][0]
        assert item["cost_status"] == "unavailable"
        assert item["cost_reason"] == "balance_start_unavailable"


def _test_cleanup(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        store = make_store(data_dir)
        old_start = (_now() - timedelta(days=31, hours=1)).isoformat()
        old_end = (_now() - timedelta(days=31)).isoformat()
        store.apply_start_event(_event_start("old", old_start))
        store.apply_end_event(_event_end("old", old_end))
        running_start = (_now() - timedelta(days=40)).isoformat()
        store.apply_start_event(_event_start("running", running_start))
        store.sweep()
        snapshot = store.snapshot()
        assert all(item["run_id"] != "old" for item in snapshot["history"])
        assert any(item["run_id"] == "running" for item in snapshot["current"])


def _test_scheduler(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        store = make_store(data_dir, max_slots=3)

        def acquire(run_id, project):
            return store.acquire({"run_id": run_id, "project_path": project})

        assert acquire("a", r"C:\proj\a")["granted"] is True
        assert acquire("b", r"C:\proj\b")["granted"] is True
        assert acquire("c", r"C:\proj\c")["granted"] is True
        d = acquire("d", r"C:\proj\d")
        assert d["granted"] is False and d["queue_reason"] == "waiting_slot"
        assert d["queue_position"] == 1
        e = acquire("e", r"C:\proj\a")
        assert e["granted"] is False and e["queue_reason"] == "waiting_same_project"
        assert e["queue_position"] == 2

        store.release("a")
        d_again = store.acquire({"run_id": "d", "project_path": r"C:\proj\d"})
        assert d_again["granted"] is True, "released slot must be reusable"
        e_again = store.acquire({"run_id": "e", "project_path": r"C:\proj\a"})
        assert e_again["granted"] is False and e_again["queue_reason"] == "waiting_slot"

        store.release("d")
        e_final = store.acquire({"run_id": "e", "project_path": r"C:\proj\a"})
        assert e_final["granted"] is True

        # A released slot frees both capacity and the same-project lock, so a
        # brand-new task from project a can now proceed after "e" releases.
        store.release("e")
        f = acquire("f", r"C:\proj\a")
        assert f["granted"] is True

        # The old run stays registered as running until its end event arrives.
        same = store.acquire({"run_id": "a", "project_path": r"C:\proj\a"})
        assert same["granted"] is True and same["status"] == "running"


def _test_lease_expiry(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        store = make_store(data_dir, max_slots=1)
        result = store.acquire(
            {"run_id": "r1", "project_path": r"C:\proj\x", "lease_seconds": 15}
        )
        assert result["granted"] is True
        store.sweep(now=_now() + timedelta(seconds=600))
        next_result = store.acquire(
            {"run_id": "r2", "project_path": r"C:\proj\y", "lease_seconds": 15}
        )
        assert next_result["granted"] is True, "expired lease must free the slot"


def _test_thread_lookup(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        db_path = os.path.join(data_dir, "state_5.sqlite")
        connection = sqlite3.connect(db_path)
        connection.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO threads (id, title) VALUES ('t-1', '我的对话标题')"
        )
        connection.commit()
        connection.close()
        lookup = make_thread_lookup([db_path])
        assert lookup("t-1") == "我的对话标题"
        assert lookup("t-missing") is None

        store = make_store(
            data_dir,
            thread_lookup=lookup,
            balance_fetcher=_FakeBalanceFetcher([None]),
        )
        store.apply_start_event(
            _event_start("r1", "2026-08-07T10:00:00Z", thread_id="t-1")
        )
        item = store.snapshot()["current"][0]
        assert item["thread_title"] == "我的对话标题"


def _test_pending_import(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        store = make_store(data_dir)
        event = _event_start(
            "r-pending",
            "2026-08-07T10:00:00Z",
            display_task="离线导入的中文任务",
        )
        path = os.path.join(store.pending_dir, "event-start-r-pending-1.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(event, handle, ensure_ascii=False)
        assert store.import_pending() == 1
        assert not os.path.exists(path)
        item = store.snapshot()["current"][0]
        assert item["display"] == "离线导入的中文任务"


def _test_privacy(make_store):
    with tempfile.TemporaryDirectory() as data_dir:
        sentinel = "SECRET_INTERNAL_BRIEF_7f2a"
        store = make_store(data_dir)
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            store.apply_start_event(
                _event_start(
                    "r1",
                    "2026-08-07T10:00:00Z",
                    task_summary=sentinel,
                    display_task="给用户看的中文说明",
                )
            )
        snapshot = store.snapshot()
        serialized = json.dumps(snapshot, ensure_ascii=False)
        assert sentinel not in serialized, "internal brief leaked into API payload"
        assert sentinel not in captured.getvalue(), "internal brief leaked into logs"


def _test_static_paths():
    assert resolve_static_path("/../app.js") is None
    assert resolve_static_path("/..%2fapp.js") is None
    assert resolve_static_path("/api") is None
    assert resolve_static_path("/app.js") is not None
    assert resolve_static_path("/") is not None


def _test_monitor_presence():
    now = [0.0]
    presence = MonitorPresence(ttl_seconds=10, clock=lambda: now[0])
    first = "a" * 16
    second = "b" * 16
    assert presence.is_open() is False
    assert presence.heartbeat(first) is True
    assert presence.is_open() is True
    assert presence.heartbeat(second) is True
    assert presence.close(first) is True
    assert presence.is_open() is True
    now[0] = 11.0
    assert presence.is_open() is False
    assert presence.heartbeat("too-short") is False


def _test_v1_routes():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "unified", "monitor.sqlite3"),
            sweep_on_open=False,
        )
        old_store = _LegacyMirrorMonitorStore(
            os.path.join(data_dir, "old"),
            balance_fetcher=_FakeBalanceFetcher([None]),
            thread_lookup=lambda thread_id: None,
            unified_store=unified,
        )
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        token = _get_ingress_token()
        fake_coordinator = _FakeAccountingCoordinator()
        token_headers = {"X-Whale-Monitor-Token": token}
        global _store, _unified_store, _accounting_coordinator, get_worker_status
        original_store, original_unified = _store, _unified_store
        original_coordinator = _accounting_coordinator
        original_status_fn = get_worker_status
        _store, _unified_store = old_store, unified
        _accounting_coordinator = fake_coordinator
        try:
            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/start",
                {
                    "event_id": "v1-ts-1",
                    "event_type": "tasks/start",
                    "source_id": "codex-worker",
                    "occurred_at": "2026-08-08T01:00:00Z",
                    "external_task_id": "run-v1",
                    "display_task": "v1任务",
                    "model": "deepseek-v4-flash",
                    "reasoning": "max",
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"] and not body["duplicate"]

            status, body = _call_handler(
                "POST",
                "/api/v1/requests/start",
                {
                    "event_id": "v1-rs-1",
                    "event_type": "requests/start",
                    "source_id": "codex-worker",
                    "external_task_id": "run-v1",
                    "external_request_id": "req-v1",
                    "model": "deepseek-v4-flash",
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"]

            status, body = _call_handler(
                "POST",
                "/api/v1/sources/heartbeat",
                {
                    "event_id": "v1-hb-1",
                    "event_type": "sources/heartbeat",
                    "source_id": "codex-worker",
                    "kind": "codex-worker",
                    "display_name": "Codex Worker",
                    "health": "ok",
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"]

            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200 and body["ok"]
            assert body["active_tasks"] == 1
            assert body["latest_active"]["external_task_id"] == "run-v1"
            assert body["other_active_count"] == 0
            assert body["low_balance_alerts"] == []

            status, body = _call_handler("GET", "/api/v1/tasks")
            assert status == 200 and body["ok"]
            assert len(body["tasks"]) == 1
            assert body["tasks"][0]["external_task_id"] == "run-v1"

            status, body = _call_handler("GET", "/api/v1/sources")
            assert status == 200 and body["ok"]
            assert any(
                source["source_id"] == "codex-worker" for source in body["sources"]
            )

            get_worker_status = lambda: {"is_available": True, "active": False}
            status, body = _call_handler("GET", "/api/worker-status")
            assert status == 200
            assert body["active"] is True and body["is_available"] is True

            status, body = _call_handler(
                "POST",
                "/api/v1/requests/end",
                {
                    "event_id": "v1-re-1",
                    "event_type": "requests/end",
                    "source_id": "codex-worker",
                    "external_task_id": "run-v1",
                    "external_request_id": "req-v1",
                    "ended_at": "2026-08-08T01:05:00Z",
                    "status": "ended",
                    "input_tokens": 10,
                    "output_tokens": 5,
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"]

            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/end",
                {
                    "event_id": "v1-te-1",
                    "event_type": "tasks/end",
                    "source_id": "codex-worker",
                    "external_task_id": "run-v1",
                    "ended_at": "2026-08-08T01:06:00Z",
                    "exit_status": "ok",
                    "exit_code": 0,
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"]

            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/start",
                {"event_id": "broken"},
                headers=token_headers,
            )
            assert status == 400 and body["ok"] is False

            status, body = _call_handler("GET", "/api/v1/nope")
            assert status == 404 and body["error"] == "not_found"

            status, body = _call_handler("GET", "/api/tasks")
            assert status == 200 and body["ok"] is True

            status, body = _call_handler(
                "POST",
                "/api/events",
                {
                    "type": "start",
                    "run_id": "run-old-http",
                    "started_at": "2026-08-08T02:00:00Z",
                    "display_task": "旧HTTP事件",
                },
            )
            assert status == 200 and body["ok"]
            unified_tasks = {
                task["external_task_id"]: task for task in unified.list_tasks()
            }
            assert unified_tasks["run-old-http"]["display_task"] == "旧HTTP事件"
        finally:
            get_worker_status = original_status_fn
            _accounting_coordinator = original_coordinator
            _store, _unified_store = original_store, original_unified
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_v1_status_worker_merge():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "unified", "monitor.sqlite3"),
            sweep_on_open=False,
        )
        old_store = _LegacyMirrorMonitorStore(
            os.path.join(data_dir, "old"),
            balance_fetcher=_FakeBalanceFetcher([None]),
            thread_lookup=lambda thread_id: None,
            unified_store=unified,
        )
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        token = _get_ingress_token()
        fake_coordinator = _FakeAccountingCoordinator()
        token_headers = {"X-Whale-Monitor-Token": token}
        global _store, _unified_store, _accounting_coordinator, get_worker_status
        original_store, original_unified = _store, _unified_store
        original_coordinator = _accounting_coordinator
        original_status_fn = get_worker_status
        _store, _unified_store = old_store, unified
        _accounting_coordinator = fake_coordinator
        worker_status = {
            "is_available": True,
            "active": True,
            "pid": 83961,
            "task_hint": "merge-test-brief",
        }
        get_worker_status = lambda: dict(worker_status)
        try:
            # 旧接口 active 而统一库无活动任务：v1 仍 active，且不泄露进程信息。
            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200 and body["ok"]
            assert body["active_tasks"] == 1
            assert body["other_active_count"] == 0
            latest = body["latest_active"]
            assert latest["status"] == "running"
            assert latest["source_id"] == "codex-worker"
            assert latest["account_id"] == "codex-deepseek"
            assert latest["pid"] == 83961
            assert set(latest) == {
                "task_id",
                "source_id",
                "account_id",
                "external_task_id",
                "status",
                "display_task",
                "model",
                "started_at",
                "ended_at",
                "pid",
            }
            serialized = json.dumps(body, ensure_ascii=False)
            assert "merge-test-brief" not in serialized
            assert "task_hint" not in serialized

            status, body = _call_handler("GET", "/api/worker-status")
            assert status == 200 and body["active"] is True
            assert body["pid"] == 83961

            # 其他来源任务与实时 Worker 并存：worker 仍作为最新活跃，
            # active_tasks 与 other_active_count 语义一致。
            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/start",
                {
                    "event_id": "merge-ts-hermes",
                    "event_type": "tasks/start",
                    "source_id": "hermes",
                    "account_id": "hermes-codex",
                    "external_task_id": "run-hermes",
                    "occurred_at": "2026-08-08T04:05:00Z",
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"]
            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200 and body["ok"]
            assert body["active_tasks"] == 2
            assert body["other_active_count"] == 1
            assert body["latest_active"]["pid"] == 83961
            assert body["latest_active"]["source_id"] == "codex-worker"

            # 统一库已有同一 Codex Worker 活动任务：必须去重，不再叠加合成行。
            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/start",
                {
                    "event_id": "merge-ts-codew",
                    "event_type": "tasks/start",
                    "source_id": "codex-worker",
                    "account_id": "codex-deepseek",
                    "external_task_id": "run-merge",
                    "occurred_at": "2026-08-08T04:10:00Z",
                    "display_task": "合并去重任务",
                    "pid": 83961,
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"]
            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200 and body["ok"]
            assert body["active_tasks"] == 2
            assert body["other_active_count"] == 1
            latest = body["latest_active"]
            assert latest["external_task_id"] == "run-merge"
            assert latest["display_task"] == "合并去重任务"
            assert "pid" not in latest
        finally:
            get_worker_status = original_status_fn
            _accounting_coordinator = original_coordinator
            _store, _unified_store = original_store, original_unified
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_v1_tasks_live_worker_merge():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "unified", "monitor.sqlite3"),
            sweep_on_open=False,
        )
        old_store = _LegacyMirrorMonitorStore(
            os.path.join(data_dir, "old"),
            balance_fetcher=_FakeBalanceFetcher([None]),
            thread_lookup=lambda thread_id: None,
            unified_store=unified,
        )
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        token = _get_ingress_token()
        fake_coordinator = _FakeAccountingCoordinator()
        token_headers = {"X-Whale-Monitor-Token": token}
        global _store, _unified_store, _accounting_coordinator, get_worker_status
        original_store, original_unified = _store, _unified_store
        original_coordinator = _accounting_coordinator
        original_status_fn = get_worker_status
        _store, _unified_store = old_store, unified
        _accounting_coordinator = fake_coordinator
        worker_status = {
            "is_available": True,
            "active": True,
            "pid": 88832,
            "task_hint": "LIVE-BRIEF-88832",
        }
        get_worker_status = lambda: dict(worker_status)
        try:
            # 实时列表：status 与 tasks 契约一致，合成行出现在当前任务中。
            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200 and body["ok"]
            assert body["active_tasks"] == 1
            assert body["latest_active"]["pid"] == 88832

            status, body = _call_handler("GET", "/api/v1/tasks")
            assert status == 200 and body["ok"]
            assert len(body["tasks"]) == 1
            live = body["tasks"][0]
            assert live["task_id"] is None
            assert live["source_id"] == "codex-worker"
            assert live["account_id"] == "codex-deepseek"
            assert live["status"] == "running"
            assert live["pid"] == 88832
            assert live["display_task"] == LIVE_WORKER_DISPLAY_TASK
            assert live["usage"]["request_count"] == 0
            assert live["cost"] is None
            serialized = json.dumps(body, ensure_ascii=False)
            assert "LIVE-BRIEF-88832" not in serialized
            assert "task_hint" not in serialized

            status, body = _call_handler(
                "GET", "/api/v1/tasks?status=running"
            )
            assert status == 200
            assert [t["pid"] for t in body["tasks"]] == [88832]

            # 筛选语义：只出现在 codex-worker / codex-deepseek / running。
            status, body = _call_handler(
                "GET", "/api/v1/tasks?source_id=codex-worker"
            )
            assert status == 200 and len(body["tasks"]) == 1
            status, body = _call_handler(
                "GET", "/api/v1/tasks?account_id=codex-deepseek"
            )
            assert status == 200 and len(body["tasks"]) == 1
            status, body = _call_handler(
                "GET", "/api/v1/tasks?status=queued"
            )
            assert status == 200 and body["tasks"] == []
            status, body = _call_handler(
                "GET", "/api/v1/tasks?status=ended"
            )
            assert status == 200 and body["tasks"] == []
            status, body = _call_handler(
                "GET", "/api/v1/tasks?source_id=hermes"
            )
            assert status == 200 and body["tasks"] == []
            status, body = _call_handler(
                "GET", "/api/v1/tasks?account_id=hermes-codex"
            )
            assert status == 200 and body["tasks"] == []

            # 合成行只读：不写入任何持久任务。
            assert unified.list_tasks() == []

            # 消失：进程退出后当前任务立即为空，不伪造历史。
            worker_status["active"] = False
            status, body = _call_handler("GET", "/api/v1/tasks")
            assert status == 200 and body["tasks"] == []
            status, body = _call_handler(
                "GET", "/api/v1/tasks?status=running"
            )
            assert status == 200 and body["tasks"] == []

            # 非法 PID 不合成。
            worker_status["active"] = True
            worker_status["pid"] = 0
            status, body = _call_handler("GET", "/api/v1/tasks")
            assert status == 200 and body["tasks"] == []
            worker_status["pid"] = 88832

            # 已有排队中的持久 codex-worker 任务同样去重（即使 status=running
            # 筛选会把排队行排除，也不能叠加合成行）。
            state_path = os.path.join(data_dir, "state.json")
            with open(state_path, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "schema_version": 1,
                        "updated_at": "2026-08-08T09:00:00+08:00",
                        "tasks": {
                            "run-queued": {
                                "status": "queued",
                                "started_at": "2026-08-08T09:00:00+08:00",
                                "display_task": "排队持久任务",
                            }
                        },
                        "balance_records": {},
                    },
                    handle,
                    ensure_ascii=False,
                )
            imported = unified.import_legacy_state(state_path)
            assert imported["ok"] and imported["imported"] is True
            status, body = _call_handler(
                "GET", "/api/v1/tasks?status=running"
            )
            assert status == 200 and body["tasks"] == []
            status, body = _call_handler("GET", "/api/v1/tasks")
            assert status == 200
            assert [t["status"] for t in body["tasks"]] == ["queued"]
            assert all(t.get("pid") is None for t in body["tasks"])
            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200 and body["active_tasks"] == 1
            assert "pid" not in body["latest_active"]

            # 持久任务结束后，实时 Worker 重新出现在当前任务中。
            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/end",
                {
                    "event_id": "live-te-queued",
                    "event_type": "tasks/end",
                    "source_id": "codex-worker",
                    "account_id": "codex-deepseek",
                    "external_task_id": "run-queued",
                    "occurred_at": "2026-08-08T09:05:00Z",
                    "ended_at": "2026-08-08T09:05:00Z",
                    "exit_status": "ok",
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"]
            status, body = _call_handler(
                "GET", "/api/v1/tasks?status=running"
            )
            assert status == 200
            assert [t["pid"] for t in body["tasks"]] == [88832]

            # 持久运行任务优先并去重：不再叠加合成行。
            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/start",
                {
                    "event_id": "live-ts-1",
                    "event_type": "tasks/start",
                    "source_id": "codex-worker",
                    "account_id": "codex-deepseek",
                    "external_task_id": "run-persist",
                    "occurred_at": "2026-08-08T08:00:00Z",
                    "display_task": "持久任务优先",
                    "pid": 88832,
                },
                headers=token_headers,
            )
            assert status == 200 and body["ok"]
            status, body = _call_handler("GET", "/api/v1/tasks")
            assert status == 200
            assert {t["external_task_id"] for t in body["tasks"]} == {
                "run-persist",
                "run-queued",
            }
            assert all(t.get("task_id") is not None for t in body["tasks"])
            assert all(
                t.get("display_task") != LIVE_WORKER_DISPLAY_TASK
                for t in body["tasks"]
            )
            status, body = _call_handler(
                "GET", "/api/v1/tasks?status=running"
            )
            assert status == 200
            assert [t["external_task_id"] for t in body["tasks"]] == [
                "run-persist"
            ]
            assert body["tasks"][0]["pid"] == 88832
            assert body["tasks"][0]["display_task"] == "持久任务优先"
            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200 and body["active_tasks"] == 1
            assert body["latest_active"]["external_task_id"] == "run-persist"
        finally:
            get_worker_status = original_status_fn
            _accounting_coordinator = original_coordinator
            _store, _unified_store = original_store, original_unified
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_old_event_dual_write():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "unified", "monitor.sqlite3"),
            sweep_on_open=False,
        )
        fake_coordinator = _FakeAccountingCoordinator()
        store = _LegacyMirrorMonitorStore(
            os.path.join(data_dir, "old"),
            balance_fetcher=_FakeBalanceFetcher([None]),
            thread_lookup=lambda thread_id: None,
            unified_store=unified,
            coordinator=fake_coordinator,
        )
        start = _event_start(
            "run-mirror",
            "2026-08-08T02:00:00Z",
            display_task="双写任务",
            thread_id="thr-mirror",
        )
        first = store.apply_start_event(dict(start))
        second = store.apply_start_event(dict(start))
        assert first["ok"] and not first.get("duplicate")
        assert second["ok"] and second["duplicate"]
        end = _event_end(
            "run-mirror",
            "2026-08-08T02:05:00Z",
            exit_status="failure",
            exit_code=1,
        )
        store.apply_end_event(dict(end))
        store.apply_end_event(dict(end))

        tasks = unified.list_tasks()
        assert len(tasks) == 1, "replayed legacy events must not duplicate rows"
        task = tasks[0]
        assert task["source_id"] == "codex-worker"
        assert task["external_task_id"] == "run-mirror"
        assert task["account_id"] == "codex-deepseek"
        assert task["session_id"] == "thr-mirror"
        assert task["display_task"] == "双写任务"
        assert task["status"] == "ended"
        assert task["exit_status"] == "failure" and task["exit_code"] == 1
        assert fake_coordinator.calls == [
            ("start", "codex-worker:run-mirror"),
            ("end", "codex-worker:run-mirror"),
        ]

        old_snapshot = store.snapshot()
        assert len(old_snapshot["history"]) == 1, "legacy store behavior changed"


def _test_legacy_state_import():
    with tempfile.TemporaryDirectory() as data_dir:
        db_path = os.path.join(data_dir, "unified", "monitor.sqlite3")
        state_path = os.path.join(data_dir, "state.json")
        fixture = {
            "schema_version": 1,
            "updated_at": "2026-08-08T10:00:00+08:00",
            "tasks": {
                "run-a": {
                    "status": "ended",
                    "started_at": "2026-01-01T01:00:00+08:00",
                    "ended_at": "2026-01-01T02:00:00+08:00",
                    "display_task": "旧任务A",
                    "thread_id": "thr-a",
                    "exit_status": "ok",
                    "exit_code": 0,
                    "api_key": "sk-import-secret",
                },
                "run-b": {
                    "status": "running",
                    "started_at": "2026-08-08T09:00:00+08:00",
                    "display_task": "旧任务B",
                },
            },
            "balance_records": {
                "run-a": {
                    "start": {
                        "ok": True,
                        "reason": None,
                        "payload": {
                            "balances": [
                                {
                                    "currency": "CNY",
                                    "total_balance": "10.0",
                                }
                            ]
                        },
                    }
                }
            },
        }
        with open(state_path, "w", encoding="utf-8") as handle:
            json.dump(fixture, handle, ensure_ascii=False)

        store = _UnifiedStoreAdapter(db_path, sweep_on_open=False)
        before_bytes = open(state_path, "rb").read()
        before_mtime = os.stat(state_path).st_mtime_ns
        result = store.import_legacy_state(state_path)
        assert result["ok"] and result["imported"]
        assert result["tasks"] == 2 and result["balance_snapshots"] == 1

        tasks = {task["external_task_id"]: task for task in store.list_tasks()}
        assert set(tasks) == {"run-a", "run-b"}
        assert tasks["run-a"]["status"] == "ended"
        assert tasks["run-b"]["status"] == "running"
        assert tasks["run-a"]["display_task"] == "旧任务A"
        assert tasks["run-a"]["session_id"] == "thr-a"

        again = store.import_legacy_state(state_path)
        assert again["ok"] and again["skipped"] is True
        assert len(store.list_tasks()) == 2

        after_bytes = open(state_path, "rb").read()
        after_mtime = os.stat(state_path).st_mtime_ns
        assert before_bytes == after_bytes, "state.json content changed"
        assert before_mtime == after_mtime, "state.json mtime changed"
        serialized = json.dumps(store.list_tasks(), ensure_ascii=False)
        assert "sk-import-secret" not in serialized, "secret leaked into unified DB"


def _test_worker_profile_detection():
    short = get_worker_status(
        lines=['4242 /usr/local/bin/codex exec -p deepseek --color never "brief"']
    )
    assert short["is_available"] is True and short["active"] is True
    assert short["pid"] == 4242
    long = get_worker_status(
        lines=[
            '4243 /usr/local/bin/codex exec --profile deepseek --color never "brief"'
        ]
    )
    assert long["is_available"] is True and long["active"] is True
    assert long["pid"] == 4243
    assert (
        get_worker_status(
            lines=["4244 codex exec -p deepseekx --color never x"]
        )["active"]
        is False
    )
    assert (
        get_worker_status(
            lines=["4245 codex exec --profile deepseek2 --color never x"]
        )["active"]
        is False
    )
    assert (
        get_worker_status(
            lines=["4246 /usr/bin/python3 monitor_server.py --self-check"]
        )["active"]
        is False
    )
    assert _worker_command_matches("codex exec -p deepseek --color never x")
    assert _worker_command_matches("codex exec --profile deepseek --color never x")
    assert _worker_command_matches("codex exec --profile=deepseek --color never x")
    assert not _worker_command_matches("codex exec -p other --color never x")
    assert not _worker_command_matches("python3 -c 'print(\"codex exec -p deepseek\")'")


def _test_unified_active_projection():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "unified", "monitor.sqlite3"),
            sweep_on_open=False,
        )
        inactive = {"is_available": True, "active": False}
        assert _worker_status_with_unified(inactive, unified)["active"] is False

        unified.task_start(
            {
                "event_id": "proj-ts-1",
                "event_type": "tasks/start",
                "source_id": "codex-worker",
                "external_task_id": "run-proj",
                "display_task": "投影任务",
            }
        )
        projected = _worker_status_with_unified(inactive, unified)
        assert projected["active"] is True
        assert projected["is_available"] is True

        process_active = {
            "is_available": True,
            "active": True,
            "pid": 99,
            "task_hint": "x",
        }
        unchanged = _worker_status_with_unified(process_active, unified)
        assert unchanged is process_active
        assert unchanged["pid"] == 99

        unified.task_end(
            {
                "event_id": "proj-te-1",
                "event_type": "tasks/end",
                "source_id": "codex-worker",
                "external_task_id": "run-proj",
                "ended_at": "2026-08-08T03:00:00Z",
                "exit_status": "ok",
            }
        )
        assert _worker_status_with_unified(inactive, unified)["active"] is False


def _test_accounting_production_defaults():
    with tempfile.TemporaryDirectory() as data_dir:
        global _store, _unified_store, _accounting_coordinator
        original_store, original_unified = _store, _unified_store
        original_coordinator = _accounting_coordinator
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        _store, _unified_store, _accounting_coordinator = None, None, None
        try:
            coordinator = _get_accounting_coordinator()
            assert coordinator is _get_accounting_coordinator()
            assert coordinator.store is _get_unified_store()
            assert os.path.isfile(os.path.join(data_dir, "accounts.json"))
            assert isinstance(coordinator.keychain, MacOSKeychainReader)
            assert isinstance(coordinator.balance_service, BalanceService)
            assert isinstance(
                coordinator.balance_service._providers.get("deepseek"),
                DeepSeekBalanceProvider,
            )
            view = coordinator.accounts_view()
            assert len(view) == 1 and view[0]["account_id"] == "codex-deepseek"
            serialized = json.dumps(view, ensure_ascii=False)
            assert "sk-" not in serialized, "secret leaked into account view"
        finally:
            _accounting_coordinator = original_coordinator
            _unified_store = original_unified
            _store = original_store
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_v1_accounts_and_refresh():
    with tempfile.TemporaryDirectory() as data_dir:
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        global _accounting_coordinator
        original_coordinator = _accounting_coordinator
        try:
            secret = "sk-monitor-injected-secret-71f2"
            provider = _FakeBalanceProvider(
                balances={"codex-deepseek": [[("CNY", "88.00")]]}
            )
            coordinator = AccountingCoordinator(
                data_dir=data_dir,
                keychain=_FakeKeychainReader(secret),
                balance_service=BalanceService(providers={"deepseek": provider}),
            )
            _accounting_coordinator = coordinator
            status, body = _call_handler("GET", "/api/v1/accounts")
            assert status == 200 and body["ok"]
            assert body["accounts"][0]["account_id"] == "codex-deepseek"
            assert body["balance_pools"] == []
            assert body["low_balance_alerts"] == []
            serialized = json.dumps(body, ensure_ascii=False)
            assert secret not in serialized, "secret leaked into v1 accounts"

            status, body = _call_handler(
                "POST", "/api/v1/accounts/codex-deepseek/refresh"
            )
            assert status == 200 and body["ok"]
            assert any(
                entry["currency"] == "CNY" for entry in body["entries"]
            )
            assert provider.calls == ["codex-deepseek"]

            status, body = _call_handler(
                "POST", "/api/v1/accounts/not-there/refresh"
            )
            assert status == 404 and body["error"] == "unknown_account"
        finally:
            _accounting_coordinator = original_coordinator
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_v1_balance_pools():
    with tempfile.TemporaryDirectory() as data_dir:
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        global _accounting_coordinator
        original_coordinator = _accounting_coordinator
        try:
            accounts_path = os.path.join(data_dir, "accounts.json")
            AccountRegistry(accounts_path).save(
                [
                    AccountConfig(
                        account_id="codex-deepseek",
                        balance_pool_id="deepseek-main",
                        provider="deepseek",
                        keychain_service="whale-monitor-balance",
                        keychain_account="deepseek-main",
                        currency="CNY",
                        display_name="Codex DeepSeek",
                    ),
                    AccountConfig(
                        account_id="hermes-deepseek",
                        balance_pool_id="deepseek-main",
                        provider="deepseek",
                        keychain_service="whale-monitor-balance",
                        keychain_account="deepseek-main",
                        currency="CNY",
                        display_name="Hermes DeepSeek",
                    ),
                ]
            )
            secret = "sk-monitor-pool-injected-secret-71f2"
            provider = _FakeBalanceProvider(
                balances={"codex-deepseek": [[("CNY", "88.00")]]}
            )
            coordinator = AccountingCoordinator(
                data_dir=data_dir,
                accounts_path=accounts_path,
                keychain=_FakeKeychainReader(secret),
                balance_service=BalanceService(
                    providers={"deepseek": provider}
                ),
            )
            _accounting_coordinator = coordinator

            status, body = _call_handler("GET", "/api/v1/accounts")
            assert status == 200 and body["ok"]
            pools = body["balance_pools"]
            assert len(pools) == 1, "expected exactly one shared pool card"
            assert pools[0]["pool_id"] == "deepseek-main"
            assert pools[0]["display_name"] == "DeepSeek 共享余额"
            assert set(pools[0]["account_ids"]) == {
                "codex-deepseek",
                "hermes-deepseek",
            }
            serialized = json.dumps(body, ensure_ascii=False)
            assert secret not in serialized, "secret leaked into v1 accounts"
            assert body["accounts"][0]["balance_pool_id"] == "deepseek-main"

            status, body = _call_handler(
                "POST", "/api/v1/balance-pools/deepseek-main/refresh"
            )
            assert status == 200 and body["ok"]
            assert any(entry["currency"] == "CNY" for entry in body["entries"])
            assert provider.calls == ["codex-deepseek"]

            # 旧 API 形状：成员账户刷新也走同一个池，不产生第二次上游查询。
            status, body = _call_handler(
                "POST", "/api/v1/accounts/hermes-deepseek/refresh"
            )
            assert status == 200 and body["ok"]
            assert body["account_id"] == "hermes-deepseek"
            assert provider.calls == ["codex-deepseek"]

            status, body = _call_handler(
                "POST", "/api/v1/balance-pools/not-there/refresh"
            )
            assert status == 404 and body["error"] == "unknown_pool"
        finally:
            _accounting_coordinator = original_coordinator
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_main_rejects_illegal_pool():
    with tempfile.TemporaryDirectory() as data_dir:
        accounts_path = os.path.join(data_dir, "accounts.json")
        os.makedirs(data_dir, exist_ok=True)
        with open(accounts_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "version": 1,
                    "accounts": [
                        {
                            "account_id": "codex-deepseek",
                            "balance_pool_id": "deepseek-main",
                            "provider": "deepseek",
                            "keychain_service": "whale-monitor-balance",
                            "keychain_account": "deepseek-main",
                            "currency": "CNY",
                        },
                        {
                            "account_id": "hermes-deepseek",
                            "balance_pool_id": "deepseek-main",
                            "provider": "deepseek",
                            "keychain_service": "codex-deepseek-api",
                            "keychain_account": "deepseek",
                            "currency": "CNY",
                        },
                    ],
                },
                handle,
                ensure_ascii=False,
            )
        global _store, _unified_store, _accounting_coordinator
        original_store, original_unified = _store, _unified_store
        original_coordinator = _accounting_coordinator
        _store, _unified_store, _accounting_coordinator = None, None, None
        try:
            exit_code = main(["--data-dir", data_dir, "--port", "65534"])
            assert exit_code == 1, "illegal pool config must reject at startup"
        finally:
            _accounting_coordinator = original_coordinator
            _unified_store = original_unified
            _store = original_store


def _test_v1_boundary_coordination():
    with tempfile.TemporaryDirectory() as data_dir:
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        global _unified_store, _accounting_coordinator
        original_unified = _unified_store
        original_coordinator = _accounting_coordinator
        try:
            token = _get_ingress_token()
            unified = _UnifiedStoreAdapter(
                os.path.join(data_dir, "monitor.sqlite3"), sweep_on_open=False
            )
            fake = _FakeAccountingCoordinator()
            _unified_store, _accounting_coordinator = unified, fake
            headers = {"X-Whale-Monitor-Token": token}
            start = {
                "event_id": "boundary-ts-1",
                "event_type": "tasks/start",
                "source_id": "codex-worker",
                "account_id": "codex-deepseek",
                "external_task_id": "run-boundary",
                "occurred_at": "2026-08-08T06:00:00Z",
                "display_task": "边界任务",
            }
            status, body = _call_handler(
                "POST", "/api/v1/tasks/start", start, headers=headers
            )
            assert status == 200 and body["ok"] and not body["duplicate"]
            task_id = body["task_id"]
            assert task_id == "codex-worker:run-boundary"
            assert fake.calls[-1] == ("start", task_id)

            status, body = _call_handler(
                "POST", "/api/v1/tasks/start", start, headers=headers
            )
            assert status == 200 and body["duplicate"] is True
            assert fake.calls.count(("start", task_id)) == 1

            end = {
                "event_id": "boundary-te-1",
                "event_type": "tasks/end",
                "source_id": "codex-worker",
                "account_id": "codex-deepseek",
                "external_task_id": "run-boundary",
                "occurred_at": "2026-08-08T06:05:00Z",
                "ended_at": "2026-08-08T06:05:00Z",
                "exit_status": "ok",
            }
            status, body = _call_handler(
                "POST", "/api/v1/tasks/end", end, headers=headers
            )
            assert status == 200 and body["ok"]
            assert fake.calls[-1] == ("end", task_id)

            status, body = _call_handler(
                "POST", "/api/v1/tasks/end", end, headers=headers
            )
            assert status == 200 and body["duplicate"] is True
            assert fake.calls.count(("end", task_id)) == 1
        finally:
            _accounting_coordinator = original_coordinator
            _unified_store = original_unified
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_old_event_codex_account_coordination():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "unified", "monitor.sqlite3"),
            sweep_on_open=False,
        )
        fake = _FakeAccountingCoordinator()
        store = _LegacyMirrorMonitorStore(
            os.path.join(data_dir, "old"),
            balance_fetcher=_FakeBalanceFetcher([None]),
            thread_lookup=lambda thread_id: None,
            unified_store=unified,
            coordinator=fake,
        )
        start = _event_start(
            "run-old-acct",
            "2026-08-08T07:00:00Z",
            display_task="旧事件账户",
        )
        end = _event_end("run-old-acct", "2026-08-08T07:05:00Z")
        store.apply_start_event(dict(start))
        store.apply_end_event(dict(end))

        tasks = unified.list_tasks()
        assert len(tasks) == 1
        task = tasks[0]
        assert task["account_id"] == "codex-deepseek"
        assert task["external_task_id"] == "run-old-acct"
        assert task["display_task"] == "旧事件账户"
        assert fake.calls == [
            ("start", "codex-worker:run-old-acct"),
            ("end", "codex-worker:run-old-acct"),
        ]

        store.apply_start_event(dict(start))
        store.apply_end_event(dict(end))
        assert len(unified.list_tasks()) == 1, "replays must stay idempotent"
        assert fake.calls == [
            ("start", "codex-worker:run-old-acct"),
            ("end", "codex-worker:run-old-acct"),
        ]
        assert len(store.snapshot()["history"]) == 1


def _test_idle_10min():
    with tempfile.TemporaryDirectory() as data_dir:
        provider = _FakeBalanceProvider(
            balances={
                "codex-deepseek": [
                    [("CNY", "100.00")],
                    [("CNY", "99.00")],
                ]
            }
        )
        coordinator = AccountingCoordinator(
            data_dir=data_dir,
            keychain=_FakeKeychainReader(),
            balance_service=BalanceService(providers={"deepseek": provider}),
        )
        t0 = datetime(2026, 8, 8, 8, 0, tzinfo=timezone.utc)
        result = coordinator.refresh_account("codex-deepseek", now=t0)
        assert result["ok"] and provider.calls == ["codex-deepseek"]

        early = coordinator.idle_tick(now=t0 + timedelta(minutes=9))
        assert early["decisions"] == [] and early["refreshes"] == {}

        late = coordinator.idle_tick(now=t0 + timedelta(minutes=10))
        assert late["refreshes"]["codex-deepseek"]["ok"] is True
        assert provider.calls == ["codex-deepseek", "codex-deepseek"]


def _test_idle_startup_gate():
    now = [0.0]

    def clock():
        return now[0]

    gate = _IdleRefreshGate(clock=clock, interval_seconds=600.0)
    assert gate.due() is False, "startup must not idle-check at 0 seconds"
    now[0] = 599.0
    assert gate.due() is False, "startup must not idle-check at 599 seconds"
    now[0] = 600.0
    assert gate.due() is True, "first idle check must fire at 600 seconds"
    now[0] = 605.0
    assert gate.due() is False, "short cycle must not repeat the idle check"
    now[0] = 1200.0
    assert gate.due() is True, "periodic idle checks must continue"
    now[0] = 1205.0
    assert gate.due() is False, "next short cycle must stay quiet"


def _test_background_idle_grace_no_network():
    class _NoopMaintenanceStore:
        def __init__(self):
            self.sweeps = 0
            self.imports = 0

        def sweep(self):
            self.sweeps += 1

        def import_pending(self):
            self.imports += 1
            return 0

    class _NoopUnifiedStore:
        def __init__(self):
            self.sweeps = 0

        def sweep(self):
            self.sweeps += 1

    class _ClockInjectedCoordinator:
        """Translate the simulated monotonic clock into idle_tick's now."""

        def __init__(self, coordinator, clock):
            self._coordinator = coordinator
            self._clock = clock

        def idle_tick(self, now=None):
            if now is not None:
                return self._coordinator.idle_tick(now=now)
            base = datetime(2026, 8, 8, 8, 0, tzinfo=timezone.utc)
            return self._coordinator.idle_tick(
                now=base + timedelta(seconds=self._clock())
            )

    with tempfile.TemporaryDirectory() as data_dir:
        provider = _FakeBalanceProvider(
            balances={
                "codex-deepseek": [
                    [("CNY", "100.00")],
                    [("CNY", "99.00")],
                ]
            }
        )
        coordinator = AccountingCoordinator(
            data_dir=data_dir,
            keychain=_FakeKeychainReader(),
            balance_service=BalanceService(providers={"deepseek": provider}),
        )
        store = _NoopMaintenanceStore()
        unified = _NoopUnifiedStore()
        global _unified_store, _accounting_coordinator
        original_unified = _unified_store
        original_coordinator = _accounting_coordinator
        try:
            _unified_store = unified
            now = [0.0]

            def clock():
                return now[0]

            gate = _IdleRefreshGate(clock=clock, interval_seconds=600.0)
            _accounting_coordinator = _ClockInjectedCoordinator(coordinator, clock)
            assert _run_background_maintenance(store, gate) is False
            assert provider.calls == [], (
                "startup loop must not touch Keychain/balance network"
            )
            now[0] = 599.0
            assert _run_background_maintenance(store, gate) is False
            assert provider.calls == [], (
                "599 seconds must still defer the idle refresh"
            )
            now[0] = 600.0
            assert _run_background_maintenance(store, gate) is True
            assert provider.calls == ["codex-deepseek"], (
                "600 seconds must fire exactly one idle refresh"
            )
            now[0] = 605.0
            assert _run_background_maintenance(store, gate) is False
            assert provider.calls == ["codex-deepseek"], (
                "short cycle must not repeat the idle refresh"
            )
            now[0] = 1200.0
            assert _run_background_maintenance(store, gate) is True
            assert provider.calls == ["codex-deepseek", "codex-deepseek"], (
                "periodic idle checks must continue"
            )
            assert store.sweeps == 5 and unified.sweeps == 5, (
                "non-idle maintenance must keep running every pass"
            )
        finally:
            _accounting_coordinator = original_coordinator
            _unified_store = original_unified


def _test_background_maintenance_failure_isolation():
    class _BoomStore:
        def sweep(self):
            raise RuntimeError("store boom")

        def import_pending(self):
            raise RuntimeError("import boom")

    class _BoomUnified:
        def sweep(self):
            raise RuntimeError("unified boom")

    class _BoomCoordinator:
        def idle_tick(self):
            raise RuntimeError("coordinator boom")

    global _unified_store, _accounting_coordinator
    original_unified = _unified_store
    original_coordinator = _accounting_coordinator
    try:
        _unified_store = _BoomUnified()
        _accounting_coordinator = _BoomCoordinator()
        now = [0.0]

        def clock():
            return now[0]

        gate = _IdleRefreshGate(clock=clock, interval_seconds=600.0)
        now[0] = 600.0
        assert gate.due() is True
        _run_background_maintenance(_BoomStore(), gate)
        now[0] = 605.0
        assert _run_background_maintenance(_BoomStore(), gate) is False
    finally:
        _accounting_coordinator = original_coordinator
        _unified_store = original_unified


def _test_account_failure_isolation():
    with tempfile.TemporaryDirectory() as data_dir:
        accounts_path = os.path.join(data_dir, "accounts.json")
        AccountRegistry(accounts_path).save(
            [
                AccountConfig.default_deepseek(),
                AccountConfig(
                    account_id="broken-account",
                    provider="deepseek",
                    keychain_service="broken-service",
                    keychain_account="broken-user",
                    currency="CNY",
                ),
            ]
        )
        provider = _FakeBalanceProvider(
            balances={"codex-deepseek": [[("CNY", "100.00")]]},
            failures={"broken-account": ("network", "fake_network_failure")},
        )
        coordinator = AccountingCoordinator(
            data_dir=data_dir,
            accounts_path=accounts_path,
            keychain=_FakeKeychainReader(),
            balance_service=BalanceService(providers={"deepseek": provider}),
        )
        t0 = datetime(2026, 8, 8, 9, 0, tzinfo=timezone.utc)
        tick = coordinator.idle_tick(now=t0)
        assert tick["refreshes"]["codex-deepseek"]["ok"] is True
        assert tick["refreshes"]["broken-account"]["ok"] is False
        assert sorted(provider.calls) == ["broken-account", "codex-deepseek"]
        ok_rows = coordinator.store.list_balance_snapshots(
            account_id="codex-deepseek"
        )
        assert len(ok_rows) == 1 and ok_rows[0]["ok"] == 1


def _test_low_balance_alerts():
    with tempfile.TemporaryDirectory() as data_dir:
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        global _accounting_coordinator
        original_coordinator = _accounting_coordinator
        try:
            accounts_path = os.path.join(data_dir, "accounts.json")
            AccountRegistry(accounts_path).save(
                [
                    AccountConfig.default_deepseek(),
                    AccountConfig(
                        account_id="low-account",
                        provider="deepseek",
                        keychain_service="low-service",
                        keychain_account="low-user",
                        currency="CNY",
                        low_balance_threshold=Decimal("50.00"),
                    ),
                ]
            )
            provider = _FakeBalanceProvider(
                balances={
                    "codex-deepseek": [[("CNY", "100.00")]],
                    "low-account": [[("CNY", "10.00")]],
                }
            )
            coordinator = AccountingCoordinator(
                data_dir=data_dir,
                accounts_path=accounts_path,
                keychain=_FakeKeychainReader(),
                balance_service=BalanceService(providers={"deepseek": provider}),
            )
            t0 = datetime(2026, 8, 8, 10, 0, tzinfo=timezone.utc)
            assert coordinator.refresh_account("codex-deepseek", now=t0)["ok"]
            assert coordinator.refresh_account("low-account", now=t0)["ok"]
            _accounting_coordinator = coordinator

            status, body = _call_handler("GET", "/api/v1/accounts")
            assert status == 200 and body["ok"]
            alerts = {
                alert["account_id"]: alert
                for alert in body["low_balance_alerts"]
            }
            assert "low-account" in alerts
            assert alerts["low-account"]["low"] is True
            assert Decimal(alerts["low-account"]["balance"]) == Decimal("10.00")
            assert "codex-deepseek" not in alerts

            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200
            status_alerts = {
                alert["account_id"] for alert in body["low_balance_alerts"]
            }
            assert "low-account" in status_alerts
        finally:
            _accounting_coordinator = original_coordinator
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_ingress_token_permissions_reuse_reject():
    with tempfile.TemporaryDirectory() as data_dir:
        original_env = os.environ.get("DEEPSEEK_WORKER_MONITOR_DATA")
        os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = data_dir
        global _unified_store, _accounting_coordinator
        original_unified = _unified_store
        original_coordinator = _accounting_coordinator
        try:
            token = _get_ingress_token()
            assert token and len(token) >= 32
            assert _get_ingress_token() == token, "token must be reused"
            token_path = os.path.join(data_dir, "ingress-token")
            assert os.path.isfile(token_path)
            assert (os.stat(token_path).st_mode & 0o777) == 0o600

            unified = _UnifiedStoreAdapter(
                os.path.join(data_dir, "monitor.sqlite3"), sweep_on_open=False
            )
            fake = _FakeAccountingCoordinator()
            _unified_store, _accounting_coordinator = unified, fake
            event = {
                "event_id": "token-ts-1",
                "event_type": "tasks/start",
                "source_id": "codex-worker",
                "external_task_id": "run-token",
                "occurred_at": "2026-08-08T11:00:00Z",
            }
            status, body = _call_handler("POST", "/api/v1/tasks/start", event)
            assert status == 401 and body == {
                "ok": False,
                "error": "unauthorized",
            }
            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/start",
                event,
                headers={"X-Whale-Monitor-Token": "a" * 64},
            )
            assert status == 401
            status, body = _call_handler(
                "POST",
                "/api/v1/tasks/start",
                event,
                headers={"X-Whale-Monitor-Token": token},
            )
            assert status == 200 and body["ok"]
            assert fake.calls == [("start", "codex-worker:run-token")]

            status, body = _call_handler("GET", "/api/v1/status")
            assert status == 200
            serialized = json.dumps(body, ensure_ascii=False)
            assert token not in serialized, "token leaked into API response"
            assert token not in json.dumps(fake.calls, ensure_ascii=False)
        finally:
            _accounting_coordinator = original_coordinator
            _unified_store = original_unified
            if original_env is None:
                os.environ.pop("DEEPSEEK_WORKER_MONITOR_DATA", None)
            else:
                os.environ["DEEPSEEK_WORKER_MONITOR_DATA"] = original_env


def _test_host_origin_guard():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "monitor.sqlite3"), sweep_on_open=False
        )
        fake = _FakeAccountingCoordinator()
        global _unified_store, _accounting_coordinator
        original_unified = _unified_store
        original_coordinator = _accounting_coordinator
        _unified_store, _accounting_coordinator = unified, fake
        try:
            status, _ = _call_handler(
                "GET",
                "/api/v1/status",
                headers={
                    "Host": "localhost:4174",
                    "Origin": "http://localhost:4174",
                },
            )
            assert status == 200
            status, _ = _call_handler(
                "GET",
                "/api/v1/status",
                headers={"Host": "127.0.0.1:4174"},
            )
            assert status == 200
            status, _ = _call_handler(
                "GET",
                "/api/v1/status",
                headers={"Host": "evil.example:4174"},
            )
            assert status == 403
            status, _ = _call_handler(
                "GET",
                "/api/v1/status",
                headers={"Origin": "http://evil.example"},
            )
            assert status == 403
            status, _ = _call_handler(
                "GET",
                "/api/v1/status",
                headers={"Host": "127.0.0.1:9999"},
            )
            assert status == 403
        finally:
            _unified_store = original_unified
            _accounting_coordinator = original_coordinator


def _test_v1_task_filters():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "monitor.sqlite3"), sweep_on_open=False
        )
        unified.task_start(
            {
                "event_id": "filter-s-1",
                "event_type": "tasks/start",
                "source_id": "codex-worker",
                "account_id": "codex-deepseek",
                "external_task_id": "run-a",
                "occurred_at": "2026-08-08T12:00:00Z",
            }
        )
        unified.task_start(
            {
                "event_id": "filter-s-2",
                "event_type": "tasks/start",
                "source_id": "hermes",
                "account_id": "hermes-codex",
                "external_task_id": "run-b",
                "occurred_at": "2026-08-08T12:10:00Z",
            }
        )
        unified.task_end(
            {
                "event_id": "filter-e-1",
                "event_type": "tasks/end",
                "source_id": "codex-worker",
                "external_task_id": "run-a",
                "occurred_at": "2026-08-08T13:00:00Z",
                "ended_at": "2026-08-08T13:00:00Z",
                "exit_status": "ok",
            }
        )
        global _unified_store
        original_unified = _unified_store
        _unified_store = unified
        try:
            status, body = _call_handler("GET", "/api/v1/tasks")
            assert status == 200 and len(body["tasks"]) == 2
            status, body = _call_handler("GET", "/api/v1/tasks?limit=1")
            assert status == 200 and len(body["tasks"]) == 1
            status, body = _call_handler("GET", "/api/v1/tasks?status=running")
            assert status == 200
            assert [t["external_task_id"] for t in body["tasks"]] == ["run-b"]
            status, body = _call_handler(
                "GET", "/api/v1/tasks?account_id=codex-deepseek"
            )
            assert status == 200
            assert [t["external_task_id"] for t in body["tasks"]] == ["run-a"]
            status, body = _call_handler(
                "GET", "/api/v1/tasks?source_id=codex-worker&status=ended"
            )
            assert status == 200
            assert [t["external_task_id"] for t in body["tasks"]] == ["run-a"]
            status, body = _call_handler("GET", "/api/v1/tasks?status=bogus")
            assert status == 400 and body["error"] == "invalid_status"
        finally:
            _unified_store = original_unified


def _test_v1_task_day_filters():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "monitor.sqlite3"), sweep_on_open=False
        )

        def start(task_id, source_id, account_id, started_at):
            unified.task_start(
                {
                    "event_id": "day-s-%s" % task_id,
                    "event_type": "tasks/start",
                    "source_id": source_id,
                    "account_id": account_id,
                    "external_task_id": "run-%s" % task_id,
                    "occurred_at": started_at,
                }
            )

        def end(task_id, source_id, ended_at):
            unified.task_end(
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

        # 北京时区（tz_offset=-480）本地日 2026-08-08 = [08-07T16:00Z,
        # 08-08T16:00Z)。before 在本地 08-07 23:59，after 在 08-09 00:05。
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
        # 仅 updated_at/created_at 的最老记录。
        unified._in_write(
            lambda conn: conn.execute(
                "INSERT INTO tasks(task_id, source_id, account_id, "
                "external_task_id, display_task, model, status, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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

        global _unified_store
        original_unified = _unified_store
        _unified_store = unified
        try:
            # 不带日期参数：兼容旧调用，返回全部持久任务与准确总数。
            status, body = _call_handler("GET", "/api/v1/tasks")
            assert status == 200 and len(body["tasks"]) == 6
            assert body["total"] == 6 and body["has_more"] is False
            assert body["date"] is None and body["tz_offset"] == 0

            # 单日过滤：绝不混入 before/after，总数准确。
            status, body = _call_handler(
                "GET", "/api/v1/tasks?date=2026-08-08&tz_offset=-480"
            )
            assert status == 200
            names = {task["external_task_id"] for task in body["tasks"]}
            assert body["total"] == 4 and body["has_more"] is False
            assert names == {"run-first", "run-last", "run-noend", "run-manual"}

            # 来源 + 账户 + 状态 + 日期组合过滤。
            status, body = _call_handler(
                "GET",
                "/api/v1/tasks?date=2026-08-08&tz_offset=-480"
                "&source_id=codex-worker&account_id=codex-deepseek"
                "&status=ended,cancelled",
            )
            assert status == 200
            assert [task["external_task_id"] for task in body["tasks"]] == [
                "run-manual",
                "run-first",
            ]
            assert body["total"] == 2 and body["has_more"] is False

            # 同日分页：页码受所选日期约束，越界页明确结束，绝不跨日。
            seen = []
            status, body = _call_handler(
                "GET", "/api/v1/tasks?date=2026-08-08&tz_offset=-480&limit=2&offset=0"
            )
            assert status == 200
            assert len(body["tasks"]) == 2 and body["total"] == 4
            assert body["has_more"] is True
            seen.extend(task["external_task_id"] for task in body["tasks"])
            status, body = _call_handler(
                "GET", "/api/v1/tasks?date=2026-08-08&tz_offset=-480&limit=2&offset=2"
            )
            assert status == 200
            assert len(body["tasks"]) == 2 and body["has_more"] is False
            seen.extend(task["external_task_id"] for task in body["tasks"])
            status, body = _call_handler(
                "GET", "/api/v1/tasks?date=2026-08-08&tz_offset=-480&limit=2&offset=4"
            )
            assert status == 200
            assert body["tasks"] == [] and body["has_more"] is False
            assert set(seen) == {
                "run-first",
                "run-last",
                "run-noend",
                "run-manual",
            }

            # 跨零点（tz_offset=+60，UTC-1）：00:30Z 属于前一天 23:30。
            start(
                "cross-before",
                "codex-worker",
                "codex-deepseek",
                "2026-08-08T00:20:00+00:00",
            )
            end("cross-before", "codex-worker", "2026-08-08T00:30:00+00:00")
            start(
                "cross-in",
                "codex-worker",
                "codex-deepseek",
                "2026-08-08T01:20:00+00:00",
            )
            end("cross-in", "codex-worker", "2026-08-08T01:30:00+00:00")
            status, body = _call_handler(
                "GET",
                "/api/v1/tasks?date=2026-08-08&tz_offset=60&status=ended,cancelled",
            )
            assert status == 200
            names = {task["external_task_id"] for task in body["tasks"]}
            assert "run-cross-in" in names
            assert "run-cross-before" not in names

            # 非法日期/偏移/孤立偏移全部拒绝。
            for path in (
                "/api/v1/tasks?date=2026-02-30&tz_offset=-480",
                "/api/v1/tasks?date=abc&tz_offset=-480",
                "/api/v1/tasks?date=2026-08-08&tz_offset=abc",
                "/api/v1/tasks?date=2026-08-08&tz_offset=99999",
                "/api/v1/tasks?tz_offset=-480",
            ):
                status, body = _call_handler("GET", path)
                assert status == 400 and body["error"] == "invalid_date"
        finally:
            _unified_store = original_unified


def _test_v1_task_usage_and_cost_views():
    with tempfile.TemporaryDirectory() as data_dir:
        unified = _UnifiedStoreAdapter(
            os.path.join(data_dir, "monitor.sqlite3"), sweep_on_open=False
        )
        unified.task_start(
            {
                "event_id": "view-s-1",
                "event_type": "tasks/start",
                "source_id": "codex-worker",
                "account_id": "codex-deepseek",
                "external_task_id": "run-usage",
                "occurred_at": "2026-08-08T12:00:00Z",
                "display_task": "用量任务",
                "model": "deepseek-v4-flash",
            }
        )
        unified.request_start(
            {
                "event_id": "view-rs-1",
                "event_type": "requests/start",
                "source_id": "codex-worker",
                "external_task_id": "run-usage",
                "external_request_id": "req-a",
                "occurred_at": "2026-08-08T12:00:01Z",
                "model": "deepseek-v4-flash",
            }
        )
        unified.request_end(
            {
                "event_id": "view-re-1",
                "event_type": "requests/end",
                "source_id": "codex-worker",
                "external_task_id": "run-usage",
                "external_request_id": "req-a",
                "occurred_at": "2026-08-08T12:00:20Z",
                "ended_at": "2026-08-08T12:00:20Z",
                "status": "ended",
                "input_tokens": 10,
                "output_tokens": 5,
                "cached_tokens": 3,
            }
        )
        unified.task_end(
            {
                "event_id": "view-e-1",
                "event_type": "tasks/end",
                "source_id": "codex-worker",
                "external_task_id": "run-usage",
                "occurred_at": "2026-08-08T12:01:00Z",
                "ended_at": "2026-08-08T12:01:00Z",
                "exit_status": "ok",
                "exit_code": 0,
            }
        )
        unified.record_cost_result(
            "codex-worker:run-usage",
            "token_local_estimate",
            amount=0.05,
            currency="CNY",
            confidence=0.9,
            reason="token local estimate",
        )
        global _unified_store
        original_unified = _unified_store
        _unified_store = unified
        try:
            status, body = _call_handler(
                "GET", "/api/v1/tasks?source_id=codex-worker"
            )
            assert status == 200
            assert len(body["tasks"]) == 1
            task = body["tasks"][0]
            assert task["usage"]["input_tokens"] == 10
            assert task["usage"]["output_tokens"] == 5
            assert task["usage"]["cached_tokens"] == 3
            assert task["usage"]["request_count"] == 1
            assert task["usage"]["ended_request_count"] == 1
            assert task["cost"]["method"] == "token_local_estimate"
            assert task["cost"]["amount"] == 0.05
            assert task["cost"]["currency"] == "CNY"
            assert len(task["cost_results"]) == 1

            # 同任务同时存在余额差与 Token 两行时，展示视图按新优先级选择
            # Token 估算（只读选择，不改写任何核算行）。
            unified.record_cost_result(
                "codex-worker:run-usage",
                "balance_delta_estimate",
                amount=0.07,
                currency="CNY",
                confidence=0.9,
                reason="single_task_balance_delta",
            )
            status, body = _call_handler(
                "GET", "/api/v1/tasks?source_id=codex-worker"
            )
            assert status == 200
            task = body["tasks"][0]
            assert task["cost"]["method"] == "token_local_estimate"
            assert task["cost"]["amount"] == 0.05
            assert len(task["cost_results"]) == 2
            assert {
                row["method"] for row in task["cost_results"]
            } == {"balance_delta_estimate", "token_local_estimate"}
        finally:
            _unified_store = original_unified


if __name__ == "__main__":
    sys.exit(main())
