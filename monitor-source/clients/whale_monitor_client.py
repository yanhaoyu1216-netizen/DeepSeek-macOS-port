#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""鲸鱼娘统一监管 - 通用本机事件客户端（零第三方依赖）。

供本机工具（Hermes 鲸鱼娘插件等）向 127.0.0.1:4174 的 /api/v1 上报
白名单事件：

  * 只发送后端 UnifiedStore 白名单字段，任何 prompt/response/api_key/
    authorization/user_message/history 等字段都会被拒绝；
  * account_id 只允许出现在任务事件（tasks/start|end）上；request 与
    heartbeat 事件即使调用方/builder 传入 account_id，清洗时也会剥离，
    账户由所属 task 继承，严格贴合后端契约；
  * loopback urllib 超时默认 0.5 秒且强制 <=0.5 秒，网络失败 fail-open，
    绝不抛出影响调用方；
  * 失败事件以 0600 原子 JSON 写入 data-dir/hermes-pending/，按 event_id
    幂等回放（后端按 event_id 去重），单文件/总量均有上限；
  * ingress-token 只从 data-dir 读取/创建（0600），绝不打印、绝不外发。

自检：python3 clients/whale_monitor_client.py --self-check
（自检全部使用临时目录与假 HTTP，不访问网络、不读取真实数据。）
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "DEFAULT_ACCOUNT_ID",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "DEFAULT_TIMEOUT",
    "PENDING_DIRNAME",
    "SOURCE_ID_CODEX_WORKER",
    "PendingStore",
    "SOURCE_ID_HERMES",
    "TOKEN_FILENAME",
    "TOKEN_HEADER",
    "UrllibLoopbackTransport",
    "WhaleMonitorClient",
    "build_event_id",
    "make_event_id",
    "sanitize_event",
]


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4174
DEFAULT_TIMEOUT = 0.5  # 秒；loopback 上报必须足够快，失败即离线。
SOURCE_ID_HERMES = "hermes"
SOURCE_ID_CODEX_WORKER = "codex-worker"
DEFAULT_ACCOUNT_ID = "hermes-deepseek"

TOKEN_HEADER = "X-Whale-Monitor-Token"
TOKEN_FILENAME = "ingress-token"
PENDING_DIRNAME = "hermes-pending"

MAX_EVENT_BYTES = 64 * 1024  # 与服务端请求体上限一致，保证可被接受。
MAX_PENDING_TOTAL_BYTES = 5 * 1024 * 1024
MAX_PENDING_FILES = 256
PENDING_REPLAY_BATCH = 50

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_COMMON_FIELDS = {"event_id", "source_id", "occurred_at", "event_type", "type"}

