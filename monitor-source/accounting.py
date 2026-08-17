#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""鲸鱼娘统一监管 - 阶段 B1：本地账户余额与费用引擎。

本模块提供可导入、零第三方依赖、纯本机计算的账户与费用能力：
  * AccountRegistry          非敏感 accounts.json 注册表（严格白名单，
                             默认 account_id=codex-deepseek /
                             provider=deepseek /
                             keychain_service=codex-deepseek-api /
                             keychain_account=deepseek）；
  * balance_pool_id          可选共享余额池：多个任务账户（如
                             codex-deepseek / hermes-deepseek）声明同一个
                             balance_pool_id 时，provider、currency、
                             keychain_service、keychain_account 必须完全
                             一致，否则启动明确拒绝；池成员共享同一份余额
                             查询、快照与费用分摊，任务 account_id 仍保留
                             用于来源/历史筛选。未声明 balance_pool_id 的
                             旧配置行为完全不变，且不同池之间严格隔离；
  * KeychainReader           可注入的 Keychain 读取接口；密钥只封装在
                             KeychainCredential 句柄内，模块永不记录、
                             永不打印、永不序列化 secret；
  * BalanceProvider / DeepSeekBalanceProvider
                             余额 Provider 适配器；DeepSeek 官方端点由代码
                             常量固定，余额响应只保留余额/币种/可用性/时间/
                             错误类别；
  * BalanceScheduler         任务开始/结束快照决策 + 空闲 10 分钟刷新决策；
                             决策单位是池（有 balance_pool_id 时）或单个
                             账户（无池时），保证共享池只查询一次；
  * CostEngine               纯本地费用引擎，优先级：
                             upstream_exact > balance_delta_estimate >
                             balance_delta_estimate > unavailable；Token 计价优先
                             因快照缺失/过期/零差值/充值等无法可靠分摊时，
                             只要存在合法 Token 用量与本地官方定价，就继续
                             回退 token_local_estimate，绝不直接笼统不可用；
                             同账户重叠任务把余额差当组总变化：有已知
                             费用/用量权重时优先按已知金额扣减，剩余按
                             区间内运行时长分摊；已知总额不小于组总变化
                             时只在已知权重任务间按比例分摊；全无权重时
                             按运行时长分摊（运行时长全为 0 则平均）。
                             所有分摊结果一律标记 uncertain；
  * BalanceSnapshotLedger / BalanceService
                             最后成功快照缓存；失败时回退并标记 stale；
  * 低余额阈值按账户/币种独立判断。

字段规则（一致规则）：
  * 本地配置文件 accounts.json / pricing.json 属于我方数据：未知字段一律
    拒绝（严格白名单）；
  * 外部 API 响应属于对方数据：未知字段一律忽略，且只把白名单字段写入
    归一化结果，绝不保留原始响应。

自检：python3 accounting.py --self-check
（自检使用假 Keychain 与假 HTTP 传输，绝不访问真实 Keychain/网络。）
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

__all__ = [
    "AccountConfig",
    "BalancePool",
    "AccountRegistry",
    "KeychainReader",
    "KeychainCredential",
    "KeychainError",
    "MacOSKeychainReader",
    "HTTPTransport",
    "UrllibHTTPTransport",
    "NetworkError",
    "BalanceEntry",
    "BalanceResult",
    "BalanceSnapshot",
    "BalanceProvider",
    "DeepSeekBalanceProvider",
    "BalanceService",
    "BalanceSnapshotLedger",
    "LowBalanceAlert",
    "BalanceScheduler",
    "SnapshotDecision",
    "PricingEntry",
    "PricingRegistry",
    "RequestCostInput",
    "TaskCostInput",
    "CostResult",
    "CostEngine",
    "COST_METHODS",
    "DEFAULT_ACCOUNT_ID",
    "DEFAULT_PROVIDER",
    "DEFAULT_KEYCHAIN_SERVICE",
    "DEFAULT_KEYCHAIN_ACCOUNT",
]


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_DATA_DIR = os.path.join(
    os.path.expanduser("~"),
    "Library",
    "Application Support",
    "DeepSeekWorkerMonitor",
)
DEFAULT_ACCOUNTS_FILE = os.path.join(DEFAULT_DATA_DIR, "accounts.json")
DEFAULT_PRICING_FILE = os.path.join(DEFAULT_DATA_DIR, "pricing.json")

DEFAULT_ACCOUNT_ID = "codex-deepseek"
DEFAULT_PROVIDER = "deepseek"
DEFAULT_KEYCHAIN_SERVICE = "codex-deepseek-api"
DEFAULT_KEYCHAIN_ACCOUNT = "deepseek"
DEFAULT_CURRENCY = "CNY"

# DeepSeek 官方余额端点；由代码适配器固定，禁止从账户配置读取任意 URL。
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"

CONFIG_SCHEMA_VERSION = 1
FILE_MODE_PRIVATE = 0o600

IDLE_REFRESH_SECONDS_DEFAULT = Decimal("600")
SNAPSHOT_COOLDOWN_SECONDS_DEFAULT = Decimal("5")

COST_METHODS = (
    "upstream_exact",
    "balance_delta_estimate",
    "token_local_estimate",
    "unavailable",
)

ERROR_CATEGORY_OK = "ok"
ERROR_CATEGORY_NETWORK = "network"
ERROR_CATEGORY_AUTH = "auth"
ERROR_CATEGORY_RATE_LIMIT = "rate_limit"
ERROR_CATEGORY_HTTP_4XX = "http_4xx"
ERROR_CATEGORY_HTTP_5XX = "http_5xx"
ERROR_CATEGORY_PARSE = "parse"
ERROR_CATEGORY_KEYCHAIN = "keychain"
ERROR_CATEGORY_UNSUPPORTED = "unsupported"
ERROR_CATEGORY_UNKNOWN = "unknown"

_UTC = _dt.timezone.utc
_ALLOCATION_QUANTUM = Decimal("0.000001")

# 账户配置中绝对不允许出现的字段名（规范化后比较）。
_FORBIDDEN_NORMALIZED = frozenset(
    {
        "apikey",
        "authorization",
        "authtoken",
        "accesstoken",
        "secret",
        "password",
        "credential",
        "token",
        "prompt",
        "response",
        "url",
        "endpoint",
        "host",
        "baseurl",
        "balanceurl",
        "apisecret",
    }
)

_FORBIDDEN_KEY_RE = re.compile(
    r"(?:^|[_\W])"
    r"(?:api[_-]?key|authorization|auth[_-]?token|access[_-]?token|secret|"
    r"password|credential|token|prompt|response|url|endpoint|host|"
    r"base[_-]?url)"
    r"(?:$|[_\W])",
    re.IGNORECASE,
)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CURRENCY_RE = re.compile(r"^[A-Z0-9]{2,16}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

ACCOUNT_FIELDS = frozenset(
    {
        "account_id",
        "balance_pool_id",
        "provider",
        "display_name",
        "keychain_service",
        "keychain_account",
        "service",
        "account",
        "currency",
        "low_balance_threshold",
        "low_balance_thresholds",
        "enabled",
    }
)
PRICING_FIELDS = frozenset(
    {
        "provider",
        "model",
        "currency",
        "input_price_per_million",
        "output_price_per_million",
        "cached_input_price_per_million",
    }
)


# ---------------------------------------------------------------------------
# 基础工具（纯函数）
# ---------------------------------------------------------------------------


def _now_utc() -> _dt.datetime:
    return _dt.datetime.now(_UTC)


def _parse_dt(value: Any) -> Optional[_dt.datetime]:
    """宽松解析 ISO-8601 / 时间戳；失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return _dt.datetime.fromtimestamp(float(value), _UTC)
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
            parsed = _dt.datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_UTC)
        return parsed
    return None


def _format_dt(value: Optional[_dt.datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=_UTC)
    return value.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _ensure_aware(value: _dt.datetime, name: str) -> _dt.datetime:
    if not isinstance(value, _dt.datetime):
        raise ValueError("%s must be a datetime" % name)
    if value.tzinfo is None:
        value = value.replace(tzinfo=_UTC)
    return value


def _to_decimal(
    value: Any,
    name: str,
    min_value: Optional[Decimal] = None,
) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError("%s must be a number" % name)
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, float)):
        dec = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("%s must be a number" % name)
        dec = Decimal(text)
    else:
        raise ValueError("%s must be a number" % name)
    if min_value is not None and dec < min_value:
        raise ValueError("%s must be >= %s" % (name, min_value))
    return dec


def _clean_identifier(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError("%s must be a string" % name)
    text = value.strip()
    if not _IDENTIFIER_RE.match(text):
        raise ValueError("%s has invalid characters: %r" % (name, text[:64]))
    return text


def _clean_currency(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError("%s must be a string" % name)
    text = value.strip().upper()
    if not _CURRENCY_RE.match(text):
        raise ValueError("%s has invalid currency code" % name)
    return text


def _clean_text(value: Any, name: str, limit: int) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("%s must be a string" % name)
    text = _CONTROL_RE.sub("", value)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    if len(text) > limit:
        raise ValueError("%s is too long" % name)
    return text


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _reject_unknown(record: Dict[str, Any], allowed: Set[str], where: str) -> None:
    unknown = set(record.keys()) - allowed
    if unknown:
        raise ValueError("unknown field(s) in %s: %s" % (where, sorted(unknown)))


def _reject_forbidden(record: Dict[str, Any], where: str) -> None:
    for key in record.keys():
        if _FORBIDDEN_KEY_RE.search(key) or _normalize_key(key) in _FORBIDDEN_NORMALIZED:
            raise ValueError("forbidden field in %s: %r" % (where, key))


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, _dt.datetime):
        return _format_dt(obj)
    raise TypeError("not JSON serializable: %r" % type(obj))


def _load_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh, parse_float=Decimal, parse_int=int)


def _write_json_atomic(path: str, data: Any) -> None:
    """原子写 JSON；生产文件权限目标 0600。"""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd = None
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".accounting-tmp-", dir=directory)
        os.fchmod(fd, FILE_MODE_PRIVATE)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = None
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fchmod(fh.fileno(), FILE_MODE_PRIVATE)
        os.replace(tmp_path, path)
        tmp_path = None
        os.chmod(path, FILE_MODE_PRIVATE)
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _duration_decimal(start: Optional[_dt.datetime], end: Optional[_dt.datetime]) -> Decimal:
    if start is None or end is None:
        return Decimal(0)
    start = _ensure_aware(start, "started_at")
    end = _ensure_aware(end, "ended_at")
    delta = end - start
    if delta <= _dt.timedelta(0):
        return Decimal(0)
    micros = (
        delta.days * 24 * 60 * 60 * 1_000_000
        + delta.seconds * 1_000_000
        + delta.microseconds
    )
    return Decimal(micros) / Decimal(1_000_000)


def _clamped_runtime(
    task: "TaskCostInput",
    before_at: Optional[_dt.datetime],
    after_at: Optional[_dt.datetime],
) -> Decimal:
    """任务在快照区间内的有效运行时长（确定性十进制秒）。"""
    start = task.started_at
    end = task.ended_at
    if before_at is not None:
        start = start if start is not None and start > before_at else before_at
    if after_at is not None:
        end = end if end is not None and end < after_at else after_at
    return _duration_decimal(start, end)


def _intervals_overlap(
    a_start: Optional[_dt.datetime],
    a_end: Optional[_dt.datetime],
    b_start: Optional[_dt.datetime],
    b_end: Optional[_dt.datetime],
) -> bool:
    a_start = a_start or _dt.datetime.min.replace(tzinfo=_UTC)
    a_end = a_end or _dt.datetime.max.replace(tzinfo=_UTC)
    b_start = b_start or _dt.datetime.min.replace(tzinfo=_UTC)
    b_end = b_end or _dt.datetime.max.replace(tzinfo=_UTC)
    if a_end <= a_start or b_end <= b_start:
        return False
    return max(a_start, b_start) < min(a_end, b_end)


# ---------------------------------------------------------------------------
# Keychain 凭据与读取接口
# ---------------------------------------------------------------------------


class KeychainCredential:
    """不可打印、不可序列化的密钥句柄。

    secret 只存在于对象内部；唯一使用方式是 apply_to_headers() 由 Provider
    直接应用到出站请求头。任何方法都不会返回 secret 文本。
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = str(value)

    def apply_to_headers(self, headers: Dict[str, str]) -> None:
        headers["Authorization"] = "Bearer " + self._value

    def __repr__(self) -> str:
        return "<KeychainCredential redacted>"

    def __str__(self) -> str:
        return "<KeychainCredential redacted>"

    def __getstate__(self) -> None:
        return None

    def __setstate__(self, state: Any) -> None:
        pass


class KeychainReader:
    """Keychain 读取接口（依赖注入）。

    实现方负责按 service/account 读取真实 Keychain；macOS 生产实现见
    MacOSKeychainReader，自检使用假实现。读取结果必须通过
    KeychainCredential 句柄返回，不得记录、打印或序列化 secret。
    """

    def read(self, service: str, account: str) -> KeychainCredential:
        raise NotImplementedError("KeychainReader.read must be implemented")

    def __repr__(self) -> str:
        return "<KeychainReader redacted>"


class KeychainError(RuntimeError):
    """Keychain 读取失败（分类错误，绝不携带 secret 内容）。"""

    def __init__(
        self,
        message: str,
        category: str = ERROR_CATEGORY_KEYCHAIN,
    ) -> None:
        super().__init__(message)
        self.category = category


def _subprocess_command_runner(argv: List[str]) -> Tuple[int, str]:
    """默认命令执行器：list 参数、不经 shell，捕获输出且不打印。"""
    proc = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


class MacOSKeychainReader(KeychainReader):
    """macOS 生产 Keychain 读取实现。

    固定调用 ``/usr/bin/security find-generic-password -s <service>
    -a <account> -w``，参数以 list 形式传递、不经 shell。stdout 只被封装进
    KeychainCredential 句柄返回，绝不打印/记录/返回明文。command_runner
    可注入用于测试（自检使用假 runner，绝不访问真实 Keychain）。
    """

    SECURITY_BINARY = "/usr/bin/security"

    def __init__(
        self,
        command_runner: Optional[Callable[[List[str]], Tuple[int, str]]] = None,
    ) -> None:
        self._command_runner = command_runner or _subprocess_command_runner

    def read(self, service: str, account: str) -> KeychainCredential:
        argv = [
            self.SECURITY_BINARY,
            "find-generic-password",
            "-s",
            str(service),
            "-a",
            str(account),
            "-w",
        ]
        try:
            returncode, stdout = self._command_runner(argv)
        except Exception as exc:  # noqa: BLE001 - 统一归类，绝不外泄 secret
            raise KeychainError(
                "keychain lookup failed: %s" % type(exc).__name__
            ) from exc
        if returncode != 0:
            raise KeychainError(
                "keychain lookup failed (exit code %s)" % returncode
            )
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        secret = stdout.strip()
        if not secret:
            raise KeychainError("keychain lookup returned no secret")
        return KeychainCredential(secret)


# ---------------------------------------------------------------------------
# HTTP 传输（依赖注入）
# ---------------------------------------------------------------------------


class NetworkError(RuntimeError):
    """网络层失败（不计入 secret/余额数据）。"""


class HTTPTransport:
    """HTTP GET 传输接口；默认实现基于标准库 urllib。"""

    def get(self, url: str, headers: Dict[str, str], timeout: float = 30.0) -> Tuple[int, bytes]:
        raise NotImplementedError("HTTPTransport.get must be implemented")


class UrllibHTTPTransport(HTTPTransport):
    """真实网络传输；自检绝不使用。"""

    def get(self, url: str, headers: Dict[str, str], timeout: float = 30.0) -> Tuple[int, bytes]:
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return int(response.status), response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            return int(exc.code), body
        except Exception as exc:  # noqa: BLE001 - 统一归类为网络错误
            raise NetworkError("network error: %s" % type(exc).__name__) from exc


# ---------------------------------------------------------------------------
# 账户注册表
# ---------------------------------------------------------------------------


def _parse_threshold(
    value: Any,
    name: str,
) -> Tuple[Optional[Decimal], Dict[str, Decimal]]:
    if value is None:
        return None, {}
    if isinstance(value, dict):
        thresholds: Dict[str, Decimal] = {}
        for raw_currency, raw_amount in value.items():
            currency = _clean_currency(raw_currency, "%s currency" % name)
            thresholds[currency] = _to_decimal(raw_amount, name, min_value=Decimal(0))
        return None, thresholds
    return _to_decimal(value, name, min_value=Decimal(0)), {}


@dataclass(frozen=True)
class AccountConfig:
    """账户注册记录；只含非敏感字段与 Keychain 引用，绝不含密钥。"""

    account_id: str
    provider: str
    keychain_service: str
    keychain_account: str
    balance_pool_id: Optional[str] = None
    display_name: Optional[str] = None
    currency: str = DEFAULT_CURRENCY
    low_balance_threshold: Optional[Decimal] = None
    low_balance_thresholds: Dict[str, Decimal] = field(default_factory=dict)
    enabled: bool = True

    @classmethod
    def default_deepseek(cls) -> "AccountConfig":
        return cls(
            account_id=DEFAULT_ACCOUNT_ID,
            provider=DEFAULT_PROVIDER,
            keychain_service=DEFAULT_KEYCHAIN_SERVICE,
            keychain_account=DEFAULT_KEYCHAIN_ACCOUNT,
            display_name="Codex DeepSeek",
            currency=DEFAULT_CURRENCY,
            enabled=True,
        )

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "AccountConfig":
        if not isinstance(record, dict):
            raise ValueError("account record must be a dict")
        _reject_forbidden(record, "accounts.json account")
        _reject_unknown(record, ACCOUNT_FIELDS, "accounts.json account")

        balance_pool_id = record.get("balance_pool_id")
        if balance_pool_id is not None:
            balance_pool_id = _clean_identifier(
                balance_pool_id, "balance_pool_id"
            )

        service = None
        if "keychain_service" in record:
            service = _clean_identifier(record["keychain_service"], "keychain_service")
        alias_service = record.get("service")
        if alias_service is not None:
            alias_service = _clean_identifier(alias_service, "service")
            if service is None:
                service = alias_service
            elif service != alias_service:
                raise ValueError("keychain_service and service conflict")

        keychain_account = None
        if "keychain_account" in record:
            keychain_account = _clean_identifier(
                record["keychain_account"], "keychain_account"
            )
        alias_account = record.get("account")
        if alias_account is not None:
            alias_account = _clean_identifier(alias_account, "account")
            if keychain_account is None:
                keychain_account = alias_account
            elif keychain_account != alias_account:
                raise ValueError("keychain_account and account conflict")

        if service is None or keychain_account is None:
            raise ValueError(
                "keychain_service/keychain_account (or service/account) required"
            )

        scalar_threshold, map_thresholds = _parse_threshold(
            record.get("low_balance_threshold"), "low_balance_threshold"
        )
        if "low_balance_thresholds" in record:
            _, extra_thresholds = _parse_threshold(
                record.get("low_balance_thresholds"), "low_balance_thresholds"
            )
            for currency, amount in extra_thresholds.items():
                map_thresholds[currency] = amount

        enabled = record.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")

        return cls(
            account_id=_clean_identifier(record.get("account_id"), "account_id"),
            balance_pool_id=balance_pool_id,
            provider=_clean_identifier(record.get("provider"), "provider"),
            keychain_service=service,
            keychain_account=keychain_account,
            display_name=_clean_text(record.get("display_name"), "display_name", 200),
            currency=_clean_currency(record.get("currency", DEFAULT_CURRENCY), "currency"),
            low_balance_threshold=scalar_threshold,
            low_balance_thresholds=map_thresholds,
            enabled=enabled,
        )

    def threshold_for(self, currency: str) -> Optional[Decimal]:
        code = _clean_currency(currency, "currency")
        if code in self.low_balance_thresholds:
            return self.low_balance_thresholds[code]
        return self.low_balance_threshold

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "account_id": self.account_id,
            "provider": self.provider,
            "keychain_service": self.keychain_service,
            "keychain_account": self.keychain_account,
            "currency": self.currency,
            "enabled": self.enabled,
        }
        if self.balance_pool_id is not None:
            result["balance_pool_id"] = self.balance_pool_id
        if self.display_name is not None:
            result["display_name"] = self.display_name
        if self.low_balance_threshold is not None:
            result["low_balance_threshold"] = str(self.low_balance_threshold)
        if self.low_balance_thresholds:
            result["low_balance_thresholds"] = {
                currency: str(amount)
                for currency, amount in sorted(self.low_balance_thresholds.items())
            }
        return result


