#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""鲸鱼娘统一监管 - Hermes 插件（独立包，尚未安装）。

符合 Hermes 正式 register(ctx) 插件机制：

  * 只注册 on_session_start / pre_llm_call / pre_api_request /
    post_api_request / api_request_error / post_llm_call /
    on_session_end / finalize / reset 九个钩子；
  * pre_llm_call 只用于 turn 生命周期（session+turn = 任务），
    绝不读取/保存/发送 user_message/history；
  * API 钩子绝不读取/发送 request/response/assistant_message/error 正文，
    只读取白名单标识与 usage 元数据；
  * display_task 只用 "Hermes" + 模型/平台白名单拼接；
  * usage 映射 CanonicalUsage：input_tokens=input_tokens+cache_read_tokens、
    cached_tokens=cache_read_tokens、output_tokens=output_tokens，
    不发送 upstream_cost（避免本地计价重复）；
  * 所有回调异常 fail-open，绝不改变 Hermes 行为；
  * 复用 clients/whale_monitor_client.py 发送/离线回放，零第三方依赖。
  * 默认数据目录与 Monitor 一致：macOS 为
    ~/Library/Application Support/DeepSeekWorkerMonitor（非 macOS 为
    ~/.local/share/DeepSeekWorkerMonitor 或 XDG_DATA_HOME）；显式
    data_dir / WHALE_MONITOR_DATA_DIR / HERMES_DATA_DIR / ctx.data_dir
    依次优先。

自检：python3 hermes-plugin/whale-monitor/__init__.py --self-check
（自检使用临时目录与假 HTTP，绝不访问真实数据/网络/Keychain。）
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
_CLIENT_DIR = os.path.abspath(os.path.join(_PLUGIN_DIR, "..", "..", "clients"))
if _CLIENT_DIR not in sys.path:
    sys.path.insert(0, _CLIENT_DIR)

from whale_monitor_client import (  # noqa: E402
    DEFAULT_ACCOUNT_ID,
    SOURCE_ID_HERMES,
    WhaleMonitorClient,
    WhaleMonitorTransport,
    make_event_id,
    sanitize_event,
)

__all__ = ["register", "WhaleMonitorPlugin", "__version__"]

__version__ = "0.1.0"

HOOK_NAMES = (
    "on_session_start",
    "pre_llm_call",
    "pre_api_request",
    "post_api_request",
    "api_request_error",
    "post_llm_call",
    "on_session_end",
    "finalize",
    "reset",
)

DEFAULT_MODEL_WHITELIST = frozenset(
    {
        "deepseek-v4-flash",
        "deepseek-v4-pro",
        "deepseek-chat",
        "deepseek-reasoner",
    }
)
DEFAULT_PLATFORM_WHITELIST = frozenset({"deepseek", "hermes"})


def _default_data_dir(platform: Optional[str] = None) -> str:
    """平台默认监管数据目录（只作兜底，显式配置/环境变量优先）。

    macOS 与 Monitor 完全一致：~/Library/Application Support/
    DeepSeekWorkerMonitor，从而共享同一个 0600 ingress-token 与
    hermes-pending 离线队列。其他平台遵循本机数据目录惯例
    （Windows 为 %LOCALAPPDATA%/DeepSeekWorkerMonitor；其他平台为
    XDG_DATA_HOME/DeepSeekWorkerMonitor 或 ~/.local/share/
    DeepSeekWorkerMonitor），避免写 ~/.hermes。只使用
    os.path.expanduser，绝不硬编码用户名。
    """
    current = platform if platform is not None else sys.platform
    if current == "darwin":
        return os.path.join(
            os.path.expanduser("~"),
            "Library",
            "Application Support",
            "DeepSeekWorkerMonitor",
        )
    if current in ("win32", "cygwin"):
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data and local_app_data.strip():
            return os.path.abspath(
                os.path.join(
                    os.path.expanduser(local_app_data.strip()),
                    "DeepSeekWorkerMonitor",
                )
            )
        return os.path.join(
            os.path.expanduser("~"),
            "AppData",
            "Local",
            "DeepSeekWorkerMonitor",
        )
    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    if xdg_data_home and xdg_data_home.strip():
        return os.path.abspath(
            os.path.join(
                os.path.expanduser(xdg_data_home.strip()),
                "DeepSeekWorkerMonitor",
            )
        )
    return os.path.join(
        os.path.expanduser("~"),
        ".local",
        "share",
        "DeepSeekWorkerMonitor",
    )


DEFAULT_DATA_DIR = _default_data_dir()

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ID_LIMIT = 128
_REPLAY_THROTTLE_SECONDS = 15.0


