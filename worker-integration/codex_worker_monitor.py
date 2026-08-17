#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepSeek Worker 统一监管生命周期/Token 上报 helper（零第三方依赖）。

被 worker-integration/deepseek-worker 调用，向本机 127.0.0.1:4174/api/v1
上报白名单事件：tasks/start、requests/start、requests/end、tasks/end。

传输复用 clients/whale_monitor_client.py：
  * loopback HTTP 超时 <=0.5 秒，任何失败 fail-open，绝不影响 Worker 结果；
  * 0600/5MB 原子离线队列（codex-worker-pending/），按 event_id 幂等回放；
  * 数据目录默认 ~/Library/Application Support/DeepSeekWorkerMonitor，
    复用其中的 0600 ingress-token。

严格白名单，只上报：
  source_id=codex-worker、随机稳定的 run/task/request id、经过清洗截断的
  YAML task 标题、固定 model/reasoning、时间、PID、退出状态/码，以及
  Codex --json 最终 turn.completed usage 中的 input/output/cached 数字
  （真实信封为顶层 type+usage，cached_input_tokens 映射为 cached_tokens；
  reasoning_output_tokens / cache_write_input_tokens 不读取）。
  account_id=codex-deepseek 只出现在 tasks/start|end；requests/* 与
  heartbeat 不携带 account_id（账户从任务继承），发送前清洗仍会剥离。

绝不读取、记录、打印或转发：goal/constraints/deliverables、prompt、
system/user 消息、命令全文、agent 回复、文件内容、API Key 或错误正文。

自检（全部使用假 HTTP 传输、临时目录、假 Codex 命令，不访问外网）：
  python3 codex_worker_monitor.py --self-check
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from clients.whale_monitor_client import (
    DEFAULT_PORT,
    PENDING_REPLAY_BATCH,
    REQUEST_END_ALLOWED,
    REQUEST_START_ALLOWED,
    SOURCE_ID_CODEX_WORKER,
    SOURCE_HEARTBEAT_ALLOWED,
    TASK_END_ALLOWED,
    TASK_START_ALLOWED,
    WhaleMonitorTransport,
    WhaleMonitorClient,
    make_event_id,
    sanitize_event,
)

SOURCE_ID = SOURCE_ID_CODEX_WORKER
ACCOUNT_ID = "codex-deepseek"
MODEL = "deepseek-v4-flash"
REASONING = "max"
PENDING_DIRNAME = "codex-worker-pending"
DEFAULT_DATA_DIR = os.path.join(
    os.path.expanduser("~"), "Library", "Application Support", "DeepSeekWorkerMonitor"
)
ENV_DATA_DIR = "DEEPSEEK_WORKER_MONITOR_DIR"
ENV_PORT = "DEEPSEEK_WORKER_MONITOR_PORT"
ENV_FAKE_HTTP = "DEEPSEEK_WORKER_MONITOR_FAKE_HTTP"

_TURN_COMPLETED = {"turn.completed", "turn_completed"}
_USAGE_KEYS = ("input_tokens", "output_tokens", "cached_tokens")
# 真实 Codex turn.completed usage 的缓存字段名；上报目标键统一为 cached_tokens。
_REAL_CACHED_INPUT_KEY = "cached_input_tokens"
# 既有测试夹具/旧事件使用的兼容缓存字段名（真实字段缺失/非法时才回退）。
_LEGACY_CACHED_KEY = "cached_tokens"
_CACHED_SOURCE_KEYS = (_REAL_CACHED_INPUT_KEY, _LEGACY_CACHED_KEY)
_PRIVACY_KEYS = (
    "goal",
    "constraints",
    "deliverables",
    "prompt",
    "user_message",
    "system",
    "command",
    "reply",
    "content",
    "error",
    "api_key",
    "authorization",
    "messages",
    "history",
)


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _strict_int(value: Any) -> Optional[int]:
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


def _nonneg_int(value: Any) -> Optional[int]:
    number = _strict_int(value)
    if number is None or number < 0:
        return None
    return number


def _normalize_usage(raw_usage: Dict[str, Any]) -> Dict[str, int]:
    """把白名单 usage 归一化为 Monitor 的 input/output/cached 三个数字。

    真实 Codex turn.completed 的 cached_input_tokens 映射为 cached_tokens；
    兼容字段 cached_tokens 仅在真实字段缺失/非法时才作为回退。
    reasoning_output_tokens、cache_write_input_tokens 等一律不读取，绝不重复
    计算。非法/负数/布尔值按既有规则拒绝（省略对应键）；cached > input 时
    夹紧到 input，保证 cached 始终是 input 的子集，且单项异常不会把其他
    合法 usage 清零。
    """
    parsed: Dict[str, int] = {}
    input_tokens = _nonneg_int(raw_usage.get("input_tokens"))
    output_tokens = _nonneg_int(raw_usage.get("output_tokens"))
    cached_tokens: Optional[int] = None
    for key in _CACHED_SOURCE_KEYS:
        if key in raw_usage:
            candidate = _nonneg_int(raw_usage.get(key))
            if candidate is not None:
                cached_tokens = candidate
                break
    if input_tokens is not None:
        parsed["input_tokens"] = input_tokens
    if output_tokens is not None:
        parsed["output_tokens"] = output_tokens
    if cached_tokens is not None:
        if input_tokens is not None:
            cached_tokens = min(cached_tokens, input_tokens)
        parsed["cached_tokens"] = cached_tokens
    return parsed


def extract_usage(event_file: str) -> Dict[str, int]:
    """只从 Codex --json 事件文件提取最终 turn.completed 的 usage 数字。

    优先识别真实 Codex 顶层信封：{"type":"turn.completed","usage":{...}}；
    兼容既有信封：{"event_type":"turn.completed","payload":{"usage":{...}}}。
    仅接受 turn.completed / turn_completed 两种事件类型，其他事件即使带
    usage 也忽略。
    仅取 _USAGE_KEYS 三个白名单目标键；真实 Codex 的 cached_input_tokens
    映射为 cached_tokens（缺失时兼容 cached_tokens 字段），
    reasoning_output_tokens / cache_write_input_tokens 等绝不读取（不重复
    计算）。最后一个带 usage 的 turn.completed 覆盖先前值；非法值只省略
    对应键、cached > input 夹紧，缺失 usage 返回空，绝不读取或转发其他字段。
    """
    usage: Dict[str, int] = {}
    if not event_file:
        return usage
    try:
        with open(event_file, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                real_type = event.get("type")
                if isinstance(real_type, str):
                    # 真实 Codex --json 信封：顶层 type + usage，优先识别。
                    event_type = real_type
                    raw_usage = event.get("usage")
                else:
                    event_type = event.get("event_type")
                    if not isinstance(event_type, str):
                        continue
                    payload = event.get("payload")
                    raw_usage = (
                        payload.get("usage")
                        if isinstance(payload, dict) and isinstance(payload.get("usage"), dict)
                        else (event.get("usage") if isinstance(event.get("usage"), dict) else None)
                    )
                if event_type not in _TURN_COMPLETED:
                    continue
                if not isinstance(raw_usage, dict):
                    continue
                usage = _normalize_usage(raw_usage)
    except (OSError, UnicodeError):
        return {}
    return usage


class _FileTransport(WhaleMonitorTransport):
    """自检专用假 HTTP 传输：把请求原样追加到 JSONL 文件，绝不联网。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.RLock()

    def post(
        self, url: str, headers: Dict[str, str], body: bytes, timeout: float
    ) -> Tuple[int, Any]:
        payload = json.loads(body.decode("utf-8"))
        with self.lock:
            with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(
                    json.dumps({"url": url, "body": payload}, ensure_ascii=False) + "\n"
                )
        return 200, {"ok": True}


def make_client() -> WhaleMonitorClient:
    data_dir = os.environ.get(ENV_DATA_DIR) or DEFAULT_DATA_DIR
    try:
        port = int(os.environ.get(ENV_PORT) or str(DEFAULT_PORT))
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    fake_http = os.environ.get(ENV_FAKE_HTTP)
    return WhaleMonitorClient(
        data_dir,
        source_id=SOURCE_ID,
        account_id=ACCOUNT_ID,
        port=port,
        pending_dirname=PENDING_DIRNAME,
        transport=_FileTransport(fake_http) if fake_http else None,
    )


def _base(
    event_type: str, run_id: str, *, with_account: bool = True
) -> Dict[str, Any]:
    event = {
        "event_type": event_type,
        "event_id": make_event_id(event_type.replace("/", "-"), run_id),
        "source_id": SOURCE_ID,
        "occurred_at": _now_iso(),
    }
    # 后端契约：account_id 只随任务事件；request 账户从 task 继承。
    if with_account:
        event["account_id"] = ACCOUNT_ID
    return event


def task_start_event(
    run_id: str,
    display_task: Optional[str] = None,
    model: Optional[str] = None,
    reasoning: Optional[str] = None,
    pid: Any = None,
    occurred_at: Optional[str] = None,
) -> Dict[str, Any]:
    event = _base("tasks/start", run_id)
    event["task_id"] = run_id
    event["external_task_id"] = run_id
    event["model"] = model or MODEL
    event["reasoning"] = reasoning or REASONING
    clean_pid = _strict_int(pid) if pid is not None else os.getpid()
    if clean_pid is not None:
        event["pid"] = clean_pid
    if display_task:
        event["display_task"] = display_task
    if occurred_at:
        event["occurred_at"] = occurred_at
    return event


def request_start_event(
    run_id: str,
    request_id: str,
    model: Optional[str] = None,
    occurred_at: Optional[str] = None,
) -> Dict[str, Any]:
    event = _base(
        "requests/start",
        "%s:%s" % (run_id, request_id),
        with_account=False,
    )
    event["task_id"] = run_id
    event["external_task_id"] = run_id
    event["request_id"] = request_id
    event["external_request_id"] = request_id
    event["model"] = model or MODEL
    if occurred_at:
        event["occurred_at"] = occurred_at
    return event


def request_end_event(
    run_id: str,
    request_id: str,
    status: str = "ended",
    usage: Optional[Dict[str, int]] = None,
    ended_at: Optional[str] = None,
) -> Dict[str, Any]:
    if status not in ("ended", "failed"):
        raise ValueError("request status must be ended or failed")
    event = _base(
        "requests/end",
        "%s:%s" % (run_id, request_id),
        with_account=False,
    )
    event["task_id"] = run_id
    event["external_task_id"] = run_id
    event["request_id"] = request_id
    event["external_request_id"] = request_id
    event["status"] = status
    event["ended_at"] = ended_at or _now_iso()
    event.pop("occurred_at", None)
    if isinstance(usage, dict):
        event.update(_normalize_usage(usage))
    return event


def task_end_event(
    run_id: str,
    exit_status: str = "ended",
    exit_code: Any = 0,
    ended_at: Optional[str] = None,
) -> Dict[str, Any]:
    event = _base("tasks/end", run_id)
    event["task_id"] = run_id
    event["external_task_id"] = run_id
    event["exit_status"] = exit_status or "ended"
    clean_code = _strict_int(exit_code)
    if clean_code is not None:
        event["exit_code"] = clean_code
    event["ended_at"] = ended_at or _now_iso()
    event.pop("occurred_at", None)
    return event


def _send_quietly(client: WhaleMonitorClient, event: Dict[str, Any]) -> Dict[str, Any]:
    # 失败时客户端已转离线队列；这里只吞掉结果，保证调用方不被影响。
    return client.send(event)


def cmd_generate_run_id() -> int:
    print(str(uuid.uuid4()))
    return 0


def cmd_generate_request_id() -> int:
    print(str(uuid.uuid4()))
    return 0


def cmd_task_start(args: argparse.Namespace) -> int:
    if not args.run_id:
        raise ValueError("task-start requires --run-id")
    event = task_start_event(
        args.run_id,
        display_task=args.display_task,
        model=args.model,
        reasoning=args.reasoning,
        pid=args.pid,
        occurred_at=args.occurred_at,
    )
    sanitize_event(event)  # 发送前再次验证白名单
    _send_quietly(make_client(), event)
    return 0


def cmd_request_start(args: argparse.Namespace) -> int:
    if not args.run_id or not args.request_id:
        raise ValueError("request-start requires --run-id and --request-id")
    event = request_start_event(
        args.run_id,
        args.request_id,
        model=args.model,
        occurred_at=args.occurred_at,
    )
    sanitize_event(event)
    _send_quietly(make_client(), event)
    return 0


def cmd_request_end(args: argparse.Namespace) -> int:
    if not args.run_id or not args.request_id:
        raise ValueError("request-end requires --run-id and --request-id")
    usage = extract_usage(args.event_file or "")
    event = request_end_event(
        args.run_id,
        args.request_id,
        status=args.status or "ended",
        usage=usage,
        ended_at=args.ended_at,
    )
    sanitize_event(event)
    _send_quietly(make_client(), event)
    return 0


def cmd_task_end(args: argparse.Namespace) -> int:
    if not args.run_id:
        raise ValueError("task-end requires --run-id")
    event = task_end_event(
        args.run_id,
        exit_status=args.exit_status or "ended",
        exit_code=args.exit_code,
        ended_at=args.ended_at,
    )
    sanitize_event(event)
    _send_quietly(make_client(), event)
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    limit = args.limit or PENDING_REPLAY_BATCH
    result = make_client().replay(batch=limit)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex_worker_monitor.py",
        description="DeepSeek Worker 生命周期/Token 上报 helper",
    )
    parser.add_argument("--generate-run-id", action="store_true", help="打印新 run id")
    parser.add_argument(
        "--generate-request-id", action="store_true", help="打印新 request id"
    )
    parser.add_argument("--self-check", action="store_true", help="运行完整自检")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("task-start", help="上报 tasks/start")
    p.add_argument("--run-id", required=True)
    p.add_argument("--display-task", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--reasoning", default=None)
    p.add_argument("--pid", default=None)
    p.add_argument("--occurred-at", default=None)
    p.set_defaults(func=cmd_task_start)

    p = sub.add_parser("request-start", help="上报 requests/start")
    p.add_argument("--run-id", required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--model", default=None)
    p.add_argument("--occurred-at", default=None)
    p.set_defaults(func=cmd_request_start)

    p = sub.add_parser("request-end", help="上报 requests/end（含 usage）")
    p.add_argument("--run-id", required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--event-file", default=None, help="Codex --json 事件临时文件")
    p.add_argument("--status", default="ended", choices=("ended", "failed"))
    p.add_argument("--ended-at", default=None)
    p.set_defaults(func=cmd_request_end)

    p = sub.add_parser("task-end", help="上报 tasks/end")
    p.add_argument("--run-id", required=True)
    p.add_argument("--exit-status", default="ended")
    p.add_argument("--exit-code", default=0)
    p.add_argument("--ended-at", default=None)
    p.set_defaults(func=cmd_task_end)

    p = sub.add_parser("replay", help="回放离线队列")
    p.add_argument("--limit", type=int, default=PENDING_REPLAY_BATCH)
    p.set_defaults(func=cmd_replay)
    return parser


# ---------------------------------------------------------------------------
# 自检（全部假 HTTP 传输 / 临时目录 / 假 Codex 命令）
# ---------------------------------------------------------------------------


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _read_fake_http(path: str) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    if not os.path.isfile(path):
        return events
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("body"), dict):
                events.append(record["body"])
    return events


_FAKE_CODEX = r"""#!/bin/sh
out=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --output-last-message) out=$2; shift 2 ;;
    --cd) shift 2 ;;
    *) shift ;;
  esac
done
[ -n "$out" ] || exit 9
printf '%s\n' '{"type":"turn.completed","usage":{"input_tokens":11,"output_tokens":7,"cached_input_tokens":3,"cached_tokens":999,"cache_write_input_tokens":2,"reasoning_output_tokens":4,"input_tokens_cache_read":999,"prompt":"should-never-leak"}}'
mode=${FAKE_CODEX_MODE:-success}
case "$mode" in
  exec_error)
    exit 9
    ;;
  protocol_error)
    printf 'not a status line\n' > "$out"
    exit 0
    ;;
  sigint)
    ppid=${PPID:-}
    if [ -n "$ppid" ]; then kill -INT "$ppid" 2>/dev/null || true; fi
    printf 'status: passed\n' > "$out"
    exit 0
    ;;
  sigterm)
    ppid=${PPID:-}
    if [ -n "$ppid" ]; then kill -TERM "$ppid" 2>/dev/null || true; fi
    printf 'status: passed\n' > "$out"
    exit 0
    ;;
  failed)
    printf 'status: failed\n' > "$out"
    exit 0
    ;;
  *)
    printf 'status: passed\n' > "$out"
    exit 0
    ;;
esac
"""


def _write_task_package(path: str, title: str = "Demo worker integration test task") -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(
            "task: %s\n"
            "goal: placeholder goal never reported to monitor\n"
            "acceptance_commands: \"true\"\n"
            "model: deepseek-v4-flash\n"
            "reasoning_effort: max\n"
            "project_access: write\n" % title
        )


def _run_worker(
    fake_codex: str,
    task_package: str,
    project_dir: str,
    monitor_dir: str,
    monitor_port: int,
    snapshot_dir: str,
    log_dir: str,
    mode: str,
    fake_http: Optional[str] = None,
) -> "subprocess.CompletedProcess[str]":
    env = os.environ.copy()
    env.pop("CODEX_DEEPSEEK_WORKER", None)
    env.pop("DEEPSEEK_WORKER_MONITOR_FAKE_HTTP", None)
    env.update(
        {
            "CODEX_BIN": fake_codex,
            "DEEPSEEK_WORKER_MONITOR_DIR": monitor_dir,
            "DEEPSEEK_WORKER_MONITOR_PORT": str(monitor_port),
            "DEEPSEEK_WORKER_SNAPSHOT_DIR": snapshot_dir,
            "DEEPSEEK_WORKER_LOG_DIR": log_dir,
            "FAKE_CODEX_MODE": mode,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if fake_http:
        env["DEEPSEEK_WORKER_MONITOR_FAKE_HTTP"] = fake_http
    worker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deepseek-worker")
    return subprocess.run(
        ["sh", worker, task_package, project_dir],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _assert_common_event_shape(events: Sequence[Dict[str, Any]]) -> None:
    expected_types = [
        "tasks/start",
        "requests/start",
        "requests/end",
        "tasks/end",
    ]
    _check(
        [event.get("event_type") for event in events] == expected_types,
        "event order must be tasks/start, requests/start, requests/end, tasks/end",
    )
    run_ids = {event.get("external_task_id") for event in events}
    _check(len(run_ids) == 1 and "" not in run_ids, "stable run id shared by all events")
    request_ids = {
        event.get("external_request_id")
        for event in events
        if event.get("event_type") in ("requests/start", "requests/end")
    }
    _check(len(request_ids) == 1 and "" not in request_ids, "stable request id")
    for event in events:
        _check(event.get("source_id") == "codex-worker", "source_id=codex-worker")
        if event.get("event_type") in ("tasks/start", "tasks/end"):
            _check(
                event.get("account_id") == "codex-deepseek",
                "task events must carry account_id=codex-deepseek",
            )
        else:
            _check(
                "account_id" not in event,
                "request events must not carry account_id",
            )
        _check(bool(event.get("event_id")), "event_id present")
        _check(bool(event.get("occurred_at") or event.get("ended_at")), "time present")
        for forbidden in _PRIVACY_KEYS:
            _check(forbidden not in event, "forbidden field leaked: %s" % forbidden)


def _assert_no_goal_text(events: Sequence[Dict[str, Any]]) -> None:
    serialized = json.dumps(events, ensure_ascii=False)
    _check("placeholder goal never reported to monitor" not in serialized, "goal text leaked")
    _check("should-never-leak" not in serialized, "codex event content leaked")


def _test_usage_extraction() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "events.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("this is not json\n")
            handle.write(
                '{"event_type":"turn.start","payload":{"usage":{"input_tokens":1}}}\n'
            )
            handle.write(
                '{"event_type":"turn.completed","payload":{"usage":'
                '{"input_tokens":10,"output_tokens":"5","cached_tokens":2.5,'
                '"input_tokens_cache_read":999,"prompt":"secret"}}}\n'
            )
        usage = extract_usage(path)
        _check(
            usage == {"input_tokens": 10, "output_tokens": 5},
            "valid turn.completed usage mapped: %r" % usage,
        )
        _check("input_tokens_cache_read" not in usage, "extra usage fields never copied")
        _check("prompt" not in usage and "secret" not in json.dumps(usage), "usage privacy")

        partial_path = os.path.join(tmp, "partial.jsonl")
        with open(partial_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"event_type":"turn.completed","payload":{"usage":'
                '{"input_tokens":10,"output_tokens":"5","cached_tokens":2.5}}}\n'
            )
            handle.write(
                '{"event_type":"turn_completed","payload":{"usage":'
                '{"input_tokens":"abc","output_tokens":-3,"cached_tokens":4}}}\n'
            )
        _check(
            extract_usage(partial_path) == {"cached_tokens": 4},
            "final turn usage replaces earlier values",
        )

        missing_path = os.path.join(tmp, "missing.jsonl")
        with open(missing_path, "w", encoding="utf-8") as handle:
            handle.write('{"event_type":"turn.completed","payload":{}}\n')
        _check(extract_usage(missing_path) == {}, "missing usage yields no token fields")

        no_usage_after_path = os.path.join(tmp, "no_usage_after.jsonl")
        with open(no_usage_after_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"event_type":"turn.completed","payload":{"usage":{"input_tokens":7}}}\n'
            )
            handle.write('{"event_type":"turn.completed","payload":{}}\n')
        _check(
            extract_usage(no_usage_after_path) == {"input_tokens": 7},
            "turn without usage retains last known usage",
        )

        invalid_only_path = os.path.join(tmp, "invalid_only.jsonl")
        with open(invalid_only_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"event_type":"turn.completed","payload":{"usage":{"input_tokens":7}}}\n'
            )
            handle.write(
                '{"event_type":"turn.completed","payload":{"usage":'
                '{"input_tokens":"bad","output_tokens":-1}}}\n'
            )
        _check(
            extract_usage(invalid_only_path) == {},
            "invalid-only final usage clears token fields",
        )

        _check(extract_usage(os.path.join(tmp, "missing.json")) == {}, "missing file empty")
        _check(extract_usage("") == {}, "empty path empty")


def _test_real_usage_mapping() -> None:
    """真实 Codex 顶层 type+usage 信封回归：39416/273/39168 映射正确。"""
    with tempfile.TemporaryDirectory() as tmp:
        real_path = os.path.join(tmp, "real.jsonl")
        with open(real_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"type":"turn.completed","usage":{"input_tokens":39416,'
                '"cached_input_tokens":39168,"cache_write_input_tokens":0,'
                '"output_tokens":273,"reasoning_output_tokens":193}}\n'
            )
        usage = extract_usage(real_path)
        _check(
            usage
            == {
                "input_tokens": 39416,
                "output_tokens": 273,
                "cached_tokens": 39168,
            },
            "real top-level type+usage mapped: %r" % usage,
        )
        _check(
            "reasoning_output_tokens" not in usage
            and "cache_write_input_tokens" not in usage,
            "reasoning/cache-write never double-counted",
        )

        prefer_path = os.path.join(tmp, "prefer-real.jsonl")
        with open(prefer_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"type":"turn.completed","usage":{"input_tokens":50,'
                '"output_tokens":5,"cached_input_tokens":7,"cached_tokens":99}}\n'
            )
        _check(
            extract_usage(prefer_path)["cached_tokens"] == 7,
            "real cached_input_tokens wins over legacy cached_tokens",
        )

        clamp_path = os.path.join(tmp, "clamp.jsonl")
        with open(clamp_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"type":"turn.completed","usage":{"input_tokens":50,'
                '"output_tokens":5,"cached_input_tokens":60,"cached_tokens":10}}\n'
            )
        _check(
            extract_usage(clamp_path)
            == {"input_tokens": 50, "output_tokens": 5, "cached_tokens": 50},
            "cached > input clamped to input subset",
        )

        invalid_path = os.path.join(tmp, "invalid.jsonl")
        with open(invalid_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"type":"turn.completed","usage":{"input_tokens":50,'
                '"output_tokens":5,"cached_input_tokens":true,'
                '"cached_tokens":10}}\n'
            )
        _check(
            extract_usage(invalid_path)
            == {"input_tokens": 50, "output_tokens": 5, "cached_tokens": 10},
            "invalid real cached rejected, legacy fallback kept",
        )

        negative_path = os.path.join(tmp, "negative.jsonl")
        with open(negative_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"type":"turn.completed","usage":{"input_tokens":50,'
                '"output_tokens":5,"cached_input_tokens":-1}}\n'
            )
        _check(
            extract_usage(negative_path)
            == {"input_tokens": 50, "output_tokens": 5},
            "negative cached rejected without zeroing legal usage",
        )

        no_usage_path = os.path.join(tmp, "no_usage.jsonl")
        with open(no_usage_path, "w", encoding="utf-8") as handle:
            handle.write('{"type":"turn.completed"}\n')
        _check(extract_usage(no_usage_path) == {}, "real turn without usage yields empty")

        no_usage_after_path = os.path.join(tmp, "no_usage_after.jsonl")
        with open(no_usage_after_path, "w", encoding="utf-8") as handle:
            handle.write('{"type":"turn.completed","usage":{"input_tokens":7}}\n')
            handle.write('{"type":"turn.completed"}\n')
        _check(
            extract_usage(no_usage_after_path) == {"input_tokens": 7},
            "real turn without usage retains last known usage",
        )

        invalid_only_path = os.path.join(tmp, "invalid_only.jsonl")
        with open(invalid_only_path, "w", encoding="utf-8") as handle:
            handle.write('{"type":"turn.completed","usage":{"input_tokens":7}}\n')
            handle.write(
                '{"type":"turn.completed","usage":{"input_tokens":"bad",'
                '"output_tokens":-1}}\n'
            )
        _check(
            extract_usage(invalid_only_path) == {},
            "real invalid-only final usage clears token fields",
        )

        non_turn_ignored_path = os.path.join(tmp, "non_turn_ignored.jsonl")
        with open(non_turn_ignored_path, "w", encoding="utf-8") as handle:
            handle.write('{"type":"turn.completed","usage":{"input_tokens":7}}\n')
            handle.write('{"type":"turn.start","usage":{"input_tokens":99}}\n')
            handle.write('{"type":"message","usage":{"output_tokens":99}}\n')
        _check(
            extract_usage(non_turn_ignored_path) == {"input_tokens": 7},
            "non turn.completed events ignored even with usage",
        )

        compat_spelling_path = os.path.join(tmp, "compat_spelling.jsonl")
        with open(compat_spelling_path, "w", encoding="utf-8") as handle:
            handle.write('{"type":"turn_completed","usage":{"input_tokens":4}}\n')
        _check(
            extract_usage(compat_spelling_path) == {"input_tokens": 4},
            "turn_completed compat spelling accepted in real envelope",
        )

        mixed_path = os.path.join(tmp, "mixed.jsonl")
        with open(mixed_path, "w", encoding="utf-8") as handle:
            handle.write(
                '{"type":"turn.completed","usage":{"input_tokens":1},'
                '"event_type":"turn.start","payload":{"usage":{"input_tokens":999}}}\n'
            )
        _check(
            extract_usage(mixed_path) == {"input_tokens": 1},
            "real top-level type+usage wins over legacy event_type/payload",
        )


def _test_event_privacy_and_idempotency() -> None:
    run_id = "run-unit-1"
    request_id = "req-unit-1"
    events = [
        task_start_event(
            run_id,
            display_task="\x00 Unit \t title " + ("x" * 400),
            model="deepseek-v4-flash",
            reasoning="max",
            pid="4242",
        ),
        request_start_event(run_id, request_id, model="deepseek-v4-flash"),
        request_end_event(
            run_id,
            request_id,
            usage={"input_tokens": 1, "output_tokens": 2, "cached_tokens": 3},
        ),
        task_end_event(run_id, exit_status="passed", exit_code=0),
    ]
    allowed_by_type = {
        "tasks/start": TASK_START_ALLOWED,
        "requests/start": REQUEST_START_ALLOWED,
        "requests/end": REQUEST_END_ALLOWED,
        "tasks/end": TASK_END_ALLOWED,
    }
    for event in events:
        cleaned = sanitize_event(event)
        allowed = allowed_by_type[cleaned["event_type"]]
        unexpected = set(cleaned) - allowed
        _check(set(cleaned).issubset(allowed), "unexpected field %r" % unexpected)
        if cleaned["event_type"] in ("tasks/start", "tasks/end"):
            _check(
                cleaned.get("account_id") == ACCOUNT_ID,
                "task event keeps account_id after sanitize",
            )
        else:
            _check(
                "account_id" not in cleaned,
                "request event must not keep account_id after sanitize",
            )
        for forbidden in _PRIVACY_KEYS:
            _check(forbidden not in cleaned, "forbidden key leaked")
    first = events[0]
    cleaned_first = sanitize_event(first)
    raw_title = "\x00 Unit \t title " + ("x" * 400)
    _check(cleaned_first["display_task"] != raw_title, "title cleaned")
    _check(len(cleaned_first["display_task"]) <= 300, "title truncated to 300")
    _check("Unit" in cleaned_first["display_task"], "title content preserved after cleaning")
    _check(cleaned_first["pid"] == 4242, "pid parsed")
    again = task_start_event(run_id, display_task="different", pid=1)
    _check(again["event_id"] == cleaned_first["event_id"], "task start event_id stable per run")
    same_end = request_end_event(run_id, request_id, status="failed")
    original_end = request_end_event(run_id, request_id)
    _check(
        same_end["event_id"] == original_end["event_id"],
        "request end event_id stable per run/request",
    )


def _test_backend_field_contract() -> None:
    """回归：task 事件含 account_id；request/heartbeat 与后端白名单一致不含。"""
    _check(
        "account_id" in TASK_START_ALLOWED and "account_id" in TASK_END_ALLOWED,
        "task whitelist keeps account_id",
    )
    _check(
        "account_id" not in REQUEST_START_ALLOWED
        and "account_id" not in REQUEST_END_ALLOWED
        and "account_id" not in SOURCE_HEARTBEAT_ALLOWED,
        "request/heartbeat whitelist excludes account_id",
    )
    run_id = "run-contract-1"
    request_id = "req-contract-1"
    task_start = task_start_event(run_id, display_task="Contract task")
    request_start = request_start_event(run_id, request_id)
    request_end = request_end_event(
        run_id,
        request_id,
        usage={"input_tokens": 13, "output_tokens": 5, "cached_tokens": 3},
    )
    task_end = task_end_event(run_id)
    _check(task_start.get("account_id") == ACCOUNT_ID, "task start raw event has account")
    _check(task_end.get("account_id") == ACCOUNT_ID, "task end raw event has account")
    _check("account_id" not in request_start, "request start raw event has no account")
    _check("account_id" not in request_end, "request end raw event has no account")
    # 即使有人强行给 request 注入 account_id，发送前清洗也必须剥离。
    injected = dict(request_end, account_id=ACCOUNT_ID)
    cleaned = sanitize_event(injected)
    _check("account_id" not in cleaned, "sanitize strips injected request account_id")
    _check(
        cleaned["input_tokens"] == 13
        and cleaned["output_tokens"] == 5
        and cleaned["cached_tokens"] == 3,
        "usage numbers preserved after strip",
    )
    _check(
        cleaned["event_id"] == request_end["event_id"]
        and cleaned["external_task_id"] == run_id
        and cleaned["external_request_id"] == request_id,
        "event id and task/request association unchanged",
    )


def _test_old_pending_replay_sanitizes_account_id() -> None:
    """旧版本离线队列带 account_id 的 request/heartbeat，重放前必须剥离。"""
    with tempfile.TemporaryDirectory() as tmp:
        monitor_dir = os.path.join(tmp, "monitor")
        pending_dir = os.path.join(monitor_dir, PENDING_DIRNAME)
        os.makedirs(pending_dir)
        old_events = [
            {
                "event_id": "old-codex-req-start-1",
                "event_type": "requests/start",
                "source_id": "codex-worker",
                "occurred_at": "2026-08-08T01:00:00Z",
                "external_task_id": "t-old",
                "external_request_id": "r-old",
                "model": "deepseek-v4-flash",
                "account_id": "codex-deepseek",
            },
            {
                "event_id": "old-codex-req-end-1",
                "event_type": "requests/end",
                "source_id": "codex-worker",
                "occurred_at": "2026-08-08T01:00:00Z",
                "external_task_id": "t-old",
                "external_request_id": "r-old",
                "status": "ended",
                "input_tokens": 13,
                "output_tokens": 5,
                "cached_tokens": 3,
                "account_id": "codex-deepseek",
            },
            {
                "event_id": "old-codex-heartbeat-1",
                "event_type": "sources/heartbeat",
                "source_id": "codex-worker",
                "occurred_at": "2026-08-08T01:00:00Z",
                "kind": "codex-worker",
                "display_name": "DeepSeek Worker",
                "health": "ok",
                "account_id": "codex-deepseek",
            },
        ]
        for index, event in enumerate(old_events, 1):
            name = "%s-%020d-%s.json" % (
                PENDING_DIRNAME,
                index,
                re.sub(r"[^A-Za-z0-9_-]", "-", event["event_id"])[:80],
            )
            with open(
                os.path.join(pending_dir, name),
                "w",
                encoding="utf-8",
            ) as handle:
                json.dump(event, handle, ensure_ascii=False)
            os.chmod(os.path.join(pending_dir, name), 0o600)
        http_log = os.path.join(tmp, "http.jsonl")
        env = os.environ.copy()
        env.update(
            {
                "DEEPSEEK_WORKER_MONITOR_DIR": monitor_dir,
                "DEEPSEEK_WORKER_MONITOR_PORT": "1",
                "DEEPSEEK_WORKER_MONITOR_FAKE_HTTP": http_log,
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        helper = os.path.abspath(__file__)
        replayed = subprocess.run(
            [sys.executable, helper, "replay"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        _check(replayed.returncode == 0, "old pending replay exits 0")
        events = _read_fake_http(http_log)
        _check(len(events) == 3, "all old pending events replayed")
        for event in events:
            _check("account_id" not in event, "old pending account_id stripped")
        by_type = {event["event_type"]: event for event in events}
        start = by_type["requests/start"]
        _check(
            start["event_id"] == "old-codex-req-start-1"
            and start["external_task_id"] == "t-old"
            and start["external_request_id"] == "r-old",
            "old request start event id/association unchanged",
        )
        end = by_type["requests/end"]
        _check(
            end["event_id"] == "old-codex-req-end-1"
            and end["external_task_id"] == "t-old"
            and end["external_request_id"] == "r-old",
            "old request end event id/association unchanged",
        )
        _check(
            end["input_tokens"] == 13
            and end["output_tokens"] == 5
            and end["cached_tokens"] == 3,
            "old pending usage numbers preserved",
        )
        heartbeat = by_type["sources/heartbeat"]
        _check(
            heartbeat["event_id"] == "old-codex-heartbeat-1"
            and "account_id" not in heartbeat,
            "old heartbeat replayed without account_id",
        )
        _check(len(os.listdir(pending_dir)) == 0, "old pending drained")


def _test_worker_chain(mode: str, expected_exit: int, expected_status: str, expected_code: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        fake_codex = os.path.join(tmp, "fake-codex")
        with open(fake_codex, "w", encoding="utf-8") as handle:
            handle.write(_FAKE_CODEX)
        os.chmod(fake_codex, 0o700)
        task_package = os.path.join(tmp, "task.yaml")
        _write_task_package(task_package)
        project_dir = os.path.join(tmp, "project")
        os.makedirs(project_dir)
        monitor_dir = os.path.join(tmp, "monitor")
        snapshot_dir = os.path.join(tmp, "snapshots")
        log_dir = os.path.join(tmp, "logs")
        http_log = os.path.join(tmp, "http.jsonl")
        proc = _run_worker(
            fake_codex,
            task_package,
            project_dir,
            monitor_dir,
            1,
            snapshot_dir,
            log_dir,
            mode,
            fake_http=http_log,
        )
        _check(proc.returncode == expected_exit, "%s exit=%d want %d" % (mode, proc.returncode, expected_exit))
        events = _read_fake_http(http_log)
        _check(len(events) == 4, "%s recorded %d events" % (mode, len(events)))
        _assert_common_event_shape(events)
        _assert_no_goal_text(events)
        task_start = events[0]
        _check(
            task_start.get("display_task") == "Demo worker integration test task",
            "task title reported",
        )
        _check(task_start.get("model") == "deepseek-v4-flash", "model fixed")
        _check(task_start.get("reasoning") == "max", "reasoning fixed")
        _check(isinstance(task_start.get("pid"), int), "pid reported")
        request_end = events[2]
        expected_request_status = "ended" if mode == "success" else "failed"
        _check(
            request_end.get("status") == expected_request_status,
            "%s request status" % mode,
        )
        task_end = events[3]
        _check(task_end.get("exit_status") == expected_status, "%s exit_status" % mode)
        _check(task_end.get("exit_code") == expected_code, "%s exit_code" % mode)
        if mode in ("success", "failed"):
            _check(
                request_end.get("input_tokens") == 11
                and request_end.get("output_tokens") == 7
                and request_end.get("cached_tokens") == 3,
                "real-shape usage mapped to request end",
            )
            _check(
                "reasoning_output_tokens" not in request_end
                and "cache_write_input_tokens" not in request_end
                and "input_tokens_cache_read" not in request_end,
                "ignored usage fields never forwarded",
            )


def _test_offline_queue_and_replay() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        fake_codex = os.path.join(tmp, "fake-codex")
        with open(fake_codex, "w", encoding="utf-8") as handle:
            handle.write(_FAKE_CODEX)
        os.chmod(fake_codex, 0o700)
        task_package = os.path.join(tmp, "task.yaml")
        _write_task_package(task_package)
        project_dir = os.path.join(tmp, "project")
        os.makedirs(project_dir)
        monitor_dir = os.path.join(tmp, "monitor")
        snapshot_dir = os.path.join(tmp, "snapshots")
        log_dir = os.path.join(tmp, "logs")
        http_log = os.path.join(tmp, "http.jsonl")
        proc = _run_worker(
            fake_codex,
            task_package,
            project_dir,
            monitor_dir,
            1,
            snapshot_dir,
            log_dir,
            "success",
        )
        _check(proc.returncode == 0, "offline worker still exits 0")
        pending_dir = os.path.join(monitor_dir, PENDING_DIRNAME)
        _check(os.path.isdir(pending_dir), "offline queue directory created")
        files = sorted(os.listdir(pending_dir))
        _check(len(files) == 4, "four events queued offline")
        for name in files:
            path = os.path.join(pending_dir, name)
            _check((os.stat(path).st_mode & 0o777) == 0o600, "pending file 0600: %s" % name)
        total = sum(os.path.getsize(os.path.join(pending_dir, name)) for name in files)
        _check(total <= 5 * 1024 * 1024, "pending total bounded")
        token_path = os.path.join(monitor_dir, "ingress-token")
        _check(os.path.isfile(token_path), "ingress token reused/created")
        _check((os.stat(token_path).st_mode & 0o777) == 0o600, "token 0600")

        env = os.environ.copy()
        env.update(
            {
                "DEEPSEEK_WORKER_MONITOR_DIR": monitor_dir,
                "DEEPSEEK_WORKER_MONITOR_PORT": "1",
                "DEEPSEEK_WORKER_MONITOR_FAKE_HTTP": http_log,
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        helper = os.path.abspath(__file__)
        replayed = subprocess.run(
            [sys.executable, helper, "replay"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        _check(replayed.returncode == 0, "replay command exits 0")
        events = _read_fake_http(http_log)
        _check(len(events) == 4, "offline events replayed")
        _assert_common_event_shape(events)
        _assert_no_goal_text(events)
        _check(len(os.listdir(pending_dir)) == 0, "pending drained after replay")
        before = len(_read_fake_http(http_log))
        again = subprocess.run(
            [sys.executable, helper, "replay"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        _check(again.returncode == 0, "second replay exits 0")
        _check(
            len(_read_fake_http(http_log)) == before,
            "idempotent replay sends nothing new",
        )


def _test_signal_paths() -> None:
    for mode, _signal_number, expected_exit in (
        ("sigint", 2, 130),
        ("sigterm", 15, 143),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            fake_codex = os.path.join(tmp, "fake-codex")
            with open(fake_codex, "w", encoding="utf-8") as handle:
                handle.write(_FAKE_CODEX)
            os.chmod(fake_codex, 0o700)
            task_package = os.path.join(tmp, "task.yaml")
            _write_task_package(task_package)
            project_dir = os.path.join(tmp, "project")
            os.makedirs(project_dir)
            http_log = os.path.join(tmp, "http.jsonl")
            proc = _run_worker(
                fake_codex,
                task_package,
                project_dir,
                os.path.join(tmp, "monitor"),
                1,
                os.path.join(tmp, "snapshots"),
                os.path.join(tmp, "logs"),
                mode,
                fake_http=http_log,
            )
            _check(
                proc.returncode == expected_exit,
                "%s worker exit=%d want %d" % (mode, proc.returncode, expected_exit),
            )
            events = _read_fake_http(http_log)
            _check(len(events) == 4, "%s sent 4 lifecycle events" % mode)
            _assert_common_event_shape(events)
            _assert_no_goal_text(events)
            request_end = events[2]
            task_end = events[3]
            _check(request_end.get("status") == "failed", "%s request ended failed" % mode)
            _check(task_end.get("exit_status") == "interrupted", "%s interrupted status" % mode)
            _check(
                task_end.get("exit_code") == expected_exit,
                "%s preserved exit code %d" % (mode, expected_exit),
            )


def run_self_check() -> int:
    checks = [
        ("usage extraction whitelist", _test_usage_extraction),
        ("real turn.completed usage mapping", _test_real_usage_mapping),
        ("event privacy + idempotent ids", _test_event_privacy_and_idempotency),
        ("backend account field contract", _test_backend_field_contract),
        (
            "old pending account_id stripped on replay",
            _test_old_pending_replay_sanitizes_account_id,
        ),
        ("worker success chain", lambda: _test_worker_chain("success", 0, "passed", 0)),
        ("worker failed status", lambda: _test_worker_chain("failed", 1, "failed", 1)),
        ("worker codex failure", lambda: _test_worker_chain("exec_error", 6, "exec_error", 6)),
        (
            "worker protocol error",
            lambda: _test_worker_chain("protocol_error", 7, "protocol_error", 7),
        ),
        ("offline queue + idempotent replay", _test_offline_queue_and_replay),
        ("SIGINT/SIGTERM handling", _test_signal_paths),
    ]
    failed = 0
    for name, function in checks:
        try:
            function()
            print("PASS  " + name)
        except Exception as exc:  # noqa: BLE001 - self-check reports any failure
            failed += 1
            print("FAIL  %s: %s" % (name, exc))
    print("%d/%d worker monitor self-checks passed" % (len(checks) - failed, len(checks)))
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.self_check:
        return run_self_check()
    if args.generate_run_id:
        return cmd_generate_run_id()
    if args.generate_request_id:
        return cmd_generate_request_id()
    if not getattr(args, "command", None):
        build_parser().print_usage(sys.stderr)
        return 2
    try:
        return int(args.func(args))  # type: ignore[attr-defined]
    except (ValueError, OSError) as exc:
        print("codex_worker_monitor.py: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