@dataclass(frozen=True)
class BalancePool:
    """共享余额池：成员账户共享 provider/currency/Keychain 标签。

    只含非敏感字段。pool_id 是调度/快照/费用分摊的单位；account_id 仍保留
    在任务行与快照行中用于来源/历史筛选。
    """

    pool_id: str
    provider: str
    currency: str
    keychain_service: str
    keychain_account: str
    account_ids: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "provider": self.provider,
            "currency": self.currency,
            "keychain_service": self.keychain_service,
            "keychain_account": self.keychain_account,
            "account_ids": list(self.account_ids),
        }


class AccountRegistry:
    """accounts.json 注册表：读写、严格白名单、默认账户、0600 权限。"""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = os.path.abspath(path) if path else DEFAULT_ACCOUNTS_FILE
        self._lock = threading.RLock()
        self._pools: List[BalancePool] = []

    @staticmethod
    def default_accounts() -> List[AccountConfig]:
        return [AccountConfig.default_deepseek()]

    def load(self) -> List[AccountConfig]:
        """读取并校验；文件不存在时抛出 FileNotFoundError。"""
        with self._lock:
            data = _load_json(self.path)
            accounts = self._parse_data(data)
            self._pools = self.build_pools(accounts)
            return accounts

    @staticmethod
    def _parse_data(data: Any) -> List[AccountConfig]:
        if not isinstance(data, dict):
            raise ValueError("accounts.json top level must be an object")
        _reject_unknown(data, {"version", "accounts"}, "accounts.json")
        version = data.get("version", CONFIG_SCHEMA_VERSION)
        if not isinstance(version, int) or version != CONFIG_SCHEMA_VERSION:
            raise ValueError("accounts.json unsupported version: %r" % (version,))
        records = data.get("accounts")
        if not isinstance(records, list):
            raise ValueError("accounts.json 'accounts' must be a list")
        accounts: List[AccountConfig] = []
        seen: Set[str] = set()
        for index, record in enumerate(records):
            config = AccountConfig.from_record(record)
            if config.account_id in seen:
                raise ValueError("duplicate account_id: %s" % config.account_id)
            seen.add(config.account_id)
            accounts.append(config)
        AccountRegistry.build_pools(accounts)
        return accounts

    @staticmethod
    def build_pools(accounts: Sequence[AccountConfig]) -> List[BalancePool]:
        """按 balance_pool_id 分组并校验成员一致性；无池账户不参与。

        同一池的所有成员必须声明完全相同的 provider、currency、
        keychain_service、keychain_account，否则明确拒绝（绝不静默取一个）。
        """
        grouped: Dict[str, List[AccountConfig]] = {}
        for account in accounts:
            if account.balance_pool_id is not None:
                grouped.setdefault(account.balance_pool_id, []).append(account)
        pools: List[BalancePool] = []
        for pool_id in sorted(grouped):
            members = grouped[pool_id]
            first = members[0]
            identity = (
                first.provider,
                first.currency,
                first.keychain_service,
                first.keychain_account,
            )
            for member in members[1:]:
                member_identity = (
                    member.provider,
                    member.currency,
                    member.keychain_service,
                    member.keychain_account,
                )
                if member_identity != identity:
                    raise ValueError(
                        "balance_pool %r members must share the same provider, "
                        "currency, keychain_service and keychain_account; "
                        "account %r conflicts with %r"
                        % (pool_id, member.account_id, first.account_id)
                    )
            pools.append(
                BalancePool(
                    pool_id=pool_id,
                    provider=first.provider,
                    currency=first.currency,
                    keychain_service=first.keychain_service,
                    keychain_account=first.keychain_account,
                    account_ids=tuple(
                        member.account_id for member in members
                    ),
                )
            )
        return pools

    def load_or_create(self) -> List[AccountConfig]:
        """文件缺失时写入默认账户（0600）并返回。"""
        with self._lock:
            if os.path.exists(self.path):
                return self.load()
            defaults = self.default_accounts()
            self.save(defaults)
            self._pools = self.build_pools(defaults)
            return defaults

    def save(self, accounts: Sequence[AccountConfig]) -> Dict[str, Any]:
        with self._lock:
            self._pools = self.build_pools(accounts)
            seen: Set[str] = set()
            records = []
            for account in accounts:
                if account.account_id in seen:
                    raise ValueError("duplicate account_id: %s" % account.account_id)
                seen.add(account.account_id)
                records.append(account.to_dict())
            _write_json_atomic(
                self.path,
                {"version": CONFIG_SCHEMA_VERSION, "accounts": records},
            )
            return {"ok": True, "path": self.path, "count": len(records)}

    def add(self, record: Union[Dict[str, Any], "AccountConfig"]) -> AccountConfig:
        """新增或按 account_id 更新账户并写盘。"""
        config = (
            record
            if isinstance(record, AccountConfig)
            else AccountConfig.from_record(record)
        )
        with self._lock:
            if os.path.exists(self.path):
                accounts = self.load()
            else:
                accounts = self.default_accounts()
            accounts = [a for a in accounts if a.account_id != config.account_id]
            accounts.append(config)
            self.save(accounts)
            return config

    def balance_pools(self) -> List[BalancePool]:
        with self._lock:
            return list(self._pools)

    def ensure_permissions(self) -> bool:
        if os.path.exists(self.path):
            os.chmod(self.path, FILE_MODE_PRIVATE)
            return True
        return False


# ---------------------------------------------------------------------------
# 定价注册表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PricingEntry:
    """本地 pricing.json 单模型定价（Decimal，单位：每百万 token）。"""

    provider: str
    model: str
    currency: str
    input_price_per_million: Decimal
    output_price_per_million: Decimal
    cached_input_price_per_million: Optional[Decimal] = None

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "PricingEntry":
        if not isinstance(record, dict):
            raise ValueError("pricing record must be a dict")
        _reject_unknown(record, PRICING_FIELDS, "pricing.json record")
        cached = None
        if record.get("cached_input_price_per_million") is not None:
            cached = _to_decimal(
                record.get("cached_input_price_per_million"),
                "cached_input_price_per_million",
                min_value=Decimal(0),
            )
        return cls(
            provider=_clean_identifier(record.get("provider"), "provider"),
            model=PricingEntry._require_model(record.get("model")),
            currency=_clean_currency(record.get("currency"), "currency"),
            input_price_per_million=_to_decimal(
                record.get("input_price_per_million"),
                "input_price_per_million",
                min_value=Decimal(0),
            ),
            output_price_per_million=_to_decimal(
                record.get("output_price_per_million"),
                "output_price_per_million",
                min_value=Decimal(0),
            ),
            cached_input_price_per_million=cached,
        )

    @staticmethod
    def _require_model(value: Any) -> str:
        model = _clean_text(value, "model", 128)
        if not model:
            raise ValueError("model required")
        return model

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
            "currency": self.currency,
            "input_price_per_million": str(self.input_price_per_million),
            "output_price_per_million": str(self.output_price_per_million),
        }
        if self.cached_input_price_per_million is not None:
            result["cached_input_price_per_million"] = str(
                self.cached_input_price_per_million
            )
        return result