def _log(message: str) -> None:
    """只写不含任何敏感字段的通用日志行。"""
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%f+00:00"
    )


def _scalar(value: Any, limit: int = _ID_LIMIT) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    text = _CONTROL_RE.sub("", value).strip()
    if not text:
        return None
    if len(text) > limit:
        text = text[: max(0, limit - 1)] + "\u2026"
    return text


def _nonneg_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str):
        try:
            number = int(value.strip())
        except (TypeError, ValueError):
            return None
    else:
        return None
    return number if number >= 0 else None


def _load_config(ctx: Any) -> Dict[str, Any]:
    """从 Hermes ctx 读取配置；兼容 config 属性/方法或 get 方法。"""
    config: Dict[str, Any] = {}
    if hasattr(ctx, "config"):
        raw = ctx.config
        if callable(raw):
            try:
                raw = raw()
            except Exception:
                raw = None
        if isinstance(raw, dict):
            config.update(raw)
    if callable(getattr(ctx, "get", None)):
        for key in (
            "data_dir",
            "account_id",
            "source_id",
            "enabled",
            "display_model_whitelist",
            "display_platform_whitelist",
        ):
            try:
                value = ctx.get(key)
                if value is not None:
                    config[key] = value
            except Exception:
                continue
    return config


def _resolve_data_dir(ctx: Any, config: Dict[str, Any]) -> str:
    for candidate in (
        config.get("data_dir"),
        os.environ.get("WHALE_MONITOR_DATA_DIR"),
        os.environ.get("HERMES_DATA_DIR"),
        getattr(ctx, "data_dir", None),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return os.path.abspath(candidate.strip())
    return os.path.abspath(_default_data_dir())


def _whitelist(value: Any, default: Set[str]) -> Set[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set(default)
    result = set()
    for item in value:
        cleaned = _scalar(item, 64)
        if cleaned:
            result.add(cleaned.lower())
    return result or set(default)


class WhaleMonitorPlugin:
    """Hermes 生命周期 -> 鲸鱼娘白名单事件。

    所有回调 fail-open：任何异常只记通用日志，绝不抛给 Hermes、
    绝不修改传入参数。所有事件只含白名单字段。
    """

    def __init__(
        self,
        client: WhaleMonitorClient,
        *,
        model_whitelist: Optional[Set[str]] = None,
        platform_whitelist: Optional[Set[str]] = None,
        enabled: bool = True,
    ) -> None:
        self._client = client
        self._model_whitelist = (
            set(model_whitelist) if model_whitelist else set(DEFAULT_MODEL_WHITELIST)
        )
        self._platform_whitelist = (
            set(platform_whitelist)
            if platform_whitelist
            else set(DEFAULT_PLATFORM_WHITELIST)
        )
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._open_tasks: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._session_tasks: Dict[str, List[Tuple[str, str]]] = {}
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._request_seq = 0
        self._heartbeat_sent = False
        self._last_replay = 0.0

    # ------------------------------------------------------------ install

    def install(self, ctx: Any) -> None:
        registered = 0
        for name in HOOK_NAMES:
            if self._register_hook(ctx, name, getattr(self, name)):
                registered += 1
        if registered == 0:
            raise ValueError(
                "unsupported Hermes plugin context: "
                "no register_hook/on/hook/add_hook method"
            )

    @staticmethod
    def _register_hook(ctx: Any, name: str, fn: Callable[..., Any]) -> bool:
        for method in ("register_hook", "on", "hook", "add_hook", "add_event_listener"):
            if not callable(getattr(ctx, method, None)):
                continue
            try:
                getattr(ctx, method)(name, fn)
                return True
            except TypeError:
                continue
        return False

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _params(args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> Any:
        if kwargs:
            return kwargs
        if args:
            return args[0]
        return {}

    def _guard(self, hook: str, fn: Callable[[Any], None], args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> None:
        if not self._enabled:
            return
        try:
            fn(self._params(args, kwargs))
        except Exception:  # noqa: BLE001 - 回调必须 fail-open
            _log("whale-monitor hook %s skipped" % hook)

    @staticmethod
    def _find(obj: Any, *keys: str) -> Optional[str]:
        """只按白名单键名读取标量/一层嵌套标识，绝不触碰消息正文。"""
        candidates: List[Any] = [obj]
        for key in keys:
            for current in list(candidates):
                if isinstance(current, dict):
                    if key in current:
                        value = current[key]
                        if isinstance(value, dict):
                            for sub in ("id", "session_id", "turn_id", "number"):
                                if sub in value:
                                    return _scalar(value[sub])
                        return _scalar(value)
                elif hasattr(current, key):
                    return _scalar(getattr(current, key))
        return None

    def _model(self, params: Any) -> Optional[str]:
        raw = self._find(params, "model", "model_name", "llm_model")
        if not raw:
            if isinstance(params, dict):
                llm = params.get("llm")
                if isinstance(llm, dict):
                    raw = _scalar(llm.get("model") or llm.get("name"))
        if not raw:
            return None
        lowered = raw.lower()
        return lowered if lowered in self._model_whitelist else None

    def _platform(self, params: Any) -> Optional[str]:
        raw = self._find(params, "platform", "provider", "vendor")
        if not raw:
            return None
        lowered = raw.lower()
        return lowered if lowered in self._platform_whitelist else None

    def _session_id(self, params: Any) -> Optional[str]:
        return self._find(
            params, "session_id", "conversation_id", "thread_id", "session"
        )

    def _turn_id(self, params: Any) -> Optional[str]:
        return self._find(params, "turn_id", "turn_number", "turn")

    def _request_id(self, params: Any, session_id: str, turn_id: str) -> str:
        found = self._find(params, "api_request_id", "request_id", "id")
        if found:
            return found
        with self._lock:
            self._request_seq += 1
            return "hermes:%s:%s:req-%d" % (
                session_id,
                turn_id,
                self._request_seq,
            )

    def _external_task_id(self, session_id: str, turn_id: str) -> str:
        return "hermes:%s:%s" % (session_id, turn_id)

    def _display_task(self, model: Optional[str], platform: Optional[str]) -> str:
        parts = ["Hermes"]
        if model and model in self._model_whitelist:
            parts.append(model)
        if platform and platform in self._platform_whitelist:
            parts.append(platform)
        return " · ".join(parts)

    @staticmethod
    def _extract_usage(params: Any) -> Dict[str, Optional[int]]:
        """只读 usage 元数据；绝不读 response/request 正文。"""
        if not isinstance(params, dict):
            return {"input_tokens": None, "output_tokens": None, "cached_tokens": None}
        usage = params.get("usage")
        if usage is None:
            usage = params.get("usage_data")
        if not isinstance(usage, dict):
            usage = {}
        return {
            "input_tokens": _nonneg_int(
                usage.get("input_tokens")
                if "input_tokens" in usage
                else params.get("input_tokens")
            ),
            "output_tokens": _nonneg_int(
                usage.get("output_tokens")
                if "output_tokens" in usage
                else params.get("output_tokens")
            ),
            "cached_tokens": _nonneg_int(
                usage.get("cache_read_tokens")
                if "cache_read_tokens" in usage
                else usage.get("cached_input_tokens")
                if "cached_input_tokens" in usage
                else params.get("cache_read_tokens")
            ),
        }

    def _emit(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """发送事件并机会性回放离线队列（限流，避免阻塞钩子）。"""
        result = self._client.send(event)
        try:
            now = time.monotonic()
            if (
                self._client.pending_count() > 0
                and now - self._last_replay >= _REPLAY_THROTTLE_SECONDS
            ):
                self._last_replay = now
                self._client.replay(5)
        except Exception:  # noqa: BLE001 - 回放失败不阻塞
            _log("whale-monitor replay skipped")
        return result

    def _ensure_heartbeat(self) -> None:
        if self._heartbeat_sent:
            return
        result = self._emit(
            {
                "event_id": make_event_id("sources-heartbeat", self._client.source_id),
                "event_type": "sources/heartbeat",
                "source_id": self._client.source_id,
                "occurred_at": _now_iso(),
                "kind": "hermes",
                "display_name": "Hermes",
                "health": "ok",
            }
        )
        if result.get("ok"):
            self._heartbeat_sent = True

    def _task_record(
        self, session_id: str, turn_id: str, model: Optional[str], platform: Optional[str]
    ) -> Dict[str, Any]:
        now = _now_iso()
        external_task_id = self._external_task_id(session_id, turn_id)
        return {
            "external_task_id": external_task_id,
            "started_at": now,
            "model": model,
            "platform": platform,
            "requests": {},
        }

    def _open_task(
        self, session_id: str, turn_id: str
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._open_tasks.get((session_id, turn_id))

    def _begin_task(
        self, session_id: str, turn_id: str, model: Optional[str], platform: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        key = (session_id, turn_id)
        with self._lock:
            record = self._open_tasks.get(key)
            if record is not None:
                return record
            record = self._task_record(session_id, turn_id, model, platform)
            self._open_tasks[key] = record
            self._session_tasks.setdefault(session_id, []).append(key)
        self._ensure_heartbeat()
        event = {
            "event_id": make_event_id(
                "tasks-start",
                record["external_task_id"] + ":" + record["started_at"],
            ),
            "event_type": "tasks/start",
            "source_id": self._client.source_id,
            "account_id": self._client.account_id,
            "occurred_at": record["started_at"],
            "external_task_id": record["external_task_id"],
            "display_task": self._display_task(model, platform),
        }
        if model:
            event["model"] = model
        self._emit(event)
        return record

    def _ensure_request(
        self,
        record: Dict[str, Any],
        session_id: str,
        turn_id: str,
        request_id: str,
    ) -> None:
        with self._lock:
            existing = record["requests"].get(request_id)
            if existing is not None:
                return
            started_at = _now_iso()
            record["requests"][request_id] = {
                "started_at": started_at,
                "closed": False,
            }
        event = {
            "event_id": make_event_id("requests-start", request_id),
            "event_type": "requests/start",
            "source_id": self._client.source_id,
            "occurred_at": started_at,
            "external_task_id": record["external_task_id"],
            "external_request_id": request_id,
        }
        if record.get("model"):
            event["model"] = record["model"]
        self._emit(event)

    def _end_request(
        self,
        record: Dict[str, Any],
        request_id: str,
        *,
        status: str,
        usage: Optional[Dict[str, Optional[int]]] = None,
    ) -> None:
        with self._lock:
            entry = record["requests"].get(request_id)
            if entry is None:
                return
            if entry.get("closed"):
                return
            entry["closed"] = True
        event = {
            "event_id": make_event_id("requests-end", request_id),
            "event_type": "requests/end",
            "source_id": self._client.source_id,
            "ended_at": _now_iso(),
            "external_task_id": record["external_task_id"],
            "external_request_id": request_id,
            "status": status,
        }
        if usage:
            mapped = {
                "input_tokens": (usage.get("input_tokens") or 0)
                + (usage.get("cached_tokens") or 0),
                "cached_tokens": usage.get("cached_tokens"),
                "output_tokens": usage.get("output_tokens"),
            }
            if mapped["input_tokens"] or mapped["cached_tokens"] or mapped["output_tokens"]:
                event["input_tokens"] = mapped["input_tokens"]
                event["cached_tokens"] = mapped["cached_tokens"] or 0
                event["output_tokens"] = mapped["output_tokens"] or 0
        # 刻意不发送 upstream_cost/error/currency：避免本地计价重复、不泄漏正文。
        self._emit(event)

    def _end_task(self, session_id: str, turn_id: str) -> None:
        key = (session_id, turn_id)
        with self._lock:
            record = self._open_tasks.pop(key, None)
            tasks = self._session_tasks.get(session_id)
            if tasks is not None and key in tasks:
                tasks.remove(key)
                if not tasks:
                    self._session_tasks.pop(session_id, None)
        if record is None:
            return
        for request_id in list(record["requests"].keys()):
            self._end_request(record, request_id, status="ended")
        event = {
            "event_id": make_event_id(
                "tasks-end",
                record["external_task_id"] + ":" + record["started_at"],
            ),
            "event_type": "tasks/end",
            "source_id": self._client.source_id,
            "ended_at": _now_iso(),
            "external_task_id": record["external_task_id"],
            "exit_status": "ended",
        }
        self._emit(event)

    # ------------------------------------------------------------ hooks

    def on_session_start(self, *args: Any, **kwargs: Any) -> None:
        def handle(params: Any) -> None:
            session_id = self._session_id(params)
            if not session_id:
                return
            with self._lock:
                self._sessions.setdefault(
                    session_id, {"started_at": _now_iso()}
                )

        self._guard("on_session_start", handle, args, kwargs)

    def pre_llm_call(self, *args: Any, **kwargs: Any) -> None:
        """只用于 turn 生命周期；绝不读取 user_message/history。"""

        def handle(params: Any) -> None:
            session_id = self._session_id(params)
            turn_id = self._turn_id(params)
            if not session_id or not turn_id:
                return
            model = self._model(params)
            platform = self._platform(params)
            self._begin_task(session_id, turn_id, model, platform)

        self._guard("pre_llm_call", handle, args, kwargs)

    def pre_api_request(self, *args: Any, **kwargs: Any) -> None:
        def handle(params: Any) -> None:
            session_id = self._session_id(params)
            turn_id = self._turn_id(params)
            if not session_id or not turn_id:
                return
            record = self._open_task(session_id, turn_id)
            if record is None:
                return
            request_id = self._request_id(params, session_id, turn_id)
            self._ensure_request(record, session_id, turn_id, request_id)

        self._guard("pre_api_request", handle, args, kwargs)

    def post_api_request(self, *args: Any, **kwargs: Any) -> None:
        def handle(params: Any) -> None:
            session_id = self._session_id(params)
            turn_id = self._turn_id(params)
            if not session_id or not turn_id:
                return
            record = self._open_task(session_id, turn_id)
            if record is None:
                return
            request_id = self._request_id(params, session_id, turn_id)
            self._ensure_request(record, session_id, turn_id, request_id)
            self._end_request(
                record,
                request_id,
                status="ended",
                usage=self._extract_usage(params),
            )

        self._guard("post_api_request", handle, args, kwargs)

    def api_request_error(self, *args: Any, **kwargs: Any) -> None:
        def handle(params: Any) -> None:
            session_id = self._session_id(params)
            turn_id = self._turn_id(params)
            if not session_id or not turn_id:
                return
            record = self._open_task(session_id, turn_id)
            if record is None:
                return
            request_id = self._request_id(params, session_id, turn_id)
            self._ensure_request(record, session_id, turn_id, request_id)
            # 刻意不读取/发送 error 正文，只标记请求失败。
            self._end_request(record, request_id, status="failed")

        self._guard("api_request_error", handle, args, kwargs)

    def post_llm_call(self, *args: Any, **kwargs: Any) -> None:
        def handle(params: Any) -> None:
            session_id = self._session_id(params)
            turn_id = self._turn_id(params)
            if not session_id or not turn_id:
                return
            self._end_task(session_id, turn_id)

        self._guard("post_llm_call", handle, args, kwargs)

    def on_session_end(self, *args: Any, **kwargs: Any) -> None:
        def handle(params: Any) -> None:
            session_id = self._session_id(params)
            if not session_id:
                return
            with self._lock:
                keys = list(self._session_tasks.get(session_id) or [])
            for key in keys:
                self._end_task(key[0], key[1])
            with self._lock:
                self._sessions.pop(session_id, None)

        self._guard("on_session_end", handle, args, kwargs)

    def finalize(self, *args: Any, **kwargs: Any) -> None:
        def handle(params: Any) -> None:
            # 先回放离线事件（任务开始等），再关闭内存中仍打开的任务，
            # 最后再回放一次结束事件，保证服务端生命周期顺序正确。
            with contextlib.suppress(Exception):
                self._client.replay(50)
            with self._lock:
                keys = list(self._open_tasks.keys())
            for key in keys:
                self._end_task(key[0], key[1])
            with contextlib.suppress(Exception):
                self._client.replay(50)

        self._guard("finalize", handle, args, kwargs)

    def reset(self, *args: Any, **kwargs: Any) -> None:
        def handle(params: Any) -> None:
            with self._lock:
                keys = list(self._open_tasks.keys())
            for key in keys:
                self._end_task(key[0], key[1])
            with self._lock:
                self._open_tasks.clear()
                self._session_tasks.clear()
                self._sessions.clear()

        self._guard("reset", handle, args, kwargs)


def register(ctx: Any) -> WhaleMonitorPlugin:
    """Hermes 正式入口：读取配置、创建客户端并注册钩子。"""
    config = _load_config(ctx)
    data_dir = _resolve_data_dir(ctx, config)
    client = WhaleMonitorClient(
        data_dir,
        source_id=_scalar(config.get("source_id"), 128) or SOURCE_ID_HERMES,
        account_id=_scalar(config.get("account_id"), 128) or DEFAULT_ACCOUNT_ID,
    )
    plugin = WhaleMonitorPlugin(
        client,
        model_whitelist=_whitelist(
            config.get("display_model_whitelist"), DEFAULT_MODEL_WHITELIST
        ),
        platform_whitelist=_whitelist(
            config.get("display_platform_whitelist"), DEFAULT_PLATFORM_WHITELIST
        ),
        enabled=config.get("enabled", True) is not False,
    )
    plugin.install(ctx)
    return plugin


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


class _FakeTransport(WhaleMonitorTransport):
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: List[Dict[str, Any]] = []

    def post(
        self, url: str, headers: Dict[str, str], body: bytes, timeout: float
    ) -> Tuple[int, Any]:
        if self.fail:
            raise OSError("fake offline")
        self.calls.append(
            {
                "url": url,
                "body": json.loads(body.decode("utf-8")),
            }
        )
        return 200, {"ok": True}


class _ForbiddenDict(dict):
    """任何对敏感字段的读取都会抛错，用于证明插件从未读取。"""

    FORBIDDEN = (
        "user_message",
        "messages",
        "history",
        "prompt",
        "response",
        "request",
        "assistant_message",
        "error",
        "content",
        "conversation",
        "conversation_history",
        "request_body",
        "response_body",
        "api_key",
        "authorization",
    )

    def get(self, key: str, default: Any = None) -> Any:
        if key in self.FORBIDDEN:
            raise AssertionError("forbidden key was read: %s" % key)
        return dict.get(self, key, default)

    def __contains__(self, key: Any) -> bool:
        if key in self.FORBIDDEN:
            raise AssertionError("forbidden key was probed: %s" % key)
        return dict.__contains__(self, key)


class _FakeCtx:
    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}
        self.hooks: Dict[str, Callable[..., Any]] = {}

    def register_hook(self, name: str, fn: Callable[..., Any]) -> None:
        self.hooks[name] = fn

    def on(self, name: str, fn: Callable[..., Any]) -> None:
        self.hooks[name] = fn


class _FakeCtxWithDataDir(_FakeCtx):
    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        data_dir: Optional[str] = None,
    ) -> None:
        super().__init__(config)
        self.data_dir = data_dir


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _allowed_keys() -> Set[str]:
    from whale_monitor_client import (
        REQUEST_END_ALLOWED,
        REQUEST_START_ALLOWED,
        SOURCE_HEARTBEAT_ALLOWED,
        TASK_END_ALLOWED,
        TASK_START_ALLOWED,
    )

    result: Set[str] = set()
    for values in (
        TASK_START_ALLOWED,
        TASK_END_ALLOWED,
        REQUEST_START_ALLOWED,
        REQUEST_END_ALLOWED,
        SOURCE_HEARTBEAT_ALLOWED,
    ):
        result |= values
    return result


def _make_plugin(data_dir: str, transport: WhaleMonitorTransport) -> WhaleMonitorPlugin:
    client = WhaleMonitorClient(data_dir, transport=transport)
    return WhaleMonitorPlugin(client)


def _test_register():
    import tempfile

    with tempfile.TemporaryDirectory() as data_dir:
        ctx = _FakeCtx({"data_dir": data_dir, "account_id": "hermes-deepseek"})
        plugin = register(ctx)
        _check(plugin is not None, "register returns plugin")
        for name in HOOK_NAMES:
            _check(name in ctx.hooks, "hook registered: %s" % name)


def _test_default_data_dir_and_precedence():
    import tempfile

    home = os.path.expanduser("~")
    mac_default = os.path.abspath(
        os.path.join(home, "Library", "Application Support", "DeepSeekWorkerMonitor")
    )
    linux_default = os.path.abspath(
        os.path.join(home, ".local", "share", "DeepSeekWorkerMonitor")
    )
    _check(
        os.path.abspath(_default_data_dir("darwin")) == mac_default,
        "macOS default must match Monitor data dir",
    )
    _check(
        os.path.abspath(_default_data_dir("linux")) == linux_default,
        "non-macOS default must use user data dir",
    )
    for name in (mac_default, linux_default):
        _check(".hermes" not in name, "legacy ~/.hermes default removed")

    old_xdg = os.environ.pop("XDG_DATA_HOME", None)
    old_whale = os.environ.pop("WHALE_MONITOR_DATA_DIR", None)
    old_hermes = os.environ.pop("HERMES_DATA_DIR", None)
    old_local_app_data = os.environ.pop("LOCALAPPDATA", None)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            xdg = os.path.join(tmp, "xdg")
            os.environ["XDG_DATA_HOME"] = xdg
            _check(
                os.path.abspath(_default_data_dir("linux"))
                == os.path.abspath(os.path.join(xdg, "DeepSeekWorkerMonitor")),
                "XDG_DATA_HOME honored for non-macOS default",
            )
            with tempfile.TemporaryDirectory() as win_root:
                os.environ["LOCALAPPDATA"] = win_root
                _check(
                    os.path.abspath(_default_data_dir("win32"))
                    == os.path.abspath(
                        os.path.join(win_root, "DeepSeekWorkerMonitor")
                    ),
                    "Windows default uses LOCALAPPDATA",
                )
                os.environ.pop("LOCALAPPDATA", None)
                _check(
                    os.path.abspath(_default_data_dir("win32"))
                    == os.path.abspath(
                        os.path.join(
                            os.path.expanduser("~"),
                            "AppData",
                            "Local",
                            "DeepSeekWorkerMonitor",
                        )
                    ),
                    "Windows default fallback path",
                )
            ctx_dir = os.path.join(tmp, "ctx")
            hermes_dir = os.path.join(tmp, "hermes")
            whale_dir = os.path.join(tmp, "whale")
            config_dir = os.path.join(tmp, "config")

            plain = _FakeCtx()
            _check(
                _resolve_data_dir(plain, {})
                == os.path.abspath(_default_data_dir()),
                "no override -> platform default",
            )
            _check(
                _resolve_data_dir(_FakeCtxWithDataDir(data_dir=ctx_dir), {})
                == os.path.abspath(ctx_dir),
                "ctx.data_dir attr honored",
            )
            os.environ["HERMES_DATA_DIR"] = hermes_dir
            _check(
                _resolve_data_dir(_FakeCtxWithDataDir(data_dir=ctx_dir), {})
                == os.path.abspath(hermes_dir),
                "HERMES_DATA_DIR beats ctx.data_dir",
            )
            os.environ["WHALE_MONITOR_DATA_DIR"] = whale_dir
            _check(
                _resolve_data_dir(_FakeCtxWithDataDir(data_dir=ctx_dir), {})
                == os.path.abspath(whale_dir),
                "WHALE_MONITOR_DATA_DIR beats HERMES_DATA_DIR",
            )
            _check(
                _resolve_data_dir(
                    _FakeCtxWithDataDir(data_dir=ctx_dir),
                    {"data_dir": config_dir},
                )
                == os.path.abspath(config_dir),
                "config data_dir beats all overrides",
            )
            os.environ["WHALE_MONITOR_DATA_DIR"] = "   "
            _check(
                _resolve_data_dir(_FakeCtxWithDataDir(data_dir=ctx_dir), {})
                == os.path.abspath(hermes_dir),
                "blank WHALE_MONITOR_DATA_DIR ignored",
            )

            os.environ.pop("WHALE_MONITOR_DATA_DIR", None)
            os.environ.pop("HERMES_DATA_DIR", None)
            plugin = register(_FakeCtx())
            _check(
                plugin._client.data_dir == os.path.abspath(_default_data_dir()),
                "register resolves platform default",
            )
            plugin = register(
                _FakeCtxWithDataDir(
                    {"data_dir": config_dir}, data_dir=ctx_dir
                )
            )
            _check(
                plugin._client.data_dir == os.path.abspath(config_dir),
                "register resolves config data_dir",
            )
    finally:
        if old_xdg is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = old_xdg
        if old_whale is None:
            os.environ.pop("WHALE_MONITOR_DATA_DIR", None)
        else:
            os.environ["WHALE_MONITOR_DATA_DIR"] = old_whale
        if old_hermes is None:
            os.environ.pop("HERMES_DATA_DIR", None)
        else:
            os.environ["HERMES_DATA_DIR"] = old_hermes
        if old_local_app_data is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = old_local_app_data


def _test_lifecycle_whitelist_and_usage():
    import json as _json
    import tempfile

    with tempfile.TemporaryDirectory() as data_dir:
        transport = _FakeTransport()
        plugin = _make_plugin(data_dir, transport)
        plugin.on_session_start(
            _ForbiddenDict({"session_id": "s1", "conversation": {"id": "s1"}})
        )
        plugin.pre_llm_call(
            _ForbiddenDict(
                {
                    "session_id": "s1",
                    "turn_id": "t1",
                    "model": "deepseek-v4-flash",
                    "platform": "deepseek",
                    "user_message": "TOP SECRET",
                    "messages": [{"role": "user", "content": "TOP SECRET"}],
                    "history": [{"content": "TOP SECRET"}],
                }
            )
        )
        plugin.pre_api_request(
            _ForbiddenDict(
                {
                    "session_id": "s1",
                    "turn_id": "t1",
                    "api_request_id": "r1",
                    "model": "deepseek-v4-flash",
                    "request": {"body": "TOP SECRET"},
                }
            )
        )
        plugin.post_api_request(
            _ForbiddenDict(
                {
                    "session_id": "s1",
                    "turn_id": "t1",
                    "api_request_id": "r1",
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cache_read_tokens": 3,
                    },
                    "response": {"content": "TOP SECRET"},
                    "assistant_message": {"content": "TOP SECRET"},
                }
            )
        )
        plugin.api_request_error(
            _ForbiddenDict(
                {
                    "session_id": "s1",
                    "turn_id": "t1",
                    "api_request_id": "r2",
                    "error": {"message": "TOP SECRET"},
                }
            )
        )
        plugin.post_llm_call(_ForbiddenDict({"session_id": "s1", "turn_id": "t1"}))

        events = [call["body"] for call in transport.calls]
        types = [event["event_type"] for event in events]
        _check(
            types
            == [
                "sources/heartbeat",
                "tasks/start",
                "requests/start",
                "requests/end",
                "requests/start",
                "requests/end",
                "tasks/end",
            ],
            "lifecycle event order: %r" % types,
        )
        allowed = _allowed_keys()
        forbidden = ("prompt", "response", "user_message", "messages", "history",
                     "assistant_message", "error", "content", "upstream_cost")
        task_start = events[1]
        _check(
            task_start["display_task"] == "Hermes · deepseek-v4-flash · deepseek",
            "display_task whitelist",
        )
        _check(task_start["account_id"] == "hermes-deepseek", "default account")
        _check(task_start["source_id"] == "hermes", "source id")
        req_end = events[3]
        _check(
            req_end["input_tokens"] == 13
            and req_end["cached_tokens"] == 3
            and req_end["output_tokens"] == 5,
            "CanonicalUsage mapping",
        )
        fail_end = events[5]
        _check(fail_end["status"] == "failed", "error request marked failed")
        _check("error" not in fail_end, "error body never sent")
        for event in events:
            for key in event:
                _check(key in allowed, "unknown event key %s" % key)
                _check(key not in forbidden, "forbidden key sent %s" % key)
            _check("upstream_cost" not in event, "upstream_cost never sent")
            _check(
                _json.dumps(event).find("TOP SECRET") == -1,
                "secret content leaked",
            )


def _test_duplicate_end_and_reset():
    import tempfile

    with tempfile.TemporaryDirectory() as data_dir:
        transport = _FakeTransport()
        plugin = _make_plugin(data_dir, transport)
        params = {"session_id": "s2", "turn_id": "t1"}
        plugin.pre_llm_call(params)
        plugin.post_llm_call(params)
        plugin.post_llm_call(params)
        plugin.finalize()
        end_count = sum(
            1 for call in transport.calls if call["body"]["event_type"] == "tasks/end"
        )
        _check(end_count == 1, "duplicate end suppressed")
        plugin.reset()
        _check(len(plugin._open_tasks) == 0, "reset clears state")


def _test_offline_replay_and_fail_open():
    import tempfile

    with tempfile.TemporaryDirectory() as data_dir:
        offline = _FakeTransport(fail=True)
        plugin = _make_plugin(data_dir, offline)
        params = {"session_id": "s3", "turn_id": "t1", "model": "deepseek-v4-flash"}
        plugin.pre_llm_call(params)
        _check(plugin._client.pending_count() >= 1, "offline event queued")
        _check(plugin._client.pending_count() <= 3, "pending bounded")
        online = _FakeTransport()
        plugin._client.transport = online
        plugin.finalize()
        _check(plugin._client.pending_count() == 0, "replay flushed on finalize")
        _check(len(online.calls) >= 2, "replayed events posted")
        # fail-open：垃圾参数不得抛异常。
        plugin.pre_llm_call(object())
        plugin.post_api_request({"unexpected": 1})
        plugin.api_request_error(None)


def _test_display_whitelist_and_late_request():
    import tempfile

    with tempfile.TemporaryDirectory() as data_dir:
        transport = _FakeTransport()
        plugin = _make_plugin(data_dir, transport)
        plugin.pre_llm_call(
            {
                "session_id": "s4",
                "turn_id": "t1",
                "model": "unknown-model-x",
                "platform": "mystery-vendor",
            }
        )
        events = [call["body"] for call in transport.calls]
        task_start = events[-1]
        _check(
            task_start["event_type"] == "tasks/start"
            and task_start["display_task"] == "Hermes",
            "unknown model/platform omitted from display",
        )
        _check("model" not in task_start, "unknown model not sent")
        # 未先开任务时，API 钩子不发送任何事件。
        before = len(transport.calls)
        plugin.pre_api_request({"session_id": "s4", "turn_id": "t9", "request_id": "r9"})
        plugin.post_api_request({"session_id": "s4", "turn_id": "t9", "request_id": "r9"})
        _check(len(transport.calls) == before, "orphan API hooks produce nothing")


def run_self_check() -> int:
    checks = [
        ("register registers all hooks", _test_register),
        (
            "default data dir and override precedence",
            _test_default_data_dir_and_precedence,
        ),
        ("lifecycle whitelist/usage/no secrets", _test_lifecycle_whitelist_and_usage),
        ("duplicate end suppressed and reset clears", _test_duplicate_end_and_reset),
        ("offline replay and fail-open", _test_offline_replay_and_fail_open),
        ("display whitelist and orphan requests", _test_display_whitelist_and_late_request),
    ]
    failed = 0
    for name, function in checks:
        try:
            function()
            print("PASS  " + name)
        except Exception as exc:  # noqa: BLE001 - self-check reports any failure
            failed += 1
            print("FAIL  %s: %s" % (name, exc))
    print(
        "%d/%d plugin self-checks passed"
        % (len(checks) - failed, len(checks))
    )
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--self-check" in argv:
        return run_self_check()
    print(
        "usage: python3 hermes-plugin/whale-monitor/__init__.py --self-check",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