TASK_START_ALLOWED = _COMMON_FIELDS | {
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

REQUEST_START_ALLOWED = _COMMON_FIELDS | {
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

SOURCE_HEARTBEAT_ALLOWED = _COMMON_FIELDS | {
    "kind",
    "display_name",
    "health",
}

# 账户只挂在任务事件上；request/heartbeat 的账户从 task 继承。
_ACCOUNT_ID_EVENT_TYPES = frozenset({"tasks/start", "tasks/end"})

_ALLOWED_BY_TYPE = {
    "tasks/start": TASK_START_ALLOWED,
    "tasks/end": TASK_END_ALLOWED,
    "requests/start": REQUEST_START_ALLOWED,
    "requests/end": REQUEST_END_ALLOWED,
    "sources/heartbeat": SOURCE_HEARTBEAT_ALLOWED,
}

_FORBIDDEN_FIELD_RE = re.compile(
    r"(?:^|[_\W])"
    r"(?:prompt|response|responses|api[_-]?key|authorization|auth[_-]?token|"
    r"secret|password|credential|access[_-]?token|user[_-]?message|messages|"
    r"history|conversation|assistant[_-]?message|request[_-]?body|"
    r"response[_-]?body|content)"
    r"(?:$|[_\W])",
    re.IGNORECASE,
)

_TEXT_LIMITS = {
    "event_id": 128,
    "source_id": 128,
    "account_id": 128,
    "external_task_id": 256,
    "task_id": 256,
    "session_id": 256,
    "display_task": 300,
    "model": 64,
    "reasoning": 64,
    "queue_reason": 64,
    "exit_status": 64,
    "result": 2000,
    "attribution_quality": 32,
    "request_id": 256,
    "external_request_id": 256,
    "status": 16,
    "currency": 16,
    "error": 500,
    "kind": 64,
    "display_name": 200,
    "health": 64,
    "occurred_at": 64,
    "ended_at": 64,
}

_INT_FIELDS = {"pid", "exit_code"}
_NONNEG_INT_FIELDS = {"input_tokens", "output_tokens", "cached_tokens"}
_NONNEG_FLOAT_FIELDS = {"upstream_cost"}

_ENDPOINT_BY_TYPE = {
    "tasks/start": "tasks/start",
    "tasks/end": "tasks/end",
    "requests/start": "requests/start",
    "requests/end": "requests/end",
    "sources/heartbeat": "sources/heartbeat",
}

_EVENT_TYPE_MAP = {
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


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%f+00:00"
    )


def _clean_text(value: Any, limit: Optional[int]) -> Optional[str]:
    """与后端一致的文本清洗：控制字符清除、折叠空白、截断。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, str):
        return None
    text = _CONTROL_RE.sub("", value)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    if limit is not None and len(text) > limit:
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
        except (TypeError, ValueError):
            return None
    return None


def _clean_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def normalize_event_type(raw: Any) -> str:
    """把事件类型别名归一为后端路径式类型。"""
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
    result = _EVENT_TYPE_MAP.get(norm)
    if result is None:
        raise ValueError("unknown event type: %s" % raw)
    return result


def sanitize_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """严格白名单清洗：未知或敏感字段一律拒绝，并做有界规整。"""
    if not isinstance(event, dict):
        raise ValueError("event must be a dict")
    event_type = normalize_event_type(event.get("event_type") or event.get("type"))
    # 后端契约：account_id 只随任务事件上报；request/heartbeat 即使
    # builder/旧离线队列传入 account_id，也必须在发送前剥离（不拒绝，
    # 以便旧 pending 可恢复重放）。
    if event_type not in _ACCOUNT_ID_EVENT_TYPES and "account_id" in event:
        event = {
            key: value
            for key, value in event.items()
            if key != "account_id"
        }
    allowed = _ALLOWED_BY_TYPE[event_type]
    for key in event:
        if not isinstance(key, str):
            raise ValueError("event keys must be strings")
        if _FORBIDDEN_FIELD_RE.search(key):
            raise ValueError("disallowed field: %s" % key)
        if key not in allowed:
            raise ValueError("unexpected field: %s" % key)

    cleaned: Dict[str, Any] = {"event_type": event_type}
    for key in ("event_id", "source_id"):
        value = _clean_text(event.get(key), _TEXT_LIMITS[key])
        if not value:
            raise ValueError("%s required" % key)
        cleaned[key] = value

    for key, limit in _TEXT_LIMITS.items():
        if key in ("event_id", "source_id") or key == "occurred_at":
            continue
        if key in event:
            cleaned[key] = _clean_text(event.get(key), limit)

    for key in _INT_FIELDS:
        if key in event:
            cleaned[key] = _clean_int(event.get(key))
    for key in _NONNEG_INT_FIELDS:
        if key in event:
            value = _clean_int(event.get(key))
            if value is None or value < 0:
                raise ValueError("%s must be a non-negative integer" % key)
            cleaned[key] = value
    for key in _NONNEG_FLOAT_FIELDS:
        if key in event:
            value = _clean_float(event.get(key))
            if value is None or value < 0:
                raise ValueError("%s must be a non-negative number" % key)
            cleaned[key] = value

    if "occurred_at" in event:
        occurred = _clean_text(event.get("occurred_at"), 64)
        if occurred:
            cleaned["occurred_at"] = occurred
    if "ended_at" in event:
        ended = _clean_text(event.get("ended_at"), 64)
        if ended:
            cleaned["ended_at"] = ended

    # 枚举约束与后端一致；不合法则拒绝，绝不发送错误数据。
    if "status" in cleaned and cleaned["status"] not in ("ended", "failed"):
        raise ValueError("request status must be ended or failed")
    if "attribution_quality" in cleaned and cleaned["attribution_quality"] not in (
        "exact",
        "estimate",
        "uncertain",
    ):
        raise ValueError("invalid attribution_quality")
    return cleaned


def make_event_id(prefix: str, stable_key: str) -> str:
    """由稳定业务键生成幂等 event_id（同一逻辑事件重试/回放完全一致）。"""
    digest = hashlib.sha256(str(stable_key).encode("utf-8")).hexdigest()[:32]
    clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "-", str(prefix))[:64]
    return "%s:%s" % (clean_prefix, digest)


def build_event_id(event: Dict[str, Any]) -> str:
    """基于事件内容生成幂等 event_id（供调用方无稳定键时使用）。"""
    event_type = normalize_event_type(event.get("event_type") or event.get("type"))
    stable = json.dumps(event, ensure_ascii=False, sort_keys=True)
    return make_event_id(event_type, stable)


class PendingStore:
    """0600 原子 JSON 离线队列：只存白名单事件，单文件/总量有限。"""

    def __init__(
        self,
        data_dir: str,
        *,
        max_event_bytes: int = MAX_EVENT_BYTES,
        max_total_bytes: int = MAX_PENDING_TOTAL_BYTES,
        max_files: int = MAX_PENDING_FILES,
        dirname: str = PENDING_DIRNAME,
    ) -> None:
        self.data_dir = os.path.abspath(data_dir)
        self.dir_path = os.path.join(self.data_dir, dirname)
        self.prefix = os.path.basename(os.path.normpath(dirname)) or PENDING_DIRNAME
        self.max_event_bytes = int(max_event_bytes)
        self.max_total_bytes = int(max_total_bytes)
        self.max_files = int(max_files)
        self.lock = threading.RLock()
        self._sequence = 0

    def _ensure_dir(self) -> None:
        os.makedirs(self.dir_path, exist_ok=True)

    def list_files(self) -> List[str]:
        try:
            names = sorted(os.listdir(self.dir_path))
        except OSError:
            return []
        return [
            os.path.join(self.dir_path, name)
            for name in names
            if name.endswith(".json")
        ]

    def total_bytes(self) -> int:
        total = 0
        for path in self.list_files():
            try:
                total += os.path.getsize(path)
            except OSError:
                pass
        return total

    def _drop_oldest_locked(self) -> None:
        files = sorted(
            self.list_files(),
            key=lambda path: (
                os.path.getmtime(path) if os.path.exists(path) else 0.0,
                path,
            ),
        )
        for path in files:
            with contextlib.suppress(OSError):
                os.unlink(path)
            break

    def _next_sequence(self) -> int:
        """返回跨进程单调递增的序号：扫描现有文件 + 当前纳秒时间。"""
        highest = 0
        prefix_re = re.escape(self.prefix)
        for path in self.list_files():
            match = re.match(
                r"^%s-(\d+)-" % prefix_re, os.path.basename(path)
            )
            if match:
                try:
                    highest = max(highest, int(match.group(1)))
                except ValueError:
                    pass
        return max(highest, time.time_ns()) + 1

    def write(self, event: Dict[str, Any]) -> bool:
        """写入一条已清洗事件；超出限制时丢最旧并返回 True。"""
        payload = sanitize_event(event)
        try:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return False
        payload_bytes = len(raw.encode("utf-8"))
        if payload_bytes > self.max_event_bytes:
            return False
        event_id = payload.get("event_id") or build_event_id(payload)
        payload["event_id"] = event_id
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "-", event_id)[:80]
        with self.lock:
            self._ensure_dir()
            while (
                self.total_bytes() + payload_bytes > self.max_total_bytes
                or len(self.list_files()) >= self.max_files
            ):
                before = len(self.list_files())
                self._drop_oldest_locked()
                if len(self.list_files()) >= before:
                    return False
            self._sequence = self._next_sequence()
            name = "%s-%020d-%s.json" % (self.prefix, self._sequence, safe_id)
            path = os.path.join(self.dir_path, name)
            descriptor, temp_path = tempfile.mkstemp(
                prefix=".%s-" % self.prefix, dir=self.dir_path
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                    json.dump(payload, handle, ensure_ascii=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temp_path, 0o600)
                os.replace(temp_path, path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temp_path)
                raise
            return True

    def read(self, path: str) -> Optional[Dict[str, Any]]:
        try:
            if os.path.getsize(path) > self.max_event_bytes:
                return None
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        try:
            return sanitize_event(payload)
        except ValueError:
            return None

    def remove(self, path: str) -> bool:
        try:
            os.unlink(path)
            return True
        except OSError:
            return False


class TransportError(RuntimeError):
    pass


class WhaleMonitorTransport:
    """可注入的传输协议：post 失败抛 TransportError（不泄漏正文）。"""

    def post(
        self, url: str, headers: Dict[str, str], body: bytes, timeout: float
    ) -> Tuple[int, Any]:
        raise NotImplementedError


class UrllibLoopbackTransport(WhaleMonitorTransport):
    """loopback-only urllib 传输，超时 <=0.5 秒，只读响应状态。"""

    def post(
        self, url: str, headers: Dict[str, str], body: bytes, timeout: float
    ) -> Tuple[int, Any]:
        request = urllib.request.Request(
            url,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=min(float(timeout), DEFAULT_TIMEOUT)
            ) as response:
                status = int(getattr(response, "status", 200))
                raw = response.read(64 * 1024)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise TransportError("loopback post failed") from exc
        parsed = None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = None
        return status, parsed


def _read_or_create_ingress_token(data_dir: str) -> Optional[str]:
    """读取或原子创建 data-dir/ingress-token（0600）；绝不打印。"""
    path = os.path.join(os.path.abspath(data_dir), TOKEN_FILENAME)
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="ascii") as handle:
                token = handle.read().strip()
            if _TOKEN_RE.fullmatch(token or ""):
                return token
        token = secrets.token_urlsafe(48)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        descriptor, temp_path = tempfile.mkstemp(
            prefix=".ingress-token-", dir=os.path.dirname(path) or "."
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


class WhaleMonitorClient:
    """通用本机上报客户端：send 失败即离线落盘，回放幂等，全程 fail-open。"""

    def __init__(
        self,
        data_dir: str,
        *,
        source_id: str = SOURCE_ID_HERMES,
        account_id: str = DEFAULT_ACCOUNT_ID,
        port: int = DEFAULT_PORT,
        transport: Optional[WhaleMonitorTransport] = None,
        timeout: float = DEFAULT_TIMEOUT,
        pending_store: Optional[PendingStore] = None,
        pending_dirname: Optional[str] = None,
    ) -> None:
        self.data_dir = os.path.abspath(data_dir)
        self.source_id = str(source_id)[:128]
        self.account_id = str(account_id)[:128]
        self.port = int(port)
        self.timeout = min(float(timeout), DEFAULT_TIMEOUT)
        self.transport = transport or UrllibLoopbackTransport()
        self.pending = pending_store or PendingStore(
            self.data_dir, dirname=pending_dirname or PENDING_DIRNAME
        )
        self.lock = threading.RLock()
        self._token_cache: Dict[str, str] = {}
        self._token_path = os.path.join(self.data_dir, TOKEN_FILENAME)

    # ------------------------------------------------------------ token

    def _token(self) -> Optional[str]:
        with self.lock:
            cached = self._token_cache.get(self._token_path)
            if cached is not None:
                return cached
            token = _read_or_create_ingress_token(self.data_dir)
            if token is not None:
                self._token_cache[self._token_path] = token
            return token

    # ------------------------------------------------------------ send

    def send(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """发送一条事件；任何失败都转离线 pending，绝不抛出。"""
        try:
            payload = sanitize_event(event)
        except ValueError:
            return {"ok": False, "reason": "invalid_event"}
        event_type = payload["event_type"]
        endpoint = _ENDPOINT_BY_TYPE.get(event_type)
        if endpoint is None:
            return {"ok": False, "reason": "unsupported_event"}
        token = self._token()
        if not token:
            self.pending.write(payload)
            return {"ok": False, "reason": "token_unavailable"}
        url = "http://%s:%d/api/v1/%s" % (
            DEFAULT_HOST,
            self.port,
            endpoint,
        )
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            TOKEN_HEADER: token,
            "Accept": "application/json",
        }
        try:
            status, response = self.transport.post(
                url, headers, body, timeout=self.timeout
            )
        except Exception:  # noqa: BLE001 - fail-open，任何传输失败都离线
            self.pending.write(payload)
            return {"ok": False, "reason": "transport_failed"}
        if isinstance(status, int) and 200 <= status < 300:
            return {"ok": True, "status": status, "response": response}
        if isinstance(status, int) and 400 <= status < 500:
            # 4xx 通常意味着 token 轮换或事件本身非法：
            # 先重新读取 token 重试一次；仍失败则丢弃，不制造毒药离线文件。
            with self.lock:
                self._token_cache.pop(self._token_path, None)
            fresh_token = self._token()
            if fresh_token and fresh_token != token:
                fresh_headers = dict(headers)
                fresh_headers[TOKEN_HEADER] = fresh_token
                try:
                    retry_status, retry_response = self.transport.post(
                        url, fresh_headers, body, timeout=self.timeout
                    )
                except Exception:  # noqa: BLE001 - 重试失败转离线
                    self.pending.write(payload)
                    return {"ok": False, "reason": "transport_failed"}
                if (
                    isinstance(retry_status, int)
                    and 200 <= retry_status < 300
                ):
                    return {
                        "ok": True,
                        "status": retry_status,
                        "response": retry_response,
                    }
            return {
                "ok": False,
                "reason": "http_%s" % status,
                "status": status,
            }
        self.pending.write(payload)
        return {
            "ok": False,
            "reason": "http_%s" % (status if isinstance(status, int) else "unknown"),
            "status": status if isinstance(status, int) else None,
        }

    def replay(self, batch: int = PENDING_REPLAY_BATCH) -> Dict[str, Any]:
        """按 event_id 幂等回放 pending；成功才删文件，失败立即停止。"""
        sent = 0
        failed = 0
        for path in self.pending.list_files()[: int(batch)]:
            event = self.pending.read(path)
            if event is None:
                self.pending.remove(path)
                continue
            result = self.send(event)
            if result.get("ok"):
                self.pending.remove(path)
                sent += 1
            else:
                failed += 1
                break
        return {"ok": True, "sent": sent, "failed": failed}

    def pending_count(self) -> int:
        return len(self.pending.list_files())

    # ---------------------------------------------------- 便捷构建器

    def _base(self, event_type: str) -> Dict[str, Any]:
        return {
            "event_type": event_type,
            "source_id": self.source_id,
            "account_id": self.account_id,
        }

    def task_start(
        self,
        external_task_id: str,
        *,
        occurred_at: Optional[str] = None,
        display_task: Optional[str] = None,
        model: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        event = self._base("tasks/start")
        event["occurred_at"] = occurred_at or _now_iso()
        event["external_task_id"] = external_task_id
        if display_task:
            event["display_task"] = display_task
        if model:
            event["model"] = model
        event["event_id"] = event_id or make_event_id(
            "tasks-start", external_task_id + ":" + event["occurred_at"]
        )
        return self.send(event)

    def task_end(
        self,
        external_task_id: str,
        *,
        ended_at: Optional[str] = None,
        exit_status: Optional[str] = "ended",
        event_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        event = self._base("tasks/end")
        event["ended_at"] = ended_at or _now_iso()
        event["external_task_id"] = external_task_id
        if exit_status:
            event["exit_status"] = exit_status
        event["event_id"] = event_id or make_event_id(
            "tasks-end", external_task_id + ":" + event["ended_at"]
        )
        return self.send(event)

    def request_start(
        self,
        external_task_id: str,
        external_request_id: str,
        *,
        occurred_at: Optional[str] = None,
        model: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        event = self._base("requests/start")
        event["occurred_at"] = occurred_at or _now_iso()
        event["external_task_id"] = external_task_id
        event["external_request_id"] = external_request_id
        if model:
            event["model"] = model
        event["event_id"] = event_id or make_event_id(
            "requests-start", external_request_id
        )
        return self.send(event)

    def request_end(
        self,
        external_task_id: str,
        external_request_id: str,
        *,
        ended_at: Optional[str] = None,
        status: str = "ended",
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        cached_tokens: Optional[int] = None,
        event_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        event = self._base("requests/end")
        event["ended_at"] = ended_at or _now_iso()
        event["external_task_id"] = external_task_id
        event["external_request_id"] = external_request_id
        event["status"] = status
        if input_tokens is not None:
            event["input_tokens"] = input_tokens
        if output_tokens is not None:
            event["output_tokens"] = output_tokens
        if cached_tokens is not None:
            event["cached_tokens"] = cached_tokens
        event["event_id"] = event_id or make_event_id(
            "requests-end", external_request_id
        )
        return self.send(event)

    def source_heartbeat(
        self,
        *,
        kind: str = SOURCE_ID_HERMES,
        display_name: Optional[str] = None,
        health: str = "ok",
        occurred_at: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        event = {
            "event_type": "sources/heartbeat",
            "source_id": self.source_id,
        }
        event["occurred_at"] = occurred_at or _now_iso()
        event["kind"] = kind
        event["display_name"] = display_name or "Hermes"
        event["health"] = health
        event["event_id"] = event_id or make_event_id(
            "sources-heartbeat", self.source_id
        )
        return self.send(event)


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


class _FakeTransport(WhaleMonitorTransport):
    """记录请求并可注入失败；绝不真正联网。"""

    def __init__(self, fail: bool = False, status: int = 200):
        self.fail = fail
        self.status = status
        self.calls: List[Dict[str, Any]] = []

    def post(
        self, url: str, headers: Dict[str, str], body: bytes, timeout: float
    ) -> Tuple[int, Any]:
        if self.fail:
            raise TransportError("fake network failure")
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "body": json.loads(body.decode("utf-8")),
                "timeout": timeout,
            }
        )
        return self.status, {"ok": True}


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _test_sanitize():
    _check(
        sanitize_event(
            {
                "event_id": "e1",
                "event_type": "tasks/start",
                "source_id": "hermes",
                "occurred_at": "2026-08-08T01:00:00Z",
                "external_task_id": "t1",
            }
        )["external_task_id"]
        == "t1",
        "sanitize baseline",
    )
    for forbidden in (
        "prompt",
        "api_key",
        "authorization",
        "user_message",
        "messages",
        "history",
        "response",
        "assistant_message",
        "content",
    ):
        event = {
            "event_id": "e2",
            "event_type": "requests/end",
            "source_id": "hermes",
            "occurred_at": "2026-08-08T01:00:00Z",
            "external_task_id": "t1",
            "external_request_id": "r1",
            forbidden: "secret",
        }
        try:
            sanitize_event(event)
        except ValueError:
            continue
        raise AssertionError("forbidden field accepted: %s" % forbidden)
    try:
        sanitize_event(
            {
                "event_id": "e3",
                "event_type": "requests/end",
                "source_id": "hermes",
                "external_task_id": "t1",
                "external_request_id": "r1",
                "input_tokens": -1,
            }
        )
    except ValueError:
        pass
    else:
        raise AssertionError("negative tokens accepted")
    _check(
        sanitize_event(
            {
                "event_id": "e4",
                "event_type": "request_end",
                "source_id": "hermes",
                "external_task_id": "t1",
                "external_request_id": "r1",
                "input_tokens": "7",
            }
        )["input_tokens"]
        == 7,
        "alias type + numeric string",
    )


def _test_backend_account_contract():
    """回归：task 事件保留 account_id；request/heartbeat 剥离 account_id。"""
    _check(
        "account_id" in TASK_START_ALLOWED
        and "account_id" in TASK_END_ALLOWED,
        "task events must carry account_id",
    )
    _check(
        "account_id" not in REQUEST_START_ALLOWED
        and "account_id" not in REQUEST_END_ALLOWED
        and "account_id" not in SOURCE_HEARTBEAT_ALLOWED,
        "request/heartbeat whitelist must not allow account_id",
    )
    base = {
        "event_id": "e-contract",
        "source_id": "hermes",
        "occurred_at": "2026-08-08T01:00:00Z",
        "account_id": "hermes-deepseek",
    }
    task = sanitize_event(
        dict(base, event_type="tasks/start", external_task_id="t1")
    )
    _check(task.get("account_id") == "hermes-deepseek", "task keeps account_id")
    request = sanitize_event(
        dict(
            base,
            event_type="requests/start",
            external_task_id="t1",
            external_request_id="r1",
        )
    )
    _check("account_id" not in request, "request strips account_id")
    request_end = sanitize_event(
        dict(
            base,
            event_type="requests/end",
            external_task_id="t1",
            external_request_id="r1",
            status="ended",
            input_tokens=13,
            output_tokens=5,
            cached_tokens=3,
        )
    )
    _check("account_id" not in request_end, "request end strips account_id")
    _check(
        request_end["input_tokens"] == 13
        and request_end["output_tokens"] == 5
        and request_end["cached_tokens"] == 3,
        "usage numbers preserved after account strip",
    )
    heartbeat = sanitize_event(
        dict(
            base,
            event_type="sources/heartbeat",
            kind="hermes",
            display_name="Hermes",
            health="ok",
        )
    )
    _check("account_id" not in heartbeat, "heartbeat strips account_id")


def _test_event_id_stable():
    event = {
        "event_id": "e1",
        "event_type": "requests/end",
        "source_id": "hermes",
        "external_task_id": "t1",
        "external_request_id": "r1",
    }
    first = build_event_id(event)
    second = build_event_id(dict(event))
    _check(first == second, "event id must be deterministic")
    _check(first.startswith("requests-end:"), "event id prefix")


def _test_pending_limits_and_permissions():
    with tempfile.TemporaryDirectory() as data_dir:
        store = PendingStore(data_dir, max_event_bytes=256, max_total_bytes=600)
        big = {
            "event_id": "big",
            "event_type": "sources/heartbeat",
            "source_id": "hermes",
            "occurred_at": "2026-08-08T01:00:00Z",
            "kind": "hermes",
            "display_name": "x" * 300,
        }
        _check(store.write(big) is False, "oversize single event rejected")
        small_a = {
            "event_id": "a",
            "event_type": "sources/heartbeat",
            "source_id": "hermes",
            "occurred_at": "2026-08-08T01:00:00Z",
            "kind": "hermes",
            "display_name": "A",
        }
        small_b = dict(small_a, event_id="b", display_name="B")
        small_c = dict(small_a, event_id="c", display_name="C")
        _check(store.write(small_a), "pending a")
        _check(store.write(small_b), "pending b")
        _check(store.write(small_c), "pending c fits total")
        files = store.list_files()
        _check(len(files) >= 1, "pending files exist")
        for path in files:
            _check((os.stat(path).st_mode & 0o777) == 0o600, "pending 0600")
        # 总量超限时丢最旧。
        many = [
            dict(small_a, event_id="fill-%d" % index, display_name="FILL")
            for index in range(8)
        ]
        for item in many:
            store.write(item)
        _check(store.total_bytes() <= 600, "total limit enforced")
        _check(len(store.list_files()) >= 1, "oldest dropped keeps newest")


def _test_send_offline_replay():
    with tempfile.TemporaryDirectory() as data_dir:
        class _TokenRotatingTransport(WhaleMonitorTransport):
            def __init__(self, token_path):
                self.token_path = token_path
                self.calls = 0

            def post(
                self, url, headers, body, timeout
            ) -> Tuple[int, Any]:
                self.calls += 1
                if self.calls == 1:
                    with open(self.token_path, "w", encoding="ascii") as handle:
                        handle.write(
                            "new-rotated-token-abcdefghijklmnopqrstuvwxyz123456789\n"
                        )
                    os.chmod(self.token_path, 0o600)
                    return 401, {"error": "unauthorized"}
                return 200, {"ok": True}

        failed_transport = _FakeTransport(fail=True)
        client = WhaleMonitorClient(
            data_dir, transport=failed_transport, timeout=2.0
        )
        _check(client.timeout <= 0.5, "timeout clamped to 0.5s")
        result = client.task_start("t1", display_task="Hermes")
        _check(not result["ok"], "send fails open")
        _check(client.pending_count() == 1, "offline event persisted")
        token_path = os.path.join(data_dir, "ingress-token")
        _check(os.path.isfile(token_path), "token created")
        _check((os.stat(token_path).st_mode & 0o777) == 0o600, "token 0600")
        with open(token_path, "r", encoding="ascii") as handle:
            token = handle.read().strip()
        _check(len(token) >= 32, "token valid")

        ok_transport = _FakeTransport()
        client.transport = ok_transport
        replay = client.replay()
        _check(replay["sent"] == 1 and client.pending_count() == 0, "replay sent")
        _check(len(ok_transport.calls) == 1, "replay posted once")
        posted = ok_transport.calls[0]["body"]
        _check(
            ok_transport.calls[0]["url"]
            == "http://127.0.0.1:4174/api/v1/tasks/start",
            "endpoint",
        )
        custom_transport = _FakeTransport()
        custom = WhaleMonitorClient(data_dir, transport=custom_transport, port=4199)
        custom.task_end("t1")
        _check(
            custom_transport.calls[0]["url"]
            == "http://127.0.0.1:4199/api/v1/tasks/end",
            "custom port endpoint",
        )

        reject = _FakeTransport(status=400)
        reject_client = WhaleMonitorClient(data_dir, transport=reject)
        rejected = reject_client.task_start("t-reject")
        _check(
            not rejected["ok"] and rejected.get("status") == 400,
            "4xx reported as rejected",
        )
        _check(reject_client.pending_count() == 0, "4xx never queued")

        rotating = _TokenRotatingTransport(
            os.path.join(data_dir, "ingress-token")
        )
        rotated = WhaleMonitorClient(data_dir, transport=rotating)
        rotated_result = rotated.task_start("t-rotated")
        _check(rotated_result.get("ok"), "token rotation retry succeeds")
        _check(rotating.calls == 2, "token rotation retried once")
        _check(
            posted["event_type"] == "tasks/start"
            and posted["source_id"] == "hermes"
            and posted["account_id"] == "hermes-deepseek",
            "posted fields",
        )
        _check("user_message" not in posted and "prompt" not in posted, "clean body")


def _test_replay_strips_old_pending_account_id():
    """旧版本离线队列里的 request/heartbeat 带 account_id，重放前必须剥离。"""
    with tempfile.TemporaryDirectory() as data_dir:
        store = PendingStore(data_dir)
        store._ensure_dir()
        old_events = [
            {
                "event_id": "old-req-start-1",
                "event_type": "requests/start",
                "source_id": "hermes",
                "occurred_at": "2026-08-08T01:00:00Z",
                "external_task_id": "t-old",
                "external_request_id": "r-old",
                "model": "deepseek-v4-flash",
                "account_id": "hermes-deepseek",
            },
            {
                "event_id": "old-req-end-1",
                "event_type": "requests/end",
                "source_id": "hermes",
                "occurred_at": "2026-08-08T01:00:00Z",
                "external_task_id": "t-old",
                "external_request_id": "r-old",
                "status": "ended",
                "input_tokens": 13,
                "output_tokens": 5,
                "cached_tokens": 3,
                "account_id": "hermes-deepseek",
            },
            {
                "event_id": "old-heartbeat-1",
                "event_type": "sources/heartbeat",
                "source_id": "hermes",
                "occurred_at": "2026-08-08T01:00:00Z",
                "kind": "hermes",
                "display_name": "Hermes",
                "health": "ok",
                "account_id": "hermes-deepseek",
            },
        ]
        for index, event in enumerate(old_events, 1):
            name = "hermes-pending-%020d-%s.json" % (
                index,
                re.sub(r"[^A-Za-z0-9_-]", "-", event["event_id"])[:80],
            )
            path = os.path.join(store.dir_path, name)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(event, handle, ensure_ascii=False)
            os.chmod(path, 0o600)
        client = WhaleMonitorClient(data_dir, transport=_FakeTransport())
        _check(client.pending_count() == 3, "old pending recognized")
        result = client.replay()
        _check(result["sent"] == 3 and client.pending_count() == 0, "old pending replayed")
        _check(len(client.transport.calls) == 3, "three posts")
        bodies = {
            call["body"]["event_type"]: call["body"]
            for call in client.transport.calls
        }
        for body in bodies.values():
            _check("account_id" not in body, "account_id stripped before replay send")
        start = bodies["requests/start"]
        _check(start["event_id"] == "old-req-start-1", "request start event id unchanged")
        _check(
            start["external_task_id"] == "t-old"
            and start["external_request_id"] == "r-old",
            "request start task/request ids unchanged",
        )
        end = bodies["requests/end"]
        _check(end["event_id"] == "old-req-end-1", "request end event id unchanged")
        _check(
            end["input_tokens"] == 13
            and end["output_tokens"] == 5
            and end["cached_tokens"] == 3,
            "usage numbers preserved on old pending replay",
        )
        heartbeat = bodies["sources/heartbeat"]
        _check(
            heartbeat["event_id"] == "old-heartbeat-1"
            and "account_id" not in heartbeat,
            "old heartbeat replayed without account_id",
        )


def _test_builders_whitelist():
    with tempfile.TemporaryDirectory() as data_dir:
        client = WhaleMonitorClient(
            data_dir,
            transport=_FakeTransport(),
        )
        results = [
            client.task_start("t1", display_task="Hermes", model="deepseek-v4-flash"),
            client.request_start("t1", "r1", model="deepseek-v4-flash"),
            client.request_end(
                "t1",
                "r1",
                input_tokens=13,
                cached_tokens=3,
                output_tokens=5,
            ),
            client.task_end("t1"),
            client.source_heartbeat(),
        ]
        for result in results:
            _check(result.get("ok"), "builder send must succeed: %r" % result)
        _check(
            len(client.transport.calls) == 5,
            "all builders must post exactly once",
        )
        allowed_by_type = {
            "tasks/start": TASK_START_ALLOWED,
            "tasks/end": TASK_END_ALLOWED,
            "requests/start": REQUEST_START_ALLOWED,
            "requests/end": REQUEST_END_ALLOWED,
            "sources/heartbeat": SOURCE_HEARTBEAT_ALLOWED,
        }
        account_by_type = {
            "tasks/start": True,
            "tasks/end": True,
            "requests/start": False,
            "requests/end": False,
            "sources/heartbeat": False,
        }
        for call in client.transport.calls:
            body = call["body"]
            event_type = body["event_type"]
            _check(
                set(body).issubset(allowed_by_type[event_type]),
                "builder emitted unknown field: %r" % set(body),
            )
            if account_by_type[event_type]:
                _check(
                    body.get("account_id") == "hermes-deepseek",
                    "task builder must keep account_id",
                )
            else:
                _check(
                    "account_id" not in body,
                    "request/heartbeat builder must not emit account_id",
                )


def run_self_check() -> int:
    checks = [
        ("sanitize whitelist/forbidden", _test_sanitize),
        ("backend account field contract", _test_backend_account_contract),
        ("event id deterministic", _test_event_id_stable),
        ("pending limits and 0600", _test_pending_limits_and_permissions),
        ("send fail-open + offline replay", _test_send_offline_replay),
        ("old pending account_id stripped on replay", _test_replay_strips_old_pending_account_id),
        ("builders emit whitelist only", _test_builders_whitelist),
    ]
    failed = 0
    for name, function in checks:
        try:
            function()
            print("PASS  " + name)
        except Exception as exc:  # noqa: BLE001 - self-check reports any failure
            failed += 1
            print("FAIL  %s: %s" % (name, exc))
    print("%d/%d client self-checks passed" % (len(checks) - failed, len(checks)))
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--self-check" in argv:
        return run_self_check()
    print(
        "usage: python3 clients/whale_monitor_client.py --self-check",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