class PricingRegistry:
    """pricing.json 注册表：读写、严格白名单、0600 权限。"""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = os.path.abspath(path) if path else DEFAULT_PRICING_FILE
        self._entries: List[PricingEntry] = []
        self._lock = threading.RLock()

    def load(self) -> List[PricingEntry]:
        with self._lock:
            data = _load_json(self.path)
            if not isinstance(data, dict):
                raise ValueError("pricing.json top level must be an object")
            _reject_unknown(data, {"version", "pricing"}, "pricing.json")
            version = data.get("version", CONFIG_SCHEMA_VERSION)
            if not isinstance(version, int) or version != CONFIG_SCHEMA_VERSION:
                raise ValueError("pricing.json unsupported version: %r" % (version,))
            records = data.get("pricing")
            if not isinstance(records, list):
                raise ValueError("pricing.json 'pricing' must be a list")
            entries = [PricingEntry.from_record(record) for record in records]
            self._entries = entries
            return list(entries)

    def load_or_empty(self) -> List[PricingEntry]:
        with self._lock:
            if os.path.exists(self.path):
                return self.load()
            self._entries = []
            return []

    def save(self, entries: Optional[Sequence[PricingEntry]] = None) -> Dict[str, Any]:
        with self._lock:
            selected = list(self._entries if entries is None else entries)
            _write_json_atomic(
                self.path,
                {
                    "version": CONFIG_SCHEMA_VERSION,
                    "pricing": [entry.to_dict() for entry in selected],
                },
            )
            self._entries = selected
            return {"ok": True, "path": self.path, "count": len(selected)}

    def set_entries(self, entries: Sequence[PricingEntry]) -> None:
        with self._lock:
            self._entries = list(entries)

    def price_for(
        self,
        provider: str,
        model: str,
        currency: Optional[str] = None,
    ) -> Optional[PricingEntry]:
        with self._lock:
            matches = [
                entry
                for entry in self._entries
                if entry.provider == provider and entry.model == model
            ]
            if not matches:
                return None
            if currency is not None:
                code = _clean_currency(currency, "currency")
                for entry in matches:
                    if entry.currency == code:
                        return entry
                return None
            if len(matches) == 1:
                return matches[0]
            return None

    def ensure_permissions(self) -> bool:
        if os.path.exists(self.path):
            os.chmod(self.path, FILE_MODE_PRIVATE)
            return True
        return False


# ---------------------------------------------------------------------------
# 余额模型 / Provider 适配器
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BalanceEntry:
    """单个币种余额：只保留余额、币种、可用性。"""

    currency: str
    balance: Decimal
    available: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "currency": self.currency,
            "balance": str(self.balance),
            "available": self.available,
        }


@dataclass(frozen=True)
class BalanceResult:
    """归一化余额响应：只保留余额、币种、可用性、时间、错误类别。"""

    account_id: str
    provider: str
    entries: Tuple[BalanceEntry, ...]
    fetched_at: Optional[_dt.datetime]
    ok: bool
    error_category: str
    stale: bool = False
    reason: Optional[str] = None
    balance_pool_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "balance_pool_id": self.balance_pool_id,
            "provider": self.provider,
            "entries": [entry.to_dict() for entry in self.entries],
            "fetched_at": _format_dt(self.fetched_at),
            "ok": self.ok,
            "error_category": self.error_category,
            "stale": self.stale,
            "reason": self.reason,
        }

    def __repr__(self) -> str:
        return (
            "BalanceResult(account_id=%r, provider=%r, ok=%r, "
            "error_category=%r, stale=%r)"
            % (
                self.account_id,
                self.provider,
                self.ok,
                self.error_category,
                self.stale,
            )
        )


# 陈旧回退返回的仍是归一化余额快照。
BalanceSnapshot = BalanceResult


class BalanceProvider:
    """Provider 适配器接口。端点必须由适配器代码固定。"""

    provider = ""

    def fetch(
        self,
        account: AccountConfig,
        keychain: KeychainReader,
        now: Optional[_dt.datetime] = None,
    ) -> BalanceResult:
        raise NotImplementedError("BalanceProvider.fetch must be implemented")


class DeepSeekBalanceProvider(BalanceProvider):
    """DeepSeek 官方余额适配器。

    端点固定为 DEEPSEEK_BALANCE_URL，不接受账户配置里的任何 URL；
    原始响应不落盘、不打印、不进入结果对象。
    """

    provider = "deepseek"
    endpoint = DEEPSEEK_BALANCE_URL

    def __init__(self, transport: Optional[HTTPTransport] = None) -> None:
        self._transport = transport if transport is not None else UrllibHTTPTransport()

    def fetch(
        self,
        account: AccountConfig,
        keychain: KeychainReader,
        now: Optional[_dt.datetime] = None,
    ) -> BalanceResult:
        fetched_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        if account.provider != self.provider:
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_UNSUPPORTED, "provider_mismatch"
            )
        try:
            credential = keychain.read(
                account.keychain_service, account.keychain_account
            )
        except Exception:  # noqa: BLE001 - Keychain 实现可能抛任意异常
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_KEYCHAIN, "keychain_read_failed"
            )
        headers = {
            "Accept": "application/json",
            "User-Agent": "whale-monitor-accounting/0.1",
        }
        credential.apply_to_headers(headers)
        try:
            status, body = self._transport.get(self.endpoint, headers)
        except NetworkError:
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_NETWORK, "network_error"
            )
        except Exception:  # noqa: BLE001 - 传输实现异常统一归类
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_UNKNOWN, "transport_error"
            )
        return self._parse_response(account, fetched_at, status, body)

    @staticmethod
    def _failure(
        account: AccountConfig,
        fetched_at: _dt.datetime,
        category: str,
        reason: str,
    ) -> BalanceResult:
        return BalanceResult(
            account_id=account.account_id,
            provider=account.provider,
            entries=(),
            fetched_at=fetched_at,
            ok=False,
            error_category=category,
            stale=False,
            reason=reason,
        )

    def _parse_response(
        self,
        account: AccountConfig,
        fetched_at: _dt.datetime,
        status: int,
        body: bytes,
    ) -> BalanceResult:
        if status in (401, 403):
            return self._failure(account, fetched_at, ERROR_CATEGORY_AUTH, "http_auth")
        if status == 429:
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_RATE_LIMIT, "http_rate_limit"
            )
        if 400 <= status < 500:
            return self._failure(account, fetched_at, ERROR_CATEGORY_HTTP_4XX, "http_4xx")
        if status >= 500:
            return self._failure(account, fetched_at, ERROR_CATEGORY_HTTP_5XX, "http_5xx")
        if status < 200 or status >= 300:
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_HTTP_4XX, "http_3xx"
            )
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:  # noqa: BLE001 - 统一归类解析错误
            return self._failure(account, fetched_at, ERROR_CATEGORY_PARSE, "invalid_json")
        if not isinstance(data, dict):
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_PARSE, "response_not_object"
            )
        # 外部响应未知字段一律忽略（一致性规则见模块 docstring）。
        is_available = data.get("is_available", True)
        if not isinstance(is_available, bool):
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_PARSE, "invalid_is_available"
            )
        infos = data.get("balance_infos")
        if not isinstance(infos, list) or not infos:
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_PARSE, "missing_balance_infos"
            )
        entries: List[BalanceEntry] = []
        for item in infos:
            if not isinstance(item, dict):
                return self._failure(
                    account, fetched_at, ERROR_CATEGORY_PARSE, "invalid_balance_info"
                )
            try:
                currency = _clean_currency(item.get("currency"), "currency")
                balance = _to_decimal(
                    item.get("total_balance"), "total_balance", min_value=Decimal(0)
                )
            except (ValueError, InvalidOperation):
                return self._failure(
                    account, fetched_at, ERROR_CATEGORY_PARSE, "invalid_balance_info"
                )
            item_available = item.get("is_available", is_available)
            if not isinstance(item_available, bool):
                return self._failure(
                    account, fetched_at, ERROR_CATEGORY_PARSE, "invalid_availability"
                )
            entries.append(
                BalanceEntry(
                    currency=currency,
                    balance=balance,
                    available=item_available,
                )
            )
        if not entries:
            return self._failure(
                account, fetched_at, ERROR_CATEGORY_PARSE, "no_balance_entries"
            )
        return BalanceResult(
            account_id=account.account_id,
            provider=self.provider,
            entries=tuple(entries),
            fetched_at=fetched_at,
            ok=True,
            error_category=ERROR_CATEGORY_OK,
            stale=False,
            reason=None,
        )


class BalanceSnapshotLedger:
    """最后成功快照缓存；失败时提供 stale 回退。"""

    def __init__(self) -> None:
        self._latest: Dict[str, BalanceResult] = {}
        self._lock = threading.RLock()

    def save(self, result: BalanceResult) -> None:
        if not result.ok:
            return
        with self._lock:
            snapshot = replace(result, stale=False, reason=None)
            unit_id = result.balance_pool_id or result.account_id
            previous = self._latest.get(unit_id)
            if previous is not None and previous.fetched_at is not None:
                current = snapshot.fetched_at or _now_utc()
                if current < previous.fetched_at:
                    return
            self._latest[unit_id] = snapshot

    def latest_success(self, account_id: str) -> Optional[BalanceResult]:
        """按调度单位取最后成功快照；单位是池 id 或无池时的账户 id。"""
        with self._lock:
            snapshot = self._latest.get(account_id)
            if snapshot is None:
                return None
            return replace(snapshot, stale=True, reason="stale_fallback")

    def all_successes(self, account_id: str) -> List[BalanceResult]:
        with self._lock:
            snapshot = self._latest.get(account_id)
            return [snapshot] if snapshot is not None else []


class BalanceService:
    """组合 Provider 适配器、Keychain 与快照台账的余额服务。"""

    def __init__(
        self,
        providers: Optional[Dict[str, BalanceProvider]] = None,
        ledger: Optional[BalanceSnapshotLedger] = None,
    ) -> None:
        self._providers: Dict[str, BalanceProvider] = dict(
            providers if providers is not None else {"deepseek": DeepSeekBalanceProvider()}
        )
        self._ledger = ledger if ledger is not None else BalanceSnapshotLedger()

    @property
    def ledger(self) -> BalanceSnapshotLedger:
        return self._ledger

    def fetch(
        self,
        account: AccountConfig,
        keychain: KeychainReader,
        now: Optional[_dt.datetime] = None,
        balance_pool_id: Optional[str] = None,
    ) -> BalanceResult:
        provider = self._providers.get(account.provider)
        fetched_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        if provider is None:
            result = BalanceResult(
                account_id=account.account_id,
                provider=account.provider,
                entries=(),
                fetched_at=fetched_at,
                ok=False,
                error_category=ERROR_CATEGORY_UNSUPPORTED,
                stale=False,
                reason="no_provider_adapter",
            )
        else:
            result = provider.fetch(account, keychain, now)
        if balance_pool_id is not None:
            result = replace(result, balance_pool_id=balance_pool_id)
        self._ledger.save(result)
        return result

    def fetch_with_fallback(
        self,
        account: AccountConfig,
        keychain: KeychainReader,
        now: Optional[_dt.datetime] = None,
        balance_pool_id: Optional[str] = None,
    ) -> BalanceResult:
        """失败时返回最后成功快照并标记 stale；无历史则返回失败结果。"""
        result = self.fetch(
            account, keychain, now, balance_pool_id=balance_pool_id
        )
        if result.ok:
            return result
        unit_id = balance_pool_id or account.account_id
        fallback = self._ledger.latest_success(unit_id)
        if fallback is not None:
            return fallback
        return result


@dataclass(frozen=True)
class LowBalanceAlert:
    account_id: str
    currency: str
    balance: Decimal
    threshold: Decimal
    low: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "currency": self.currency,
            "balance": str(self.balance),
            "threshold": str(self.threshold),
            "low": self.low,
        }


def evaluate_low_balance(
    account: AccountConfig,
    result: BalanceResult,
) -> List[LowBalanceAlert]:
    """按账户/币种独立判断低余额；阈值缺失或余额失败时不告警。"""
    if not account.enabled or not result.ok or account.account_id != result.account_id:
        return []
    alerts: List[LowBalanceAlert] = []
    for entry in result.entries:
        threshold = account.threshold_for(entry.currency)
        if threshold is None:
            continue
        alerts.append(
            LowBalanceAlert(
                account_id=account.account_id,
                currency=entry.currency,
                balance=entry.balance,
                threshold=threshold,
                low=entry.balance < threshold,
            )
        )
    return alerts


# ---------------------------------------------------------------------------
# 余额快照调度
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SnapshotDecision:
    account_id: str
    reason: str
    decided_at: _dt.datetime

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "reason": self.reason,
            "decided_at": _format_dt(self.decided_at),
        }


class BalanceScheduler:
    """任务开始/结束快照决策 + 空闲 10 分钟刷新决策（纯本地）。

    调度单位（unit）是共享余额池（balance_pool_id）或单个账户（无池时
    就是 account_id）。同一池内多个任务账户共享一次查询，跨池/跨账户
    仍然严格独立。
    """

    def __init__(
        self,
        idle_refresh_seconds: Any = IDLE_REFRESH_SECONDS_DEFAULT,
        cooldown_seconds: Any = SNAPSHOT_COOLDOWN_SECONDS_DEFAULT,
    ) -> None:
        self._idle_interval = _to_decimal(
            idle_refresh_seconds, "idle_refresh_seconds", min_value=Decimal(0)
        )
        self._cooldown = _to_decimal(
            cooldown_seconds, "cooldown_seconds", min_value=Decimal(0)
        )
        self._idle_interval_td = _dt.timedelta(seconds=float(self._idle_interval))
        self._cooldown_td = _dt.timedelta(seconds=float(self._cooldown))
        self._last_decision: Dict[Tuple[str, str], _dt.datetime] = {}
        self._last_snapshot: Dict[str, Tuple[_dt.datetime, bool]] = {}
        self._active: Dict[str, Set[str]] = {}
        self._known_accounts: Set[str] = set()
        self._lock = threading.RLock()

    def note_snapshot(
        self,
        unit_id: str,
        at: Optional[_dt.datetime] = None,
        ok: bool = True,
    ) -> None:
        clean_id = _clean_identifier(unit_id, "unit_id")
        with self._lock:
            self._known_accounts.add(clean_id)
            self._last_snapshot[clean_id] = (
                _ensure_aware(at, "at") if at is not None else _now_utc(),
                bool(ok),
            )

    def _can_decide(self, unit_id: str, reason: str, now: _dt.datetime) -> bool:
        key = (unit_id, reason)
        last = self._last_decision.get(key)
        if last is None or (now - last) >= self._cooldown_td:
            self._last_decision[key] = now
            return True
        return False

    def on_task_start(
        self,
        unit_id: str,
        task_id: str,
        now: Optional[_dt.datetime] = None,
    ) -> List[SnapshotDecision]:
        clean_id = _clean_identifier(unit_id, "unit_id")
        clean_task = _clean_identifier(task_id, "task_id")
        decided_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        with self._lock:
            self._known_accounts.add(clean_id)
            self._active.setdefault(clean_id, set()).add(clean_task)
            if self._can_decide(clean_id, "task_start", decided_at):
                return [SnapshotDecision(clean_id, "task_start", decided_at)]
            return []

    def on_task_end(
        self,
        unit_id: str,
        task_id: str,
        now: Optional[_dt.datetime] = None,
    ) -> List[SnapshotDecision]:
        clean_id = _clean_identifier(unit_id, "unit_id")
        clean_task = _clean_identifier(task_id, "task_id")
        decided_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        with self._lock:
            self._known_accounts.add(clean_id)
            active = self._active.setdefault(clean_id, set())
            active.discard(clean_task)
            if not active:
                self._active.pop(clean_id, None)
            if self._can_decide(clean_id, "task_end", decided_at):
                return [SnapshotDecision(clean_id, "task_end", decided_at)]
            return []

    def tick(
        self,
        now: Optional[_dt.datetime] = None,
        active_tasks: Optional[Dict[str, Iterable[str]]] = None,
    ) -> List[SnapshotDecision]:
        """空闲调度单位超过 10 分钟未刷新时给出 idle_refresh 决策。"""
        decided_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        external: Dict[str, Set[str]] = {}
        if active_tasks is not None:
            for unit_id, tasks in active_tasks.items():
                clean_id = _clean_identifier(unit_id, "unit_id")
                external[clean_id] = {str(task) for task in tasks}
        decisions: List[SnapshotDecision] = []
        with self._lock:
            unit_ids = set(self._known_accounts) | set(external)
            for unit_id in unit_ids:
                active_count = len(self._active.get(unit_id, set())) + len(
                    external.get(unit_id, set())
                )
                if active_count > 0:
                    continue
                last = self._last_snapshot.get(unit_id)
                if last is None or (decided_at - last[0]) >= self._idle_interval_td:
                    if self._can_decide(unit_id, "idle_refresh", decided_at):
                        decisions.append(
                            SnapshotDecision(unit_id, "idle_refresh", decided_at)
                        )
        return decisions

    def active_accounts(self) -> List[str]:
        """返回当前有活动任务/排队的调度单位（池或账户）。"""
        with self._lock:
            return sorted(self._active.keys())


# ---------------------------------------------------------------------------
# 费用引擎
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequestCostInput:
    """单次请求用量；可选上游费用。"""

    request_id: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    upstream_cost: Optional[Decimal] = None
    upstream_currency: Optional[str] = None


@dataclass(frozen=True)
class TaskCostInput:
    """任务费用输入：上游费用、token 用量、时间、可选显式分摊权重。"""

    task_id: str
    account_id: str
    balance_pool_id: Optional[str] = None
    model: Optional[str] = None
    provider: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    upstream_cost: Optional[Decimal] = None
    upstream_currency: Optional[str] = None
    requests: Optional[List[RequestCostInput]] = None
    started_at: Optional[_dt.datetime] = None
    ended_at: Optional[_dt.datetime] = None
    known_weight: Optional[Decimal] = None


@dataclass(frozen=True)
class CostResult:
    task_id: str
    account_id: str
    method: str
    amount: Optional[Decimal]
    currency: Optional[str]
    confidence: Decimal
    uncertain: bool
    reason: str
    account_delta: Optional[Decimal] = None
    calculated_at: Optional[_dt.datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "account_id": self.account_id,
            "method": self.method,
            "amount": str(self.amount) if self.amount is not None else None,
            "currency": self.currency,
            "confidence": str(self.confidence),
            "uncertain": self.uncertain,
            "reason": self.reason,
            "account_delta": (
                str(self.account_delta) if self.account_delta is not None else None
            ),
            "calculated_at": _format_dt(self.calculated_at),
        }


class CostEngine:
    """纯本地费用引擎。

    优先级：upstream_exact > balance_delta_estimate（仅当快照有效且差值为
    正）> token_local_estimate（本地 pricing.json + token；余额差不可可靠
    分摊时回退）> unavailable。所有金额用 Decimal 在本机计算。
    """

    def __init__(self, pricing: Optional[PricingRegistry] = None) -> None:
        self._pricing = pricing

    @property
    def pricing(self) -> Optional[PricingRegistry]:
        return self._pricing

    # ------------------------------------------------------------ token/上游

    @staticmethod
    def _token_totals(task: TaskCostInput) -> Tuple[int, int, int]:
        if task.requests:
            return (
                sum(int(r.input_tokens or 0) for r in task.requests),
                sum(int(r.output_tokens or 0) for r in task.requests),
                sum(int(r.cached_input_tokens or 0) for r in task.requests),
            )
        return (
            int(task.input_tokens or 0),
            int(task.output_tokens or 0),
            int(task.cached_input_tokens or 0),
        )

    @staticmethod
    def _upstream_total(task: TaskCostInput) -> Optional[Tuple[Decimal, Optional[str]]]:
        if task.upstream_cost is not None:
            amount = _to_decimal(task.upstream_cost, "upstream_cost", min_value=Decimal(0))
            currency = (
                _clean_currency(task.upstream_currency, "upstream_currency")
                if task.upstream_currency
                else None
            )
            return amount, currency
        if not task.requests:
            return None
        # 请求级上游费用：只有每个请求都给出 upstream_cost，且币种齐全、
        # 完全一致时，才允许精确求和；任何缺失/混币都不得标成 upstream_exact。
        amounts: List[Decimal] = []
        currencies: Set[str] = set()
        for request in task.requests:
            if request.upstream_cost is None:
                return None
            amounts.append(
                _to_decimal(
                    request.upstream_cost, "request upstream_cost", min_value=Decimal(0)
                )
            )
            if not request.upstream_currency:
                return None
            currencies.add(
                _clean_currency(request.upstream_currency, "upstream_currency")
            )
        if len(currencies) != 1:
            return None
        currency = currencies.pop()
        return sum(amounts), currency

    def _token_estimate(
        self,
        task: TaskCostInput,
        account: Optional[AccountConfig],
    ) -> Optional[Tuple[Decimal, str, PricingEntry]]:
        in_tokens, out_tokens, cached_tokens = self._token_totals(task)
        if in_tokens == 0 and out_tokens == 0 and cached_tokens == 0:
            return None
        # cached 必须是 input_tokens 的子集：任一请求 cached>input 都属于
        # 无效/不可估价数据，绝不能据此制造负数或准确费用。
        if task.requests:
            for request in task.requests:
                req_input = int(request.input_tokens or 0)
                req_cached = int(request.cached_input_tokens or 0)
                if req_cached > req_input:
                    return None
        elif cached_tokens > in_tokens:
            return None
        provider = task.provider or (account.provider if account is not None else None)
        if provider is None or not task.model or self._pricing is None:
            return None
        entry = self._pricing.price_for(
            provider,
            task.model,
            account.currency if account is not None else None,
        )
        if entry is None:
            return None
        if cached_tokens > 0 and entry.cached_input_price_per_million is None:
            return None
        cached_price = (
            entry.cached_input_price_per_million
            if entry.cached_input_price_per_million is not None
            else Decimal(0)
        )
        normal_input_tokens = max(in_tokens - cached_tokens, 0)
        amount = (
            Decimal(normal_input_tokens) * entry.input_price_per_million
            + Decimal(out_tokens) * entry.output_price_per_million
            + Decimal(cached_tokens) * cached_price
        ) / Decimal("1000000")
        return amount, entry.currency, entry

    # ------------------------------------------------------ 余额差估计/分摊

    @staticmethod
    def _select_entry(
        result: Optional[BalanceResult],
        prefer_currency: Optional[str],
    ) -> Tuple[Optional[BalanceEntry], Optional[str]]:
        if result is None or not result.ok or not result.entries:
            return None, None
        if prefer_currency is not None:
            for entry in result.entries:
                if entry.currency == prefer_currency:
                    return entry, entry.currency
        if len(result.entries) == 1:
            entry = result.entries[0]
            return entry, entry.currency
        return None, None

    def _allocation_weight(
        self,
        task: TaskCostInput,
        account: Optional[AccountConfig],
        currency: str,
        before_at: Optional[_dt.datetime],
        after_at: Optional[_dt.datetime],
    ) -> Tuple[Decimal, str]:
        if task.known_weight is not None:
            return (
                max(Decimal(0), _to_decimal(task.known_weight, "known_weight")),
                "weight",
            )
        upstream = self._upstream_total(task)
        if upstream is not None and upstream[0] > 0:
            if upstream[1] is None or upstream[1] == currency:
                return upstream[0], "weight"
        estimate = self._token_estimate(task, account)
        if estimate is not None and estimate[0] > 0 and estimate[1] == currency:
            return estimate[0], "weight"
        return _clamped_runtime(task, before_at, after_at), "runtime"

    def _balance_delta_result(
        self,
        task: TaskCostInput,
        account: Optional[AccountConfig],
        before: Optional[BalanceResult],
        after: Optional[BalanceResult],
        group_tasks: Optional[Sequence[TaskCostInput]],
        now: _dt.datetime,
    ) -> Optional[CostResult]:
        if before is None or after is None:
            return self._unavailable(task, account, before, "missing_snapshot", now)
        if not before.ok or not after.ok:
            return self._unavailable(task, account, before, "snapshot_failure", now)
        if before.stale or after.stale:
            return self._unavailable(task, account, before, "stale_snapshot", now)
        unit_id = task.balance_pool_id or task.account_id
        before_unit = before.balance_pool_id or before.account_id
        after_unit = after.balance_pool_id or after.account_id
        if before_unit != unit_id or after_unit != unit_id:
            return self._unavailable(task, account, before, "account_mismatch", now)

        prefer_currency = account.currency if account is not None else None
        before_entry, before_currency = self._select_entry(before, prefer_currency)
        after_entry, after_currency = self._select_entry(after, prefer_currency)
        if before_entry is None or after_entry is None:
            return self._unavailable(task, account, before, "no_balance_entry", now)
        if before_currency != after_currency:
            return self._unavailable(task, account, before, "currency_mismatch", now)

        delta = before_entry.balance - after_entry.balance
        if delta <= 0:
            return self._unavailable(
                task, account, before, "recharge_or_negative_delta", now
            )

        others = [
            other
            for other in (group_tasks or [])
            if other.task_id != task.task_id
            and (other.balance_pool_id or other.account_id) == unit_id
        ]
        if not others:
            return CostResult(
                task_id=task.task_id,
                account_id=task.account_id,
                method="balance_delta_estimate",
                amount=delta,
                currency=before_currency,
                confidence=Decimal("0.9"),
                uncertain=False,
                reason="single_task_balance_delta",
                account_delta=delta,
                calculated_at=now,
            )

        members = [task] + others
        weights: List[Decimal] = []
        bases: List[str] = []
        weighted_total = Decimal(0)
        runtime_total = Decimal(0)
        for member in members:
            weight, basis = self._allocation_weight(
                member,
                account,
                before_currency,
                before.fetched_at,
                after.fetched_at,
            )
            weights.append(weight)
            bases.append(basis)
            if basis == "weight":
                weighted_total += weight
            else:
                runtime_total += weight
        runtime_members = [
            index
            for index, basis in enumerate(bases)
            if basis == "runtime"
        ]

        # 分摊规则（全部标记 uncertain，绝不标为准确）：
        #   1) 有已知费用/用量权重且已知总额小于组总变化时，已知任务先按
        #      已知金额扣减，剩余部分按区间内运行时长分摊；
        #   2) 有已知权重但已知总额不小于组总变化时，组总变化只在已知权重
        #      任务间按比例分摊，无权重任务分摊为 0；
        #   3) 无已知权重时全部按区间内运行时长分摊，运行时长全为 0 时
        #      平均分摊。
        if weighted_total > Decimal(0) and runtime_members and weighted_total < delta:
            if bases[0] == "weight":
                share = weights[0]
            else:
                remainder = delta - weighted_total
                share = (
                    remainder / Decimal(len(runtime_members))
                    if runtime_total <= 0
                    else remainder * weights[0] / runtime_total
                )
        elif weighted_total > Decimal(0):
            share = (
                Decimal(0)
                if bases[0] == "runtime"
                else delta * weights[0] / weighted_total
            )
        elif runtime_total > 0:
            share = delta * weights[0] / runtime_total
        else:
            share = delta / Decimal(len(members))
        share = share.quantize(_ALLOCATION_QUANTUM, rounding=ROUND_HALF_UP)

        if bases[0] == "weight":
            confidence = Decimal("0.7")
            reason = "group_delta_by_weight_uncertain"
        elif runtime_total > 0:
            confidence = Decimal("0.4")
            reason = "group_delta_by_runtime_uncertain"
        else:
            confidence = Decimal("0.3")
            reason = "group_delta_equal_split_uncertain"
        return CostResult(
            task_id=task.task_id,
            account_id=task.account_id,
            method="balance_delta_estimate",
            amount=share,
            currency=before_currency,
            confidence=confidence,
            uncertain=True,
            reason=reason,
            account_delta=delta,
            calculated_at=now,
        )

    @staticmethod
    def _unavailable(
        task: TaskCostInput,
        account: Optional[AccountConfig],
        before: Optional[BalanceResult],
        reason: str,
        now: _dt.datetime,
    ) -> CostResult:
        currency: Optional[str] = account.currency if account is not None else None
        if currency is None and before is not None:
            _, selected_currency = CostEngine._select_entry(
                before, account.currency if account is not None else None
            )
            if selected_currency is not None:
                currency = selected_currency
        return CostResult(
            task_id=task.task_id,
            account_id=task.account_id,
            method="unavailable",
            amount=None,
            currency=currency,
            confidence=Decimal(0),
            uncertain=True,
            reason=reason,
            account_delta=None,
            calculated_at=now,
        )

    # ------------------------------------------------------------ 主入口

    def compute_task_cost(
        self,
        task: TaskCostInput,
        account: Optional[AccountConfig] = None,
        before: Optional[BalanceResult] = None,
        after: Optional[BalanceResult] = None,
        group_tasks: Optional[Sequence[TaskCostInput]] = None,
        now: Optional[_dt.datetime] = None,
    ) -> CostResult:
        calculated_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        if not task.task_id or not task.account_id:
            raise ValueError("task_id and account_id required")

        # 1. upstream_exact
        upstream = self._upstream_total(task)
        if upstream is not None:
            amount, currency = upstream
            if currency is None:
                currency = (
                    account.currency
                    if account is not None
                    else (before.entries[0].currency if before and before.entries else None)
                )
            return CostResult(
                task_id=task.task_id,
                account_id=task.account_id,
                method="upstream_exact",
                amount=amount,
                currency=currency,
                confidence=Decimal("1"),
                uncertain=False,
                reason="upstream_exact",
                account_delta=None,
                calculated_at=calculated_at,
            )

        # 2. token_local_estimate（优先）：官方定价 × Token 用量，本地精确计算。
        estimate = self._token_estimate(task, account)
        if estimate is not None:
            amount, currency, _entry = estimate
            return CostResult(
                task_id=task.task_id,
                account_id=task.account_id,
                method="token_local_estimate",
                amount=amount,
                currency=currency,
                confidence=Decimal("0.95"),
                uncertain=False,
                reason="token_local_estimate",
                account_delta=None,
                calculated_at=calculated_at,
            )

        # 3. balance_delta_estimate：无 Token 计价依据时，回退余额快照差值；
        #    无效（缺失/过期/零差值/充值/币种变化等）不直接判不可用。
        delta_result = self._balance_delta_result(
            task, account, before, after, group_tasks, calculated_at
        )
        if delta_result is not None and delta_result.method == "balance_delta_estimate":
            return delta_result

        # 4. unavailable：两种依据都不可用。优先保留余额差路径给出的具体原因
        #    （如 missing_snapshot / stale_snapshot / recharge_or_negative_delta），
        #    没有余额差依据时才用通用 no_cost_source。
        if delta_result is not None:
            return delta_result
        return self._unavailable(task, account, before, "no_cost_source", calculated_at)


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


class _FakeKeychainReader(KeychainReader):
    def __init__(self, secret: str = "sk-test-secret-9f3c2a71") -> None:
        self._secret = secret
        self.calls: List[Tuple[str, str]] = []

    def read(self, service: str, account: str) -> KeychainCredential:
        self.calls.append((service, account))
        return KeychainCredential(self._secret)


class _FakeCommandRunner:
    """自检用假 security 命令执行器，绝不访问真实 Keychain。"""

    def __init__(
        self,
        returncode: int = 0,
        stdout: str = "",
        error: Optional[Exception] = None,
    ) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.error = error
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> Tuple[int, str]:
        self.calls.append(list(argv))
        if self.error is not None:
            raise self.error
        return self.returncode, self.stdout


class _FakeHTTPTransport(HTTPTransport):
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        error: Optional[Exception] = None,
    ) -> None:
        self.status = status
        self.body = body
        self.error = error
        self.calls: List[Tuple[str, Dict[str, str], float]] = []

    def get(self, url: str, headers: Dict[str, str], timeout: float = 30.0) -> Tuple[int, bytes]:
        self.calls.append((url, dict(headers), timeout))
        if self.error is not None:
            raise self.error
        return self.status, self.body


def _fixed_time(hour: int, minute: int = 0, second: int = 0) -> _dt.datetime:
    return _dt.datetime(2026, 8, 8, hour, minute, second, tzinfo=_UTC)


def _assert_secret_absent(secret: str, *blobs: Any) -> None:
    for blob in blobs:
        if isinstance(blob, bytes):
            text = blob.decode("utf-8", "replace")
        elif isinstance(blob, str):
            text = blob
        else:
            text = json.dumps(blob, default=_json_default, ensure_ascii=False)
        _check(secret not in text, "secret leaked into output/data")


def _test_account_registry(tmp: str) -> None:
    path = os.path.join(tmp, "registry", "accounts.json")
    registry = AccountRegistry(path)

    defaults = registry.load_or_create()
    _check(len(defaults) == 1, "default registry must contain one account")
    default = defaults[0]
    _check(default.account_id == DEFAULT_ACCOUNT_ID, "default account_id mismatch")
    _check(default.provider == DEFAULT_PROVIDER, "default provider mismatch")
    _check(
        default.keychain_service == DEFAULT_KEYCHAIN_SERVICE,
        "default keychain_service mismatch",
    )
    _check(
        default.keychain_account == DEFAULT_KEYCHAIN_ACCOUNT,
        "default keychain_account mismatch",
    )

    hermes = registry.add(
        {
            "account_id": "hermes-codex",
            "provider": "hermes",
            "service": "hermes-keychain-svc",
            "account": "hermes-user",
            "currency": "USD",
            "low_balance_thresholds": {"USD": "5.00", "EUR": "4.00"},
        }
    )
    _check(hermes.keychain_service == "hermes-keychain-svc", "service alias not applied")
    _check(hermes.keychain_account == "hermes-user", "account alias not applied")
    _check(hermes.threshold_for("USD") == Decimal("5.00"), "per-currency threshold USD")
    _check(hermes.threshold_for("EUR") == Decimal("4.00"), "per-currency threshold EUR")

    loaded = registry.load()
    _check(len(loaded) == 2, "registry reload count mismatch")
    ids = {account.account_id for account in loaded}
    _check(ids == {"codex-deepseek", "hermes-codex"}, "registry account ids mismatch")

    def expect_error(record: Dict[str, Any], fragment: str) -> None:
        try:
            AccountConfig.from_record(record)
        except ValueError as exc:
            _check(fragment in str(exc), "unexpected error text: %s" % exc)
        else:
            raise AssertionError("expected ValueError: %s" % fragment)

    expect_error(
        {
            "account_id": "a",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
            "balance_url": "https://evil.example/x",
        },
        "forbidden",
    )
    expect_error(
        {
            "account_id": "a",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
            "unexpected_extra": "x",
        },
        "unknown field",
    )
    expect_error(
        {
            "account_id": "a",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
            "api_key": "sk-evil",
        },
        "forbidden",
    )
    expect_error(
        {
            "account_id": "a",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
            "Authorization": "Bearer x",
        },
        "forbidden",
    )
    expect_error(
        {
            "account_id": "bad/name",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
        },
        "invalid characters",
    )
    expect_error(
        {
            "account_id": "a",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
            "low_balance_threshold": -1,
        },
        "must be >= 0",
    )
    expect_error(
        {
            "account_id": "a",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
            "enabled": "yes",
        },
        "boolean",
    )


def _test_file_permissions(tmp: str) -> None:
    accounts_path = os.path.join(tmp, "perms", "accounts.json")
    pricing_path = os.path.join(tmp, "perms", "pricing.json")
    AccountRegistry(accounts_path).save(AccountRegistry.default_accounts())
    PricingRegistry(pricing_path).save(
        [
            PricingEntry(
                provider="deepseek",
                model="deepseek-chat",
                currency="CNY",
                input_price_per_million=Decimal("1.00"),
                output_price_per_million=Decimal("2.00"),
                cached_input_price_per_million=Decimal("0.10"),
            )
        ]
    )
    _check(
        stat.S_IMODE(os.stat(accounts_path).st_mode) == FILE_MODE_PRIVATE,
        "accounts.json mode is not 0600",
    )
    _check(
        stat.S_IMODE(os.stat(pricing_path).st_mode) == FILE_MODE_PRIVATE,
        "pricing.json mode is not 0600",
    )
    loaded_accounts = AccountRegistry(accounts_path).load()
    _check(loaded_accounts[0].account_id == DEFAULT_ACCOUNT_ID, "accounts reload mismatch")
    pricing = PricingRegistry(pricing_path)
    pricing.load()
    entry = pricing.price_for("deepseek", "deepseek-chat", "CNY")
    _check(entry is not None and entry.input_price_per_million == Decimal("1.00"), "pricing reload mismatch")
    try:
        PricingEntry.from_record(
            {
                "provider": "deepseek",
                "model": "m",
                "currency": "CNY",
                "input_price_per_million": "1",
                "output_price_per_million": "2",
                "note": "extra",
            }
        )
    except ValueError as exc:
        _check("unknown field" in str(exc), "pricing unknown field not rejected")
    else:
        raise AssertionError("expected unknown pricing field rejection")


def _test_privacy_and_balance_filtering(tmp: str) -> None:
    secret = "sk-test-secret-9f3c2a71"
    keychain = _FakeKeychainReader(secret)
    transport = _FakeHTTPTransport(
        status=200,
        body=(
            b'{"is_available":true,"balance_infos":['
            b'{"currency":"CNY","total_balance":"110.00",'
            b'"granted_balance":"10.00","topped_up_balance":"100.00",'
            b'"extra_field":123,"server_time":"ignored"}],'
            b'"trace_id":"should-not-be-stored"}'
        ),
    )
    ledger = BalanceSnapshotLedger()
    service = BalanceService(
        providers={"deepseek": DeepSeekBalanceProvider(transport)},
        ledger=ledger,
    )
    account = AccountConfig.default_deepseek()

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = service.fetch(account, keychain, now=_fixed_time(9, 0))
    captured = buffer.getvalue()

    _check(result.ok, "balance fetch should succeed")
    _check(result.error_category == ERROR_CATEGORY_OK, "error category should be ok")
    _check(len(result.entries) == 1, "entry count mismatch")
    entry = result.entries[0]
    _check(entry.currency == "CNY", "currency mismatch")
    _check(entry.balance == Decimal("110.00"), "balance mismatch")
    _check(entry.available is True, "availability mismatch")
    result_dict = result.to_dict()
    _check(
        set(result_dict.keys())
        == {
            "account_id",
            "balance_pool_id",
            "provider",
            "entries",
            "fetched_at",
            "ok",
            "error_category",
            "stale",
            "reason",
        },
        "balance result contains non-whitelisted fields",
    )
    _check(
        set(entry.to_dict().keys()) == {"currency", "balance", "available"},
        "balance entry contains non-whitelisted fields",
    )
    _check(
        "topped_up_balance" not in json.dumps(result_dict, default=_json_default)
        and "granted_balance" not in json.dumps(result_dict, default=_json_default),
        "raw balance fields leaked into normalized result",
    )

    _check(
        keychain.calls == [("codex-deepseek-api", "deepseek")],
        "keychain lookup arguments mismatch",
    )
    _check(len(transport.calls) == 1, "transport must be called once")
    _check(transport.calls[0][0] == DEEPSEEK_BALANCE_URL, "endpoint must be fixed constant")
    auth_header = transport.calls[0][1].get("Authorization", "")
    _check(auth_header.startswith("Bearer "), "authorization header missing")
    _check(auth_header == "Bearer " + secret, "authorization header secret mismatch")

    # 共享池：同一 pool_id 的余额结果按池保存/回退，account_id 仍保留。
    pool_account = replace(
        account, account_id="codex-deepseek", balance_pool_id="deepseek-main"
    )
    pool_transport = _FakeHTTPTransport(
        status=200,
        body=(
            b'{"is_available":true,"balance_infos":['
            b'{"currency":"CNY","total_balance":"99.00"}]}'
        ),
    )
    pool_service = BalanceService(
        providers={"deepseek": DeepSeekBalanceProvider(pool_transport)},
    )
    pool_result = pool_service.fetch(
        pool_account, keychain, now=_fixed_time(9, 4), balance_pool_id="deepseek-main"
    )
    _check(pool_result.balance_pool_id == "deepseek-main", "pool id not attached")
    _check(pool_result.account_id == "codex-deepseek", "account id must survive")
    _check(
        pool_service.ledger.latest_success("deepseek-main") is not None,
        "pool ledger lookup failed",
    )
    _check(
        pool_service.ledger.latest_success("codex-deepseek") is None,
        "pool snapshot must not be addressable as bare account",
    )

    files = [
        os.path.join(tmp, "privacy", "accounts.json"),
        os.path.join(tmp, "privacy", "pricing.json"),
    ]
    os.makedirs(os.path.dirname(files[0]), exist_ok=True)
    AccountRegistry(files[0]).save([account])
    PricingRegistry(files[1]).save([])
    raw_files = []
    for path in files:
        with open(path, "r", encoding="utf-8") as fh:
            raw_files.append(fh.read())
    ledger_serialized = [
        snapshot.to_dict()
        for snapshot in ledger.all_successes(account.account_id)
    ]
    _assert_secret_absent(
        secret,
        captured,
        repr(result),
        str(result),
        json.dumps(result_dict, default=_json_default),
        json.dumps(ledger_serialized, default=_json_default),
        *raw_files,
    )
    credential = KeychainCredential(secret)
    _check(secret not in repr(credential), "credential repr leaked secret")
    _check(secret not in str(credential), "credential str leaked secret")

    # 错误类别
    failing_cases = [
        (401, b"", ERROR_CATEGORY_AUTH),
        (429, b"", ERROR_CATEGORY_RATE_LIMIT),
        (404, b"", ERROR_CATEGORY_HTTP_4XX),
        (503, b"", ERROR_CATEGORY_HTTP_5XX),
        (200, b"not json", ERROR_CATEGORY_PARSE),
        (200, b'{"is_available":true}', ERROR_CATEGORY_PARSE),
        (200, b'{"is_available":true,"balance_infos":[{"currency":"CNY","total_balance":-1}]}', ERROR_CATEGORY_PARSE),
    ]
    for status, body, expected_category in failing_cases:
        fake = _FakeHTTPTransport(status=status, body=body)
        provider = DeepSeekBalanceProvider(fake)
        bad = provider.fetch(account, keychain, now=_fixed_time(9, 1))
        _check(
            not bad.ok and bad.error_category == expected_category,
            "error category mismatch for status %s" % status,
        )
        _check(bad.entries == (), "failure result must have no entries")

    net_provider = DeepSeekBalanceProvider(
        _FakeHTTPTransport(error=NetworkError("boom"))
    )
    net_result = net_provider.fetch(account, keychain, now=_fixed_time(9, 2))
    _check(
        not net_result.ok and net_result.error_category == ERROR_CATEGORY_NETWORK,
        "network error category mismatch",
    )

    unsupported = AccountConfig(
        account_id="hermes-codex",
        provider="hermes",
        keychain_service="s",
        keychain_account="a",
    )
    unsupported_result = service.fetch(unsupported, keychain, now=_fixed_time(9, 3))
    _check(
        not unsupported_result.ok
        and unsupported_result.error_category == ERROR_CATEGORY_UNSUPPORTED,
        "unsupported provider category mismatch",
    )


def _test_scheduler(tmp: str) -> None:
    scheduler = BalanceScheduler(
        idle_refresh_seconds=Decimal("600"),
        cooldown_seconds=Decimal("5"),
    )
    t0 = _fixed_time(0)
    decisions = scheduler.on_task_start("codex-deepseek", "task-1", now=t0)
    _check(
        len(decisions) == 1 and decisions[0].reason == "task_start",
        "task start must schedule snapshot",
    )
    scheduler.note_snapshot("codex-deepseek", at=t0, ok=True)

    decisions = scheduler.on_task_start("codex-deepseek", "task-2", now=t0 + _dt.timedelta(seconds=2))
    _check(decisions == [], "task_start cooldown must suppress repeated decision")

    t1 = t0 + _dt.timedelta(seconds=60)
    decisions = scheduler.on_task_end("codex-deepseek", "task-1", now=t1)
    _check(
        len(decisions) == 1 and decisions[0].reason == "task_end",
        "task end must schedule snapshot",
    )
    decisions = scheduler.on_task_end("codex-deepseek", "task-2", now=t1)
    _check(decisions == [], "task_end cooldown must suppress second decision")
    scheduler.note_snapshot("codex-deepseek", at=t1, ok=True)

    decisions = scheduler.tick(now=t1 + _dt.timedelta(seconds=599))
    _check(decisions == [], "idle refresh must not fire before 10 minutes")

    t2 = t1 + _dt.timedelta(seconds=601)
    decisions = scheduler.tick(now=t2)
    _check(
        len(decisions) == 1 and decisions[0].reason == "idle_refresh",
        "idle refresh must fire after 10 minutes",
    )
    scheduler.note_snapshot("codex-deepseek", at=t2, ok=True)
    decisions = scheduler.tick(now=t2 + _dt.timedelta(seconds=30))
    _check(decisions == [], "idle refresh must not repeat immediately")

    # 不同账户独立；运行中账户不触发空闲刷新
    scheduler.on_task_start("hermes-codex", "h-1", now=t2)
    decisions = scheduler.tick(now=t2 + _dt.timedelta(seconds=700))
    _check(
        all(
            decision.account_id != "hermes-codex"
            for decision in decisions
        ),
        "active account must not get idle refresh",
    )
    decisions = scheduler.on_task_end("hermes-codex", "h-1", now=t2 + _dt.timedelta(seconds=701))
    _check(
        len(decisions) == 1 and decisions[0].account_id == "hermes-codex",
        "hermes task end decision missing",
    )


def _test_cost_priority(tmp: str) -> None:
    pricing_path = os.path.join(tmp, "cost", "pricing.json")
    pricing = PricingRegistry(pricing_path)
    pricing.set_entries(
        [
            PricingEntry(
                provider="deepseek",
                model="deepseek-chat",
                currency="CNY",
                input_price_per_million=Decimal("1.00"),
                output_price_per_million=Decimal("2.00"),
                cached_input_price_per_million=Decimal("0.10"),
            )
        ]
    )
    engine = CostEngine(pricing)
    account = AccountConfig.default_deepseek()
    before = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("10.00"), True),),
        fetched_at=_fixed_time(8, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    after = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("8.00"), True),),
        fetched_at=_fixed_time(9, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    now = _fixed_time(9, 0, 1)

    exact_task = TaskCostInput(
        task_id="t-exact",
        account_id="codex-deepseek",
        model="deepseek-chat",
        input_tokens=1000,
        output_tokens=500,
        upstream_cost=Decimal("1.234"),
        upstream_currency="CNY",
    )
    exact = engine.compute_task_cost(
        exact_task, account=account, before=before, after=after, now=now
    )
    _check(exact.method == "upstream_exact", "upstream_exact priority failed")
    _check(exact.amount == Decimal("1.234"), "upstream amount mismatch")
    _check(exact.confidence == Decimal("1") and exact.uncertain is False, "exact confidence")

    expected_token = (
        Decimal(3000 - 2000) * Decimal("1.00")
        + Decimal(500) * Decimal("2.00")
        + Decimal(2000) * Decimal("0.10")
    ) / Decimal("1000000")
    token_delta_task = TaskCostInput(
        task_id="t-token-delta",
        account_id="codex-deepseek",
        model="deepseek-chat",
        input_tokens=3000,
        output_tokens=500,
        cached_input_tokens=2000,
    )
    token_delta = engine.compute_task_cost(
        token_delta_task, account=account, before=before, after=after, now=now
    )
    _check(
        token_delta.method == "token_local_estimate",
        "token estimate must beat balance delta",
    )
    _check(
        token_delta.amount == expected_token,
        "token estimate amount mismatch",
    )
    _check(
        token_delta.uncertain is False,
        "single task token estimate should not be uncertain",
    )
    _check(
        token_delta.account_delta is None,
        "token estimate carries no account delta",
    )

    delta_task = TaskCostInput(task_id="t-delta", account_id="codex-deepseek")
    delta = engine.compute_task_cost(
        delta_task, account=account, before=before, after=after, now=now
    )
    _check(delta.method == "balance_delta_estimate", "balance delta priority failed")
    _check(delta.amount == Decimal("2.00"), "balance delta amount mismatch")

    # 零差值：余额差无法可靠分摊，但有 Token 与定价时必须回退 Token。
    zero_before = replace(before, entries=(BalanceEntry("CNY", Decimal("8.00"), True),))
    zero_after = replace(after, entries=(BalanceEntry("CNY", Decimal("8.00"), True),))
    zero_fallback = engine.compute_task_cost(
        token_delta_task, account=account, before=zero_before, after=zero_after, now=now
    )
    _check(
        zero_fallback.method == "token_local_estimate",
        "zero delta must fall back to token estimate",
    )
    _check(
        zero_fallback.amount == expected_token,
        "zero delta token fallback amount mismatch",
    )

    # 充值/负差：余额差不可靠，回退 Token。
    recharge_before = replace(
        before, entries=(BalanceEntry("CNY", Decimal("8.00"), True),)
    )
    recharge_after = replace(
        after, entries=(BalanceEntry("CNY", Decimal("10.00"), True),)
    )
    recharge_fallback = engine.compute_task_cost(
        token_delta_task,
        account=account,
        before=recharge_before,
        after=recharge_after,
        now=now,
    )
    _check(
        recharge_fallback.method == "token_local_estimate",
        "recharge/negative delta must fall back to token estimate",
    )
    _check(
        recharge_fallback.amount == expected_token,
        "recharge token fallback amount mismatch",
    )

    # 上游延迟/快照缺失：无结束快照时回退 Token。
    missing_snapshot_fallback = engine.compute_task_cost(
        token_delta_task, account=account, before=before, now=now
    )
    _check(
        missing_snapshot_fallback.method == "token_local_estimate",
        "missing snapshot must fall back to token estimate",
    )
    _check(
        missing_snapshot_fallback.amount == expected_token,
        "missing snapshot token fallback amount mismatch",
    )

    # 快照过期：stale 结束快照不可靠，回退 Token。
    stale_after = replace(
        after,
        stale=True,
        reason="stale_fallback",
    )
    stale_fallback = engine.compute_task_cost(
        token_delta_task, account=account, before=before, after=stale_after, now=now
    )
    _check(
        stale_fallback.method == "token_local_estimate",
        "stale snapshot must fall back to token estimate",
    )
    _check(
        stale_fallback.amount == expected_token,
        "stale snapshot token fallback amount mismatch",
    )

    no_source = engine.compute_task_cost(
        TaskCostInput(task_id="t-none", account_id="codex-deepseek"),
        account=account,
        now=now,
    )
    _check(no_source.method == "unavailable", "unavailable fallback failed")
    _check(no_source.amount is None and no_source.uncertain is True, "unavailable fields")
    _check(
        no_source.reason == "missing_snapshot",
        "unavailable must keep the balance-delta reason",
    )

    # 充值且无 Token：仍不可用，并保留具体原因，绝不笼统 unavailable。
    recharge_no_token = engine.compute_task_cost(
        TaskCostInput(task_id="t-recharge-none", account_id="codex-deepseek"),
        account=account,
        before=recharge_before,
        after=recharge_after,
        now=now,
    )
    _check(
        recharge_no_token.method == "unavailable"
        and recharge_no_token.amount is None,
        "recharge without tokens must stay unavailable",
    )
    _check(
        "recharge" in recharge_no_token.reason,
        "recharge reason must be preserved when token fallback missing",
    )

    no_cached_price = PricingRegistry(pricing_path)
    no_cached_price.set_entries(
        [
            PricingEntry(
                provider="deepseek",
                model="deepseek-chat",
                currency="CNY",
                input_price_per_million=Decimal("1.00"),
                output_price_per_million=Decimal("2.00"),
            )
        ]
    )
    engine2 = CostEngine(no_cached_price)
    cached_only = engine2.compute_task_cost(
        TaskCostInput(
            task_id="t-cached",
            account_id="codex-deepseek",
            model="deepseek-chat",
            cached_input_tokens=100,
        ),
        account=account,
        before=before,
        after=after,
        now=now,
    )
    _check(
        cached_only.method == "balance_delta_estimate",
        "missing cached price must skip token estimate",
    )

    # 缺缓存定价且无余额快照：Token 不可估、余额差不可用 -> unavailable。
    cached_no_snapshot = engine2.compute_task_cost(
        TaskCostInput(
            task_id="t-cached-none",
            account_id="codex-deepseek",
            model="deepseek-chat",
            cached_input_tokens=100,
        ),
        account=account,
        now=now,
    )
    _check(
        cached_no_snapshot.method == "unavailable"
        and cached_no_snapshot.amount is None,
        "missing cached price without snapshots must be unavailable",
    )

    # 非法 Token（cached>input）且无余额快照：两种依据都无效 -> unavailable。
    invalid_no_snapshot = engine.compute_task_cost(
        TaskCostInput(
            task_id="t-invalid-none",
            account_id="codex-deepseek",
            model="deepseek-chat",
            input_tokens=1000,
            cached_input_tokens=2000,
        ),
        account=account,
        now=now,
    )
    _check(
        invalid_no_snapshot.method == "unavailable"
        and invalid_no_snapshot.amount is None,
        "invalid tokens without snapshots must be unavailable",
    )


def _test_macos_keychain_reader(tmp: str) -> None:
    secret = "sk-macos-keychain-secret-77ab"
    runner = _FakeCommandRunner(stdout=secret + "\n")
    reader = MacOSKeychainReader(command_runner=runner)

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        credential = reader.read("codex-deepseek-api", "deepseek")
    _check(
        secret not in buffer.getvalue(),
        "MacOSKeychainReader printed/recorded secret",
    )
    _check(
        runner.calls
        == [
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                "codex-deepseek-api",
                "-a",
                "deepseek",
                "-w",
            ]
        ],
        "security argv must be fixed and shell-free",
    )
    _check(
        secret not in repr(credential) and secret not in str(credential),
        "credential repr leaked secret",
    )
    headers: Dict[str, str] = {}
    credential.apply_to_headers(headers)
    _check(
        headers.get("Authorization") == "Bearer " + secret,
        "keychain credential header mismatch",
    )

    empty_reader = MacOSKeychainReader(
        command_runner=_FakeCommandRunner(returncode=0, stdout="")
    )
    try:
        empty_reader.read("s", "a")
    except KeychainError as exc:
        _check(
            exc.category == ERROR_CATEGORY_KEYCHAIN,
            "empty secret error category mismatch",
        )
        _check(secret not in str(exc), "empty secret error leaked secret")
    else:
        raise AssertionError("empty keychain secret must raise KeychainError")

    nonzero_reader = MacOSKeychainReader(
        command_runner=_FakeCommandRunner(returncode=44, stdout=secret)
    )
    try:
        nonzero_reader.read("s", "a")
    except KeychainError as exc:
        _check(
            exc.category == ERROR_CATEGORY_KEYCHAIN,
            "non-zero exit error category mismatch",
        )
        _check("44" in str(exc), "non-zero exit code missing from error")
        _check(secret not in str(exc), "non-zero exit error leaked secret")
    else:
        raise AssertionError("non-zero keychain exit must raise KeychainError")

    failing_reader = MacOSKeychainReader(
        command_runner=_FakeCommandRunner(error=RuntimeError("boom"))
    )
    try:
        failing_reader.read("s", "a")
    except KeychainError as exc:
        _check(
            exc.category == ERROR_CATEGORY_KEYCHAIN,
            "runner exception category mismatch",
        )
        _check("RuntimeError" in str(exc), "runner exception type missing")
        _check(
            "boom" not in str(exc) and secret not in str(exc),
            "runner exception details leaked into error",
        )
    else:
        raise AssertionError("command runner exception must be wrapped")


def _test_token_cached_subset(tmp: str) -> None:
    pricing_path = os.path.join(tmp, "cost_subset", "pricing.json")
    pricing = PricingRegistry(pricing_path)
    pricing.set_entries(
        [
            PricingEntry(
                provider="deepseek",
                model="deepseek-chat",
                currency="CNY",
                input_price_per_million=Decimal("1.00"),
                output_price_per_million=Decimal("2.00"),
                cached_input_price_per_million=Decimal("0.10"),
            )
        ]
    )
    engine = CostEngine(pricing)
    account = AccountConfig.default_deepseek()
    before = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("10.00"), True),),
        fetched_at=_fixed_time(8, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    after = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("8.00"), True),),
        fetched_at=_fixed_time(9, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    now = _fixed_time(9, 0, 1)

    # cached 是 input 的子集且余额差有效：余额差优先；Token 只用于回退。
    subset = engine.compute_task_cost(
        TaskCostInput(
            task_id="t-subset",
            account_id="codex-deepseek",
            model="deepseek-chat",
            input_tokens=3000,
            output_tokens=500,
            cached_input_tokens=2000,
        ),
        account=account,
        before=before,
        after=after,
        now=now,
    )
    _check(
        subset.method == "token_local_estimate",
        "token estimate must beat balance delta even with valid snapshots",
    )
    _check(subset.amount == Decimal("0.0022"), "subset token amount mismatch")

    # 无余额快照时回退 Token：普通输入只按 input-cached 计价，缓存输入按
    # cached 价，绝不重复计价。
    subset_fallback = engine.compute_task_cost(
        TaskCostInput(
            task_id="t-subset-fallback",
            account_id="codex-deepseek",
            model="deepseek-chat",
            input_tokens=3000,
            output_tokens=500,
            cached_input_tokens=2000,
        ),
        account=account,
        now=now,
    )
    expected = (
        Decimal(3000 - 2000) * Decimal("1.00")
        + Decimal(500) * Decimal("2.00")
        + Decimal(2000) * Decimal("0.10")
    ) / Decimal("1000000")
    _check(
        subset_fallback.method == "token_local_estimate",
        "subset token fallback method mismatch",
    )
    _check(
        subset_fallback.amount == expected,
        "cached tokens must not be double billed",
    )
    _check(
        subset_fallback.amount == Decimal("0.0022"),
        "subset token fallback amount mismatch",
    )

    # cached > input：无效/不可估价，绝不能制造负数或准确费用。
    invalid = engine.compute_task_cost(
        TaskCostInput(
            task_id="t-invalid",
            account_id="codex-deepseek",
            model="deepseek-chat",
            input_tokens=1000,
            output_tokens=500,
            cached_input_tokens=2000,
        ),
        account=account,
        before=before,
        after=after,
        now=now,
    )
    _check(
        invalid.method != "token_local_estimate",
        "cached>input must not produce a token estimate",
    )
    _check(
        invalid.method == "balance_delta_estimate",
        "cached>input must continue to balance delta",
    )
    _check(
        invalid.amount is not None and invalid.amount >= Decimal(0),
        "cached>input must not produce a negative amount",
    )

    no_snapshot = engine.compute_task_cost(
        TaskCostInput(
            task_id="t-invalid-none",
            account_id="codex-deepseek",
            model="deepseek-chat",
            input_tokens=1000,
            cached_input_tokens=2000,
        ),
        account=account,
        now=now,
    )
    _check(
        no_snapshot.method == "unavailable" and no_snapshot.amount is None,
        "cached>input without snapshots must be unavailable, never fabricated",
    )

    # 请求级：任一请求 cached>input，整个任务都不可估价。
    invalid_request = engine.compute_task_cost(
        TaskCostInput(
            task_id="t-req-invalid",
            account_id="codex-deepseek",
            model="deepseek-chat",
            requests=[
                RequestCostInput(input_tokens=100, cached_input_tokens=200),
                RequestCostInput(input_tokens=1000, output_tokens=10),
            ],
        ),
        account=account,
        before=before,
        after=after,
        now=now,
    )
    _check(
        invalid_request.method != "token_local_estimate",
        "per-request cached>input must invalidate token estimate",
    )
    _check(
        invalid_request.method == "balance_delta_estimate",
        "per-request cached>input must continue to balance delta",
    )


def _test_upstream_partial(tmp: str) -> None:
    pricing_path = os.path.join(tmp, "upstream_partial", "pricing.json")
    pricing = PricingRegistry(pricing_path)
    pricing.set_entries(
        [
            PricingEntry(
                provider="deepseek",
                model="deepseek-chat",
                currency="CNY",
                input_price_per_million=Decimal("1.00"),
                output_price_per_million=Decimal("2.00"),
                cached_input_price_per_million=Decimal("0.10"),
            )
        ]
    )
    engine = CostEngine(pricing)
    account = AccountConfig.default_deepseek()
    before = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("10.00"), True),),
        fetched_at=_fixed_time(8, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    after = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("8.00"), True),),
        fetched_at=_fixed_time(9, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    now = _fixed_time(9, 0, 1)

    # 任务级 upstream_cost 明确给出 -> 允许 exact。
    task_level = engine.compute_task_cost(
        TaskCostInput(
            task_id="tl",
            account_id="codex-deepseek",
            upstream_cost=Decimal("1.50"),
            upstream_currency="CNY",
            requests=[
                RequestCostInput(
                    upstream_cost=Decimal("1.00"), upstream_currency="CNY"
                ),
                RequestCostInput(),
            ],
        ),
        account=account,
        before=before,
        after=after,
        now=now,
    )
    _check(
        task_level.method == "upstream_exact"
        and task_level.amount == Decimal("1.50"),
        "task-level upstream_cost must be exact",
    )

    # 每个请求都给出费用且币种一致 -> 允许 exact 求和。
    full = engine.compute_task_cost(
        TaskCostInput(
            task_id="tf",
            account_id="codex-deepseek",
            requests=[
                RequestCostInput(
                    upstream_cost=Decimal("1.00"), upstream_currency="CNY"
                ),
                RequestCostInput(
                    upstream_cost=Decimal("0.50"), upstream_currency="CNY"
                ),
            ],
        ),
        account=account,
        before=before,
        after=after,
        now=now,
    )
    _check(
        full.method == "upstream_exact" and full.amount == Decimal("1.50"),
        "complete request costs with one currency must be exact",
    )

    # 部分请求缺失费用 -> 绝不能把部分和标成 exact；有效余额差优先，
    # 此时走 balance_delta_estimate，绝不报告部分和。
    partial_token = engine.compute_task_cost(
        TaskCostInput(
            task_id="tp",
            account_id="codex-deepseek",
            model="deepseek-chat",
            input_tokens=1000,
            output_tokens=500,
            requests=[
                RequestCostInput(
                    upstream_cost=Decimal("1.00"), upstream_currency="CNY"
                ),
                RequestCostInput(input_tokens=1000, output_tokens=500),
            ],
        ),
        account=account,
        before=before,
        after=after,
        now=now,
    )
    _check(
        partial_token.method == "token_local_estimate",
        "partial upstream must use token estimate when tokens are valid",
    )
    _check(
        partial_token.amount != Decimal("1.00"),
        "partial upstream sum must never be reported",
    )

    # 部分请求缺失费用 + 结束快照缺失：余额差不可靠时回退 token 估价。
    partial_token_fallback = engine.compute_task_cost(
        TaskCostInput(
            task_id="tp-fallback",
            account_id="codex-deepseek",
            model="deepseek-chat",
            input_tokens=1000,
            output_tokens=500,
            requests=[
                RequestCostInput(
                    upstream_cost=Decimal("1.00"), upstream_currency="CNY"
                ),
                RequestCostInput(input_tokens=1000, output_tokens=500),
            ],
        ),
        account=account,
        before=before,
        now=now,
    )
    _check(
        partial_token_fallback.method == "token_local_estimate",
        "partial upstream must fall back to token estimate without end snapshot",
    )

    # 部分请求缺失费用且无 token 用量 -> 继续余额差，绝不 exact。
    partial_delta = engine.compute_task_cost(
        TaskCostInput(
            task_id="pd",
            account_id="codex-deepseek",
            requests=[
                RequestCostInput(
                    upstream_cost=Decimal("1.00"), upstream_currency="CNY"
                ),
                RequestCostInput(),
            ],
        ),
        account=account,
        before=before,
        after=after,
        now=now,
    )
    _check(
        partial_delta.method == "balance_delta_estimate",
        "partial upstream must continue to balance delta",
    )
    _check(
        partial_delta.amount != Decimal("1.00"),
        "partial sum must not appear in balance delta path",
    )

    # 币种不一致或币种缺失 -> 不可安全确定，绝不 exact。
    for label, reqs in (
        (
            "mixed",
            [
                RequestCostInput(
                    upstream_cost=Decimal("1.00"), upstream_currency="CNY"
                ),
                RequestCostInput(
                    upstream_cost=Decimal("0.50"), upstream_currency="USD"
                ),
            ],
        ),
        (
            "no-currency",
            [
                RequestCostInput(upstream_cost=Decimal("1.00")),
                RequestCostInput(upstream_cost=Decimal("0.50")),
            ],
        ),
    ):
        result = engine.compute_task_cost(
            TaskCostInput(
                task_id="cc-%s" % label,
                account_id="codex-deepseek",
                requests=reqs,
            ),
            account=account,
            before=before,
            after=after,
            now=now,
        )
        _check(
            result.method != "upstream_exact",
            "%s currency costs must not be exact" % label,
        )
        _check(
            result.method == "balance_delta_estimate",
            "%s currency costs must continue to balance delta" % label,
        )


def _test_concurrent_allocation(tmp: str) -> None:
    before = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("10.00"), True),),
        fetched_at=_fixed_time(8, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    after = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("8.00"), True),),
        fetched_at=_fixed_time(9, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    now = _fixed_time(9, 0, 1)
    engine = CostEngine(None)
    account = AccountConfig.default_deepseek()

    task_a = TaskCostInput(
        task_id="a",
        account_id="codex-deepseek",
        started_at=_fixed_time(8, 0),
        ended_at=_fixed_time(8, 10),
    )
    task_b = TaskCostInput(
        task_id="b",
        account_id="codex-deepseek",
        started_at=_fixed_time(8, 0),
        ended_at=_fixed_time(8, 30),
    )
    result_a = engine.compute_task_cost(
        task_a,
        account=account,
        before=before,
        after=after,
        group_tasks=[task_b],
        now=now,
    )
    result_b = engine.compute_task_cost(
        task_b,
        account=account,
        before=before,
        after=after,
        group_tasks=[task_a],
        now=now,
    )
    _check(result_a.method == "balance_delta_estimate", "group allocation method")
    _check(result_a.amount == Decimal("0.50"), "runtime share A mismatch")
    _check(result_b.amount == Decimal("1.50"), "runtime share B mismatch")
    _check(result_a.uncertain and result_b.uncertain, "group allocation must be uncertain")
    _check(result_a.confidence == Decimal("0.4"), "runtime confidence mismatch")
    _check(result_a.account_delta == Decimal("2.00"), "group delta must be total")
    _check("runtime" in result_a.reason, "runtime reason missing")

    weighted_a = TaskCostInput(
        task_id="a",
        account_id="codex-deepseek",
        known_weight=Decimal("1"),
    )
    weighted_b = TaskCostInput(
        task_id="b",
        account_id="codex-deepseek",
        known_weight=Decimal("3"),
    )
    w_result_a = engine.compute_task_cost(
        weighted_a,
        account=account,
        before=before,
        after=after,
        group_tasks=[weighted_b],
        now=now,
    )
    w_result_b = engine.compute_task_cost(
        weighted_b,
        account=account,
        before=before,
        after=after,
        group_tasks=[weighted_a],
        now=now,
    )
    _check(w_result_a.amount == Decimal("0.50"), "weight share A mismatch")
    _check(w_result_b.amount == Decimal("1.50"), "weight share B mismatch")
    _check(w_result_a.confidence == Decimal("0.7"), "weight confidence mismatch")
    _check("weight" in w_result_a.reason, "weight reason missing")

    mixed_a = TaskCostInput(
        task_id="a",
        account_id="codex-deepseek",
        known_weight=Decimal("1"),
    )
    mixed_b = TaskCostInput(
        task_id="b",
        account_id="codex-deepseek",
        started_at=_fixed_time(8, 0),
        ended_at=_fixed_time(8, 30),
    )
    m_result_a = engine.compute_task_cost(
        mixed_a,
        account=account,
        before=before,
        after=after,
        group_tasks=[mixed_b],
        now=now,
    )
    m_result_b = engine.compute_task_cost(
        mixed_b,
        account=account,
        before=before,
        after=after,
        group_tasks=[mixed_a],
        now=now,
    )
    _check(m_result_a.amount == Decimal("1.00"), "mixed known-cost-first share A")
    _check(m_result_b.amount == Decimal("1.00"), "mixed runtime remainder share B")
    _check(m_result_a.confidence == Decimal("0.7"), "mixed weight confidence")
    _check(m_result_b.confidence == Decimal("0.4"), "mixed runtime confidence")

    # 重叠任务带合法 Token 用量：组总余额差仍优先，Token 只作为组内分摊
    # 权重，绝不退化成逐任务 Token 估算或重复计费。
    pricing_path = os.path.join(tmp, "concurrent", "pricing.json")
    pricing = PricingRegistry(pricing_path)
    pricing.set_entries(
        [
            PricingEntry(
                provider="deepseek",
                model="deepseek-chat",
                currency="CNY",
                input_price_per_million=Decimal("1.00"),
                output_price_per_million=Decimal("2.00"),
            )
        ]
    )
    token_engine = CostEngine(pricing)
    token_a = TaskCostInput(
        task_id="a",
        account_id="codex-deepseek",
        model="deepseek-chat",
        input_tokens=1000,
        output_tokens=100,
        started_at=_fixed_time(8, 0),
        ended_at=_fixed_time(8, 10),
    )
    token_b = TaskCostInput(
        task_id="b",
        account_id="codex-deepseek",
        model="deepseek-chat",
        input_tokens=3000,
        output_tokens=100,
        started_at=_fixed_time(8, 0),
        ended_at=_fixed_time(8, 30),
    )
    tr_a = token_engine.compute_task_cost(
        token_a,
        account=account,
        before=before,
        after=after,
        group_tasks=[token_b],
        now=now,
    )
    tr_b = token_engine.compute_task_cost(
        token_b,
        account=account,
        before=before,
        after=after,
        group_tasks=[token_a],
        now=now,
    )
    _check(
        tr_a.method == "token_local_estimate"
        and tr_b.method == "token_local_estimate",
        "overlap with tokens must use per-task token estimate",
    )
    _check(
        tr_a.amount == Decimal("0.0012") and tr_b.amount == Decimal("0.0032"),
        "per-task token estimate amounts",
    )
    _check(
        not tr_a.uncertain and not tr_b.uncertain,
        "token estimates are not uncertain",
    )


def _test_balance_pool_registry_and_allocation(tmp: str) -> None:
    path = os.path.join(tmp, "pool", "accounts.json")
    registry = AccountRegistry(path)

    codex = AccountConfig(
        account_id="codex-deepseek",
        balance_pool_id="deepseek-main",
        provider="deepseek",
        keychain_service="whale-monitor-balance",
        keychain_account="deepseek-main",
        currency="CNY",
    )
    hermes = AccountConfig(
        account_id="hermes-deepseek",
        balance_pool_id="deepseek-main",
        provider="deepseek",
        keychain_service="whale-monitor-balance",
        keychain_account="deepseek-main",
        currency="CNY",
    )
    registry.save([codex, hermes])
    pools = registry.balance_pools()
    _check(len(pools) == 1, "one shared pool expected")
    _check(pools[0].pool_id == "deepseek-main", "pool id mismatch")
    _check(
        pools[0].account_ids == ("codex-deepseek", "hermes-deepseek"),
        "pool member ids mismatch",
    )
    _check(
        pools[0].keychain_service == "whale-monitor-balance"
        and pools[0].keychain_account == "deepseek-main",
        "pool keychain labels mismatch",
    )
    loaded = registry.load()
    _check(
        all(account.balance_pool_id == "deepseek-main" for account in loaded),
        "balance_pool_id did not round-trip",
    )
    _check(
        len(AccountRegistry.build_pools(loaded)) == 1,
        "reload pool discovery failed",
    )

    # 非法成员：provider/currency/Keychain 标签不一致必须启动明确拒绝。
    def expect_pool_rejection(account: AccountConfig, fragment: str) -> None:
        try:
            AccountRegistry.build_pools([codex, account])
        except ValueError as exc:
            _check(fragment in str(exc), "unexpected pool rejection: %s" % exc)
        else:
            raise AssertionError("expected pool rejection: %s" % fragment)

    expect_pool_rejection(
        replace(hermes, keychain_service="codex-deepseek-api"),
        "keychain_service",
    )
    expect_pool_rejection(
        replace(hermes, keychain_account="deepseek"),
        "keychain_account",
    )
    expect_pool_rejection(
        replace(hermes, provider="openai"),
        "provider",
    )
    expect_pool_rejection(
        replace(hermes, currency="USD"),
        "currency",
    )

    # 旧配置（无 balance_pool_id）行为不变：无池、账户各自独立。
    old_path = os.path.join(tmp, "pool", "old-accounts.json")
    old_registry = AccountRegistry(old_path)
    old_registry.save(
        [
            AccountConfig.default_deepseek(),
            AccountConfig(
                account_id="hermes-deepseek",
                provider="deepseek",
                keychain_service="codex-deepseek-api",
                keychain_account="deepseek",
            ),
        ]
    )
    _check(old_registry.balance_pools() == [], "old config must not create pools")

    # 共享池跨账户分摊：组总变化按既有规则在池内任务间分配，绝不重复计费。
    before = BalanceResult(
        account_id="codex-deepseek",
        balance_pool_id="deepseek-main",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("20.00"), True),),
        fetched_at=_fixed_time(8, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    after = BalanceResult(
        account_id="codex-deepseek",
        balance_pool_id="deepseek-main",
        provider="deepseek",
        entries=(BalanceEntry("CNY", Decimal("15.00"), True),),
        fetched_at=_fixed_time(9, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    engine = CostEngine(None)
    account = codex
    task_codex = TaskCostInput(
        task_id="codex-task",
        account_id="codex-deepseek",
        balance_pool_id="deepseek-main",
        started_at=_fixed_time(8, 0),
        ended_at=_fixed_time(8, 10),
    )
    task_hermes = TaskCostInput(
        task_id="hermes-task",
        account_id="hermes-deepseek",
        balance_pool_id="deepseek-main",
        started_at=_fixed_time(8, 0),
        ended_at=_fixed_time(8, 30),
    )
    result_codex = engine.compute_task_cost(
        task_codex,
        account=account,
        before=before,
        after=after,
        group_tasks=[task_hermes],
        now=_fixed_time(9, 0, 1),
    )
    result_hermes = engine.compute_task_cost(
        task_hermes,
        account=replace(account, account_id="hermes-deepseek"),
        before=before,
        after=after,
        group_tasks=[task_codex],
        now=_fixed_time(9, 0, 1),
    )
    _check(
        result_codex.method == "balance_delta_estimate"
        and result_hermes.method == "balance_delta_estimate",
        "pool allocation method mismatch",
    )
    _check(
        result_codex.amount + result_hermes.amount == Decimal("5.00"),
        "pool shares must sum exactly to one delta",
    )
    _check(
        result_codex.amount == Decimal("1.25")
        and result_hermes.amount == Decimal("3.75"),
        "pool runtime shares mismatch",
    )
    _check(
        result_codex.uncertain and result_hermes.uncertain,
        "pool overlap must be uncertain",
    )
    _check(
        result_codex.account_id == "codex-deepseek"
        and result_hermes.account_id == "hermes-deepseek",
        "per-task account ids lost",
    )
    _check(
        result_codex.account_delta == Decimal("5.00"),
        "pool delta must be the whole group delta",
    )

    # 不同池严格隔离：池 A 的任务不得与池 B 的任务分摊。
    other_before = replace(
        before, account_id="other-account", balance_pool_id=None
    )
    other_after = replace(after, account_id="other-account", balance_pool_id=None)
    other_task = TaskCostInput(
        task_id="other-task",
        account_id="other-account",
        started_at=_fixed_time(8, 0),
        ended_at=_fixed_time(8, 30),
    )
    isolated = engine.compute_task_cost(
        task_codex,
        account=account,
        before=before,
        after=after,
        group_tasks=[other_task],
        now=_fixed_time(9, 0, 1),
    )
    _check(
        isolated.amount == Decimal("5.00") and not isolated.uncertain,
        "different-pool task must not join pool allocation",
    )


def _test_anomalies_and_stale(tmp: str) -> None:
    account = AccountConfig.default_deepseek()
    now = _fixed_time(10, 0)
    engine = CostEngine(None)
    pricing_path = os.path.join(tmp, "anomalies", "pricing.json")
    pricing = PricingRegistry(pricing_path)
    pricing.set_entries(
        [
            PricingEntry(
                provider="deepseek",
                model="deepseek-chat",
                currency="CNY",
                input_price_per_million=Decimal("1.00"),
                output_price_per_million=Decimal("2.00"),
                cached_input_price_per_million=Decimal("0.10"),
            )
        ]
    )
    token_engine = CostEngine(pricing)
    token_task = TaskCostInput(
        task_id="token-fallback",
        account_id="codex-deepseek",
        model="deepseek-chat",
        input_tokens=1000,
        output_tokens=500,
    )
    expected_token = (
        Decimal(1000) * Decimal("1.00") + Decimal(500) * Decimal("2.00")
    ) / Decimal("1000000")

    def make_snapshot(currency: str, balance: str, stale: bool = False) -> BalanceResult:
        return BalanceResult(
            account_id="codex-deepseek",
            provider="deepseek",
            entries=(BalanceEntry(currency, Decimal(balance), True),),
            fetched_at=_fixed_time(9, 0),
            ok=True,
            error_category=ERROR_CATEGORY_OK,
            stale=stale,
            reason="stale_fallback" if stale else None,
        )

    recharge = engine.compute_task_cost(
        TaskCostInput(task_id="r", account_id="codex-deepseek"),
        account=account,
        before=make_snapshot("CNY", "8.00"),
        after=make_snapshot("CNY", "10.00"),
        now=now,
    )
    _check(recharge.method == "unavailable", "recharge must not use balance delta")
    _check(recharge.uncertain and recharge.confidence == Decimal(0), "recharge not accurate")
    _check("recharge" in recharge.reason, "recharge reason missing")
    recharge_fallback = token_engine.compute_task_cost(
        token_task,
        account=account,
        before=make_snapshot("CNY", "8.00"),
        after=make_snapshot("CNY", "10.00"),
        now=now,
    )
    _check(
        recharge_fallback.method == "token_local_estimate"
        and recharge_fallback.amount == expected_token,
        "recharge must fall back to token estimate when tokens exist",
    )

    currency_mismatch = engine.compute_task_cost(
        TaskCostInput(task_id="c", account_id="codex-deepseek"),
        account=account,
        before=make_snapshot("CNY", "10.00"),
        after=make_snapshot("USD", "8.00"),
        now=now,
    )
    _check(currency_mismatch.method == "unavailable", "currency change must be unavailable")
    _check("currency" in currency_mismatch.reason, "currency reason missing")
    currency_fallback = token_engine.compute_task_cost(
        token_task,
        account=account,
        before=make_snapshot("CNY", "10.00"),
        after=make_snapshot("USD", "8.00"),
        now=now,
    )
    _check(
        currency_fallback.method == "token_local_estimate"
        and currency_fallback.amount == expected_token,
        "currency mismatch must fall back to token estimate",
    )

    stale_result = engine.compute_task_cost(
        TaskCostInput(task_id="s", account_id="codex-deepseek"),
        account=account,
        before=make_snapshot("CNY", "10.00"),
        after=make_snapshot("CNY", "8.00", stale=True),
        now=now,
    )
    _check(stale_result.method == "unavailable", "stale snapshot must be unavailable")
    _check("stale" in stale_result.reason, "stale reason missing")
    stale_fallback = token_engine.compute_task_cost(
        token_task,
        account=account,
        before=make_snapshot("CNY", "10.00"),
        after=make_snapshot("CNY", "8.00", stale=True),
        now=now,
    )
    _check(
        stale_fallback.method == "token_local_estimate"
        and stale_fallback.amount == expected_token,
        "stale snapshot must fall back to token estimate",
    )

    zero_delta = engine.compute_task_cost(
        TaskCostInput(task_id="z", account_id="codex-deepseek"),
        account=account,
        before=make_snapshot("CNY", "8.00"),
        after=make_snapshot("CNY", "8.00"),
        now=now,
    )
    _check(zero_delta.method == "unavailable", "zero delta must be unavailable")
    zero_fallback = token_engine.compute_task_cost(
        token_task,
        account=account,
        before=make_snapshot("CNY", "8.00"),
        after=make_snapshot("CNY", "8.00"),
        now=now,
    )
    _check(
        zero_fallback.method == "token_local_estimate"
        and zero_fallback.amount == expected_token,
        "zero delta must fall back to token estimate",
    )

    missing_fallback = token_engine.compute_task_cost(
        token_task, account=account, before=make_snapshot("CNY", "8.00"), now=now
    )
    _check(
        missing_fallback.method == "token_local_estimate"
        and missing_fallback.amount == expected_token,
        "missing end snapshot must fall back to token estimate",
    )

    # stale 回退：失败后返回最后成功快照并标 stale
    ledger = BalanceSnapshotLedger()
    ok_snapshot = make_snapshot("CNY", "42.00")
    ledger.save(ok_snapshot)
    failing = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(),
        fetched_at=_fixed_time(10, 1),
        ok=False,
        error_category=ERROR_CATEGORY_NETWORK,
        reason="network_error",
    )
    ledger.save(failing)
    fallback = ledger.latest_success("codex-deepseek")
    _check(fallback is not None, "stale fallback missing")
    _check(fallback.ok is True, "fallback must keep ok=True")
    _check(fallback.stale is True, "fallback must be marked stale")
    _check(fallback.reason == "stale_fallback", "fallback reason mismatch")
    _check(
        fallback.entries[0].balance == Decimal("42.00"),
        "fallback must return last successful balance",
    )
    _check(
        ledger.latest_success("missing-account") is None,
        "unknown account must not have fallback",
    )

    service = BalanceService(
        providers={
            "deepseek": DeepSeekBalanceProvider(
                _FakeHTTPTransport(error=NetworkError("down"))
            )
        },
        ledger=ledger,
    )
    fallback_result = service.fetch_with_fallback(
        account, _FakeKeychainReader(), now=_fixed_time(10, 2)
    )
    _check(fallback_result.ok and fallback_result.stale, "fetch_with_fallback stale flag")
    _check(
        fallback_result.entries[0].balance == Decimal("42.00"),
        "fetch_with_fallback balance mismatch",
    )


def _test_threshold_alerts(tmp: str) -> None:
    account = AccountConfig.from_record(
        {
            "account_id": "codex-deepseek",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
            "low_balance_thresholds": {
                "CNY": "50.00",
                "USD": "5.00",
            },
        }
    )
    result = BalanceResult(
        account_id="codex-deepseek",
        provider="deepseek",
        entries=(
            BalanceEntry("CNY", Decimal("49.99"), True),
            BalanceEntry("USD", Decimal("6.00"), True),
            BalanceEntry("EUR", Decimal("3.00"), True),
        ),
        fetched_at=_fixed_time(11, 0),
        ok=True,
        error_category=ERROR_CATEGORY_OK,
    )
    alerts = evaluate_low_balance(account, result)
    _check(len(alerts) == 2, "alert count mismatch")
    by_currency = {alert.currency: alert for alert in alerts}
    _check(by_currency["CNY"].low is True, "CNY low alert missing")
    _check(by_currency["CNY"].threshold == Decimal("50.00"), "CNY threshold mismatch")
    _check(by_currency["USD"].low is False, "USD must not be low")
    _check(by_currency["USD"].threshold == Decimal("5.00"), "USD threshold mismatch")

    scalar = AccountConfig.from_record(
        {
            "account_id": "codex-deepseek",
            "provider": "deepseek",
            "keychain_service": "s",
            "keychain_account": "a",
            "low_balance_threshold": "10.00",
        }
    )
    scalar_alerts = evaluate_low_balance(
        scalar,
        replace(result, entries=(BalanceEntry("CNY", Decimal("9.99"), True),)),
    )
    _check(len(scalar_alerts) == 1 and scalar_alerts[0].low, "scalar threshold alert")

    disabled = replace(account, enabled=False)
    _check(evaluate_low_balance(disabled, result) == [], "disabled account must not alert")
    failed = replace(result, ok=False)
    _check(evaluate_low_balance(account, failed) == [], "failed balance must not alert")


_SELF_CHECK_TESTS = (
    ("account registry & whitelist", _test_account_registry),
    ("file permissions & pricing", _test_file_permissions),
    ("privacy & balance filtering", _test_privacy_and_balance_filtering),
    ("balance scheduler", _test_scheduler),
    ("cost priority", _test_cost_priority),
    ("macOS keychain reader", _test_macos_keychain_reader),
    ("cached token subset", _test_token_cached_subset),
    ("upstream partial exactness", _test_upstream_partial),
    ("concurrent allocation", _test_concurrent_allocation),
    (
        "balance pool registry & shared allocation",
        _test_balance_pool_registry_and_allocation,
    ),
    ("anomalies & stale fallback", _test_anomalies_and_stale),
    ("threshold alerts", _test_threshold_alerts),
)


def run_self_check() -> int:
    tmp = tempfile.mkdtemp(prefix="accounting-selfcheck-")
    results: List[Tuple[str, bool, str]] = []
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
        print(
            "self-check: %d/%d passed"
            % (len(results) - len(failed), len(results))
        )
        if failed:
            for _name, _ok, trace in failed:
                print("---- %s ----" % _name, file=sys.stderr)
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
        "usage: python3 accounting.py --self-check",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
