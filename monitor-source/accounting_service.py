#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""鲸鱼娘统一监管 - 阶段 B2：核算协调与 SQLite 持久化。

把 accounting.py（账户注册表/余额服务/快照调度/费用引擎）与
unified_store.py（UnifiedStore）组合成本地可测试的 AccountingCoordinator：
  * 启动时读取/创建非敏感 accounts.json（默认只有 codex-deepseek），读取
    可选 pricing.json，并把账户白名单字段同步到 UnifiedStore.accounts；
  * 可选 balance_pool_id：同一池的多个任务账户（如 codex-deepseek /
    hermes-deepseek）共享同一份上游余额，池级单次查询/快照/刷新/分摊；
    未声明池的旧配置仍按账户独立运行，不同池之间严格隔离；
  * 生产默认依赖 MacOSKeychainReader 与 DeepSeekBalanceProvider，全部可注入；
  * 接收已经写入 UnifiedStore 的任务开始/结束边界：按账户触发开始/结束余额
    快照（有池时按池触发一次），空闲调度单位 10 分钟刷新；
  * 每次余额结果按账户/币种写 balance_snapshots；失败只写分类原因，保留最后
    成功快照供 stale 视图；
  * 同池（无池时同账户）时间重叠任务按区间连通分组，组内全部结束后按
    CostEngine 优先级
    （upstream_exact > balance_delta_estimate > token_local_estimate >
    unavailable）结算并把每任务结果写 cost_results；余额差因快照缺失/过期/
    零差值/充值等无法可靠分摊时，只要存在合法 Token 用量与本地官方定价就
    回退 token_local_estimate；重叠组余额差只作为组总变化，所有分摊标
    uncertain / attribution_quality=uncertain；运行中任务不结算；
  * 公开接口只含非敏感数据：accounts_view / refresh_account / on_task_start /
    on_task_end / idle_tick / balance_pools_view / refresh_pool；一个调度单位
    失败不影响其他单位。

本模块不接 HTTP/UI，不创建任何 Keychain 条目。

自检：python3 accounting_service.py --self-check
（自检全部使用临时目录、假 Keychain、假 Provider/Transport，绝不访问真实
Keychain、网络或用户 Application Support。）
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import traceback
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Sequence, Tuple

from accounting import (
    DEFAULT_DATA_DIR,
    DEEPSEEK_BALANCE_URL,
    ERROR_CATEGORY_OK,
    SNAPSHOT_COOLDOWN_SECONDS_DEFAULT,
    AccountConfig,
    AccountRegistry,
    BalanceEntry,
    BalancePool,
    BalanceResult,
    BalanceScheduler,
    BalanceService,
    CostEngine,
    DeepSeekBalanceProvider,
    HTTPTransport,
    KeychainCredential,
    KeychainReader,
    MacOSKeychainReader,
    PricingEntry,
    PricingRegistry,
    RequestCostInput,
    TaskCostInput,
)
from unified_store import UnifiedStore

__all__ = ["AccountingCoordinator"]


_UTC = _dt.timezone.utc
_ALLOCATION_QUANTUM = Decimal("0.000001")


# ---------------------------------------------------------------------------
# 基础工具（纯函数）
# ---------------------------------------------------------------------------


def _now_utc() -> _dt.datetime:
    return _dt.datetime.now(_UTC)


def _ensure_aware(value: _dt.datetime, name: str) -> _dt.datetime:
    if not isinstance(value, _dt.datetime):
        raise ValueError("%s must be a datetime" % name)
    if value.tzinfo is None:
        value = value.replace(tzinfo=_UTC)
    return value


def _fmt_dt(value: Optional[_dt.datetime]) -> Optional[str]:
    """与 UnifiedStore 相同的 UTC 秒级格式，保证字典序可比。"""
    if value is None:
        return None
    if not isinstance(value, _dt.datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=_UTC)
    return value.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _parse_dt(value: Any) -> Optional[_dt.datetime]:
    """宽松解析 ISO-8601 / datetime；失败返回 None。"""
    if isinstance(value, _dt.datetime):
        return _ensure_aware(value, "value")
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


def _to_decimal_optional(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        if isinstance(value, Decimal):
            return value
        if isinstance(value, str):
            return Decimal(value.strip())
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _intervals_overlap(
    a_start: Optional[_dt.datetime],
    a_end: Optional[_dt.datetime],
    b_start: Optional[_dt.datetime],
    b_end: Optional[_dt.datetime],
) -> bool:
    a_s = a_start or _dt.datetime.min.replace(tzinfo=_UTC)
    a_e = a_end or _dt.datetime.max.replace(tzinfo=_UTC)
    b_s = b_start or _dt.datetime.min.replace(tzinfo=_UTC)
    b_e = b_end or _dt.datetime.max.replace(tzinfo=_UTC)
    if a_e <= a_s or b_e <= b_s:
        return False
    return max(a_s, b_s) < min(a_e, b_e)


def _task_key(task_id: str) -> str:
    """把 store 任务 id 映射为 BalanceScheduler 可接受的稳定标识。"""
    return "t" + hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# AccountingCoordinator
# ---------------------------------------------------------------------------


class AccountingCoordinator:
    """本地核算协调器：组合账户注册表、余额服务、调度器、费用引擎与 SQLite。

    所有持久化只写非敏感数据；secret 只在 KeychainReader/Provider 内部流转，
    本协调器不记录、不打印、不落盘。
    """

    def __init__(
        self,
        store: Optional[UnifiedStore] = None,
        *,
        data_dir: Optional[str] = None,
        accounts_path: Optional[str] = None,
        pricing_path: Optional[str] = None,
        keychain: Optional[KeychainReader] = None,
        providers: Optional[Dict[str, Any]] = None,
        balance_service: Optional[BalanceService] = None,
        scheduler: Optional[BalanceScheduler] = None,
        cost_engine: Optional[CostEngine] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._data_dir = os.path.abspath(data_dir or DEFAULT_DATA_DIR)
        self._accounts_path = os.path.abspath(
            accounts_path or os.path.join(self._data_dir, "accounts.json")
        )
        self._pricing_path = os.path.abspath(
            pricing_path or os.path.join(self._data_dir, "pricing.json")
        )

        self._store = store if store is not None else UnifiedStore(
            os.path.join(self._data_dir, "monitor.sqlite3"),
            sweep_on_open=False,
        )
        self._registry = AccountRegistry(self._accounts_path)
        self._accounts = self._registry.load_or_create()
        # 共享池一致性校验在注册表解析/构建时完成：成员 provider/currency/
        # Keychain 标签不一致会在这里直接抛错，启动即明确拒绝。
        self._pools = AccountRegistry.build_pools(self._accounts)
        self._pool_refresh_cache: Dict[
            str, Tuple[_dt.datetime, Dict[str, Any]]
        ] = {}

        pricing_registry = PricingRegistry(self._pricing_path)
        pricing_registry.load_or_empty()
        self._pricing = pricing_registry

        self._keychain = keychain if keychain is not None else MacOSKeychainReader()
        if balance_service is not None:
            self._balance_service = balance_service
        else:
            selected_providers = providers if providers is not None else {
                "deepseek": DeepSeekBalanceProvider()
            }
            self._balance_service = BalanceService(providers=selected_providers)
        self._scheduler = scheduler if scheduler is not None else BalanceScheduler()
        self._cost_engine = (
            cost_engine if cost_engine is not None else CostEngine(pricing_registry)
        )

        self._sync_accounts()

    # ------------------------------------------------------------ 只读视图

    @property
    def store(self) -> UnifiedStore:
        return self._store

    @property
    def accounts(self) -> List[AccountConfig]:
        with self._lock:
            return list(self._accounts)

    @property
    def balance_pools(self) -> List[BalancePool]:
        with self._lock:
            return list(self._pools)

    @property
    def keychain(self) -> KeychainReader:
        return self._keychain

    @property
    def balance_service(self) -> BalanceService:
        return self._balance_service

    @property
    def scheduler(self) -> BalanceScheduler:
        return self._scheduler

    @property
    def cost_engine(self) -> CostEngine:
        return self._cost_engine

    # ------------------------------------------------------- 账户同步/视图

    def _account_by_id(self, account_id: str) -> Optional[AccountConfig]:
        for account in self._accounts:
            if account.account_id == account_id:
                return account
        return None

    def _pool_by_id(self, pool_id: str) -> Optional[BalancePool]:
        for pool in self._pools:
            if pool.pool_id == pool_id:
                return pool
        return None

    def _pool_for_account(self, account: AccountConfig) -> Optional[BalancePool]:
        if account.balance_pool_id is None:
            return None
        return self._pool_by_id(account.balance_pool_id)

    @staticmethod
    def _unit_for_account(account: AccountConfig) -> str:
        """调度/快照/结算单位：共享池 id；无池时即账户 id。"""
        return account.balance_pool_id or account.account_id

    def _unit_account_ids(self, unit_id: str) -> List[str]:
        pool = self._pool_by_id(unit_id)
        if pool is not None:
            return list(pool.account_ids)
        return [unit_id]

    def _sync_accounts(self) -> None:
        with self._lock:
            for account in self._accounts:
                self._sync_account(account)

    def _sync_account(self, account: AccountConfig) -> None:
        self._store.ensure_account(
            account.account_id,
            balance_pool_id=account.balance_pool_id,
            provider=account.provider,
            display_name=account.display_name,
            keychain_service=account.keychain_service,
            keychain_account=account.keychain_account,
            currency=account.currency,
            low_balance_threshold=(
                float(account.low_balance_threshold)
                if account.low_balance_threshold is not None
                else None
            ),
            enabled=account.enabled,
        )

    def accounts_view(self) -> List[Dict[str, Any]]:
        """只含非敏感数据的账户视图（含最近余额/失败摘要）。"""
        with self._lock:
            view: List[Dict[str, Any]] = []
            for account in sorted(self._accounts, key=lambda item: item.account_id):
                item = account.to_dict()
                retained = self._store.latest_ok_balance(account.account_id)
                recent_rows = self._store.list_balance_snapshots(
                    account_id=account.account_id, limit=1
                )
                latest_failed = False
                if recent_rows and not recent_rows[0]["ok"]:
                    latest_failed = True
                if retained:
                    item["last_snapshot"] = {
                        "ok": True,
                        "stale": latest_failed,
                        "fetched_at": retained[0]["fetched_at"],
                        "entries": [
                            {
                                "currency": row["currency"],
                                "total_balance": row["total_balance"],
                            }
                            for row in retained
                        ],
                    }
                    if latest_failed:
                        item["last_failure"] = {
                            "fetched_at": recent_rows[0]["fetched_at"],
                            "failure_reason": recent_rows[0]["failure_reason"],
                        }
                elif recent_rows:
                    item["last_snapshot"] = {
                        "ok": False,
                        "stale": False,
                        "fetched_at": recent_rows[0]["fetched_at"],
                        "failure_reason": recent_rows[0]["failure_reason"],
                        "entries": [],
                    }
                view.append(item)
            return view

    def balance_pools_view(self) -> List[Dict[str, Any]]:
        """共享池视图：一张余额卡包含全部成员账户，绝不重复显示余额。"""
        with self._lock:
            view: List[Dict[str, Any]] = []
            for pool in sorted(self._pools, key=lambda item: item.pool_id):
                item = pool.to_dict()
                item["display_name"] = (
                    "DeepSeek 共享余额"
                    if pool.provider == "deepseek"
                    else "%s 共享余额" % pool.provider
                )
                item["description"] = "包含 " + " / ".join(pool.account_ids)
                retained = self._store.latest_ok_balance_pool(pool.pool_id)
                recent_rows = self._store.list_balance_snapshots(
                    balance_pool_id=pool.pool_id, limit=1
                )
                latest_failed = bool(recent_rows and not recent_rows[0]["ok"])
                if retained:
                    item["last_snapshot"] = {
                        "ok": True,
                        "stale": latest_failed,
                        "fetched_at": retained[0]["fetched_at"],
                        "entries": [
                            {
                                "currency": row["currency"],
                                "total_balance": row["total_balance"],
                            }
                            for row in retained
                        ],
                    }
                    if latest_failed:
                        item["last_failure"] = {
                            "fetched_at": recent_rows[0]["fetched_at"],
                            "failure_reason": recent_rows[0]["failure_reason"],
                        }
                elif recent_rows:
                    item["last_snapshot"] = {
                        "ok": False,
                        "stale": False,
                        "fetched_at": recent_rows[0]["fetched_at"],
                        "failure_reason": recent_rows[0]["failure_reason"],
                        "entries": [],
                    }
                item["low"] = False
                if item.get("last_snapshot", {}).get("ok"):
                    for member_id in pool.account_ids:
                        member = self._account_by_id(member_id)
                        if member is None or not member.enabled:
                            continue
                        for entry in item["last_snapshot"]["entries"]:
                            threshold = member.threshold_for(entry["currency"])
                            if threshold is None:
                                continue
                            try:
                                balance = Decimal(str(entry["total_balance"]))
                            except (InvalidOperation, TypeError, ValueError):
                                continue
                            if balance < threshold:
                                item["low"] = True
                view.append(item)
            return view

    # ------------------------------------------------------------ 快照写入

    def _record_balance_result(
        self,
        account: AccountConfig,
        result: BalanceResult,
        reason: str,
        task_group_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        fetched_at = result.fetched_at if result.fetched_at is not None else _now_utc()
        if task_group_id:
            # 组 ID 参与 snapshot_id：不同组在同一时间/原因下绝不碰撞，
            # 同时保持幂等（同组重放生成同一 ID）。
            group_token = hashlib.sha256(
                str(task_group_id).encode("utf-8")
            ).hexdigest()[:16]
            base = "acct:%s:%s:%s:%s" % (
                account.account_id,
                reason,
                group_token,
                _fmt_dt(fetched_at),
            )
        else:
            base = "acct:%s:%s:%s" % (
                account.account_id,
                reason,
                _fmt_dt(fetched_at),
            )
        rows: List[Dict[str, Any]] = []
        if result.ok:
            for entry in result.entries:
                rows.append(
                    {
                        "snapshot_id": "%s:%s" % (base, entry.currency),
                        "account_id": account.account_id,
                        "task_group_id": task_group_id,
                        "reason": reason,
                        "fetched_at": _fmt_dt(fetched_at),
                        "total_balance": float(entry.balance),
                        "currency": entry.currency,
                        "ok": True,
                        "failure_reason": None,
                    }
                )
        else:
            rows.append(
                {
                    "snapshot_id": base + ":failed",
                    "account_id": account.account_id,
                    "task_group_id": task_group_id,
                    "reason": reason,
                    "fetched_at": _fmt_dt(fetched_at),
                    "total_balance": None,
                    "currency": None,
                    "ok": False,
                    "failure_reason": "%s:%s"
                    % (result.error_category, result.reason or "unknown"),
                }
            )
        return self._store.record_balance_snapshots(rows)

    def _record_pool_balance_result(
        self,
        pool: BalancePool,
        result: BalanceResult,
        reason: str,
        task_group_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """把一次池级查询写入每个成员账户的快照行（同一 fetched_at）。

        balance_pool_id 参与 snapshot_id，保证池内成员互不碰撞且重放幂等；
        latest_ok_balance_pool 按币种去重，因此同一余额只结算/显示一次。
        """
        fetched_at = result.fetched_at if result.fetched_at is not None else _now_utc()
        if task_group_id:
            group_token = hashlib.sha256(
                str(task_group_id).encode("utf-8")
            ).hexdigest()[:16]
            group_suffix = ":%s" % group_token
        else:
            group_suffix = ""
        rows: List[Dict[str, Any]] = []
        for member_id in pool.account_ids:
            base = "pool:%s:acct:%s:%s%s:%s" % (
                pool.pool_id,
                member_id,
                reason,
                group_suffix,
                _fmt_dt(fetched_at),
            )
            if result.ok:
                for entry in result.entries:
                    rows.append(
                        {
                            "snapshot_id": "%s:%s" % (base, entry.currency),
                            "account_id": member_id,
                            "balance_pool_id": pool.pool_id,
                            "task_group_id": task_group_id,
                            "reason": reason,
                            "fetched_at": _fmt_dt(fetched_at),
                            "total_balance": float(entry.balance),
                            "currency": entry.currency,
                            "ok": True,
                            "failure_reason": None,
                        }
                    )
            else:
                rows.append(
                    {
                        "snapshot_id": base + ":failed",
                        "account_id": member_id,
                        "balance_pool_id": pool.pool_id,
                        "task_group_id": task_group_id,
                        "reason": reason,
                        "fetched_at": _fmt_dt(fetched_at),
                        "total_balance": None,
                        "currency": None,
                        "ok": False,
                        "failure_reason": "%s:%s"
                        % (result.error_category, result.reason or "unknown"),
                    }
                )
        return self._store.record_balance_snapshots(rows)

    def refresh_pool(
        self,
        pool_id: str,
        now: Optional[_dt.datetime] = None,
        reason: str = "manual",
        task_group_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """刷新共享池余额：一次上游查询，写入全部成员账户快照。

        连续 manual 刷新（同一池 5 秒内）返回缓存结果，避免旧客户端对
        多个成员账户分别触发刷新时重复查询；边界/空闲刷新由调度器按池
        去重，不走此缓存。
        """
        pool = self._pool_by_id(pool_id)
        if pool is None:
            return {
                "ok": False,
                "pool_id": pool_id,
                "stale": False,
                "reason": "unknown_pool",
                "error_category": "unknown",
                "task_group_id": task_group_id,
                "account_ids": [],
                "entries": [],
            }
        enabled_members = []
        for member_id in pool.account_ids:
            member = self._account_by_id(member_id)
            if member is not None and member.enabled:
                enabled_members.append(member_id)
        if not enabled_members:
            return {
                "ok": False,
                "pool_id": pool_id,
                "stale": False,
                "reason": "disabled",
                "error_category": "disabled",
                "task_group_id": task_group_id,
                "account_ids": list(pool.account_ids),
                "entries": [],
            }
        fetched_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        if reason == "manual" and task_group_id is None:
            cached = self._pool_refresh_cache.get(pool_id)
            if cached is not None and (fetched_at - cached[0]) < _dt.timedelta(
                seconds=float(SNAPSHOT_COOLDOWN_SECONDS_DEFAULT)
            ):
                reply = dict(cached[1])
                reply["pool_id"] = pool_id
                return reply

        account = self._account_by_id(pool.account_ids[0])
        if account is None:
            return {
                "ok": False,
                "pool_id": pool_id,
                "stale": False,
                "reason": "unknown_account",
                "error_category": "unknown",
                "task_group_id": task_group_id,
                "account_ids": list(pool.account_ids),
                "entries": [],
            }

        def _store_fallback() -> Optional[BalanceResult]:
            rows = self._store.latest_ok_balance_pool(pool.pool_id)
            return self._balance_result_from_rows(
                rows, account, balance_pool_id=pool.pool_id
            )

        try:
            result = self._balance_service.fetch(
                account,
                self._keychain,
                now=fetched_at,
                balance_pool_id=pool.pool_id,
            )
            self._scheduler.note_snapshot(
                pool.pool_id,
                at=result.fetched_at or fetched_at,
                ok=result.ok,
            )
            recorded = self._record_pool_balance_result(
                pool, result, reason, task_group_id=task_group_id
            )
            fallback = _store_fallback() if not result.ok else None
            reply = {
                "ok": result.ok,
                "pool_id": pool_id,
                "account_id": pool.account_ids[0],
                "account_ids": list(pool.account_ids),
                "stale": fallback is not None,
                "error_category": result.error_category,
                "reason": result.reason,
                "fetched_at": _fmt_dt(result.fetched_at or fetched_at),
                "task_group_id": task_group_id,
                "entries": [
                    entry.to_dict()
                    for entry in (
                        fallback.entries
                        if fallback is not None
                        else result.entries
                    )
                ],
                "recorded": recorded,
            }
        except Exception as exc:  # noqa: BLE001 - 单池失败不得影响其他池
            failure_reason = "refresh_error:%s" % type(exc).__name__
            failed = BalanceResult(
                account_id=pool.account_ids[0],
                balance_pool_id=pool.pool_id,
                provider=pool.provider,
                entries=(),
                fetched_at=fetched_at,
                ok=False,
                error_category="unknown",
                stale=False,
                reason=failure_reason,
            )
            self._scheduler.note_snapshot(pool.pool_id, at=fetched_at, ok=False)
            recorded = self._record_pool_balance_result(
                pool, failed, reason, task_group_id=task_group_id
            )
            fallback = _store_fallback()
            reply = {
                "ok": False,
                "pool_id": pool_id,
                "account_id": pool.account_ids[0],
                "account_ids": list(pool.account_ids),
                "stale": fallback is not None,
                "error_category": "unknown",
                "reason": failure_reason,
                "fetched_at": _fmt_dt(fetched_at),
                "task_group_id": task_group_id,
                "entries": [
                    entry.to_dict() for entry in fallback.entries
                ]
                if fallback is not None
                else [],
                "recorded": recorded,
            }
        if reason == "manual" and task_group_id is None:
            self._pool_refresh_cache[pool_id] = (fetched_at, dict(reply))
        return reply

    def refresh_account(
        self,
        account_id: str,
        now: Optional[_dt.datetime] = None,
        reason: str = "manual",
        task_group_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """刷新单个账户余额；池成员委托 refresh_pool 单次查询。"""
        account = self._account_by_id(account_id)
        if account is None:
            return {
                "ok": False,
                "account_id": account_id,
                "stale": False,
                "reason": "unknown_account",
                "error_category": "unknown",
                "task_group_id": task_group_id,
                "entries": [],
            }
        if not account.enabled:
            return {
                "ok": False,
                "account_id": account_id,
                "stale": False,
                "reason": "disabled",
                "error_category": "disabled",
                "task_group_id": task_group_id,
                "entries": [],
            }
        pool = self._pool_for_account(account)
        if pool is not None:
            reply = self.refresh_pool(
                pool.pool_id,
                now=now,
                reason=reason,
                task_group_id=task_group_id,
            )
            reply = dict(reply)
            reply["account_id"] = account_id
            return reply
        fetched_at = _ensure_aware(now, "now") if now is not None else _now_utc()

        def _store_fallback() -> Optional[BalanceResult]:
            rows = self._store.latest_ok_balance(account_id)
            return self._balance_result_from_rows(rows, account)

        try:
            result = self._balance_service.fetch(
                account, self._keychain, now=fetched_at
            )
            self._scheduler.note_snapshot(
                account_id, at=result.fetched_at or fetched_at, ok=result.ok
            )
            if result.ok:
                recorded = self._record_balance_result(
                    account, result, reason, task_group_id=task_group_id
                )
                return {
                    "ok": True,
                    "account_id": account_id,
                    "stale": False,
                    "error_category": result.error_category,
                    "reason": result.reason,
                    "fetched_at": _fmt_dt(result.fetched_at or fetched_at),
                    "task_group_id": task_group_id,
                    "entries": [entry.to_dict() for entry in result.entries],
                    "recorded": recorded,
                }
            recorded = self._record_balance_result(
                account, result, reason, task_group_id=task_group_id
            )
            # 协调器刚重启时内存 ledger 为空：回退必须来自 SQLite。
            fallback = _store_fallback()
            return {
                "ok": False,
                "account_id": account_id,
                "stale": fallback is not None,
                "error_category": result.error_category,
                "reason": result.reason,
                "fetched_at": _fmt_dt(result.fetched_at or fetched_at),
                "task_group_id": task_group_id,
                "entries": [entry.to_dict() for entry in fallback.entries]
                if fallback is not None
                else [],
                "recorded": recorded,
            }
        except Exception as exc:  # noqa: BLE001 - 单账户失败不得影响其他账户
            failure_reason = "refresh_error:%s" % type(exc).__name__
            failed = BalanceResult(
                account_id=account_id,
                provider=account.provider,
                entries=(),
                fetched_at=fetched_at,
                ok=False,
                error_category="unknown",
                stale=False,
                reason=failure_reason,
            )
            self._scheduler.note_snapshot(account_id, at=fetched_at, ok=False)
            recorded = self._record_balance_result(
                account, failed, reason, task_group_id=task_group_id
            )
            fallback = _store_fallback()
            return {
                "ok": False,
                "account_id": account_id,
                "stale": fallback is not None,
                "error_category": "unknown",
                "reason": failure_reason,
                "fetched_at": _fmt_dt(fetched_at),
                "task_group_id": task_group_id,
                "entries": [entry.to_dict() for entry in fallback.entries]
                if fallback is not None
                else [],
                "recorded": recorded,
            }

    def _group_id_for_task(
        self, unit_id: str, task_id: str
    ) -> Optional[str]:
        """同调度单位（池或无池账户）区间连通组的稳定组 ID。"""
        group = self._overlap_group(unit_id, task_id)

        def sort_key(task: Dict[str, Any]):
            started = self._parse_dt(task.get("started_at"))
            return (
                0 if started is not None else 1,
                started
                if started is not None
                else _dt.datetime.max.replace(tzinfo=_UTC),
                str(task.get("task_id") or ""),
            )

        return min(group, key=sort_key).get("task_id")

    # ------------------------------------------------------------ 任务边界

    def on_task_start(
        self,
        task_id: str,
        now: Optional[_dt.datetime] = None,
    ) -> Dict[str, Any]:
        """任务开始边界（任务已写入 UnifiedStore）：按池/账户触发开始快照。"""
        task = self._store.get_task(task_id)
        if task is None:
            raise ValueError("unknown task: %s" % task_id)
        account_id = task.get("account_id")
        if not account_id:
            return {"ok": False, "task_id": task_id, "reason": "task_has_no_account"}
        account = self._account_by_id(account_id)
        if account is None:
            return {
                "ok": False,
                "task_id": task_id,
                "account_id": account_id,
                "reason": "unknown_account",
            }
        self._sync_account(account)
        unit_id = self._unit_for_account(account)
        boundary = (
            _ensure_aware(now, "now")
            if now is not None
            else (self._parse_dt(task.get("started_at")) or _now_utc())
        )
        decisions = self._scheduler.on_task_start(
            unit_id, _task_key(task_id), now=boundary
        )
        group_id = self._group_id_for_task(unit_id, task_id) if decisions else None
        snapshots = []
        for decision in decisions:
            snapshots.append(
                self._refresh_unit(
                    unit_id,
                    account_id=account_id,
                    now=decision.decided_at,
                    reason=decision.reason,
                    task_group_id=group_id,
                )
            )
        return {
            "ok": True,
            "task_id": task_id,
            "account_id": account_id,
            "balance_pool_id": account.balance_pool_id,
            "decisions": [decision.to_dict() for decision in decisions],
            "snapshots": snapshots,
        }

    def on_task_end(
        self,
        task_id: str,
        now: Optional[_dt.datetime] = None,
    ) -> Dict[str, Any]:
        """任务结束边界：结束快照（按池单次）+ 组结算。"""
        task = self._store.get_task(task_id)
        if task is None:
            raise ValueError("unknown task: %s" % task_id)
        if task.get("status") != "ended":
            return {
                "ok": False,
                "task_id": task_id,
                "reason": "task_not_ended",
            }
        account_id = task.get("account_id")
        if not account_id:
            return {"ok": False, "task_id": task_id, "reason": "task_has_no_account"}
        account = self._account_by_id(account_id)
        if account is None:
            return {
                "ok": False,
                "task_id": task_id,
                "account_id": account_id,
                "reason": "unknown_account",
            }
        self._sync_account(account)
        unit_id = self._unit_for_account(account)
        boundary = (
            _ensure_aware(now, "now")
            if now is not None
            else (self._parse_dt(task.get("ended_at")) or _now_utc())
        )
        decisions = self._scheduler.on_task_end(
            unit_id, _task_key(task_id), now=boundary
        )
        group_id = self._group_id_for_task(unit_id, task_id) if decisions else None
        snapshots = []
        for decision in decisions:
            snapshots.append(
                self._refresh_unit(
                    unit_id,
                    account_id=account_id,
                    now=decision.decided_at,
                    reason=decision.reason,
                    task_group_id=group_id,
                )
            )
        settlement = self._settle_if_ready(task, now=now)
        return {
            "ok": True,
            "task_id": task_id,
            "account_id": account_id,
            "balance_pool_id": account.balance_pool_id,
            "decisions": [decision.to_dict() for decision in decisions],
            "snapshots": snapshots,
            "settlement": settlement,
        }

    def _refresh_unit(
        self,
        unit_id: str,
        *,
        account_id: str,
        now: Optional[_dt.datetime] = None,
        reason: str = "manual",
        task_group_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按调度单位刷新：池走 refresh_pool，无池账户走 refresh_account。"""
        pool = self._pool_by_id(unit_id)
        if pool is not None:
            reply = self.refresh_pool(
                pool.pool_id,
                now=now,
                reason=reason,
                task_group_id=task_group_id,
            )
            reply = dict(reply)
            reply["account_id"] = account_id
            return reply
        return self.refresh_account(
            unit_id,
            now=now,
            reason=reason,
            task_group_id=task_group_id,
        )

    def idle_tick(self, now: Optional[_dt.datetime] = None) -> Dict[str, Any]:
        """空闲调度单位（池或无池账户）超过 10 分钟未刷新时触发快照。

        顺带回收孤儿任务：来源进程崩溃/被强杀而未上报 tasks/end 的
        running 任务，超过 ORPHAN_TASK_GRACE_SECONDS 无活动即标记 ended
        （exit_status='orphaned'）并走正常组结算。
        """
        decided_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        reclaimed: List[str] = []
        try:
            reclaimed = self._store.reclaim_orphaned_tasks()
        except Exception as exc:  # noqa: BLE001 - 回收失败不得影响本次 tick
            reclaimed = []
            traceback.print_exc()
        for task_id in reclaimed:
            try:
                self.on_task_end(task_id, now=decided_at)
            except Exception as exc:  # noqa: BLE001 - 单任务失败不影响其他任务
                traceback.print_exc()
        active: Dict[str, List[str]] = {}
        for status in ("running", "queued"):
            for task in self._store.list_tasks(status=status, limit=10000):
                account_id = task.get("account_id")
                if account_id:
                    account = self._account_by_id(account_id)
                    unit_id = (
                        self._unit_for_account(account)
                        if account is not None
                        else account_id
                    )
                    active.setdefault(unit_id, []).append(_task_key(task["task_id"]))
        for account in self._accounts:
            active.setdefault(self._unit_for_account(account), [])
        decisions = self._scheduler.tick(now=decided_at, active_tasks=active)
        refreshes: Dict[str, Dict[str, Any]] = {}
        for decision in decisions:
            try:
                unit_id = decision.account_id
                pool = self._pool_by_id(unit_id)
                if pool is not None:
                    refreshes[unit_id] = self.refresh_pool(
                        unit_id,
                        now=decided_at,
                        reason=decision.reason,
                    )
                else:
                    refreshes[unit_id] = self.refresh_account(
                        unit_id,
                        now=decided_at,
                        reason=decision.reason,
                    )
            except Exception as exc:  # noqa: BLE001 - 单单位失败不得影响其他单位
                unit_id = decision.account_id
                refreshes[unit_id] = {
                    "ok": False,
                    "account_id": unit_id,
                    "stale": False,
                    "error_category": "unknown",
                    "reason": "idle_refresh_error:%s" % type(exc).__name__,
                    "entries": [],
                }
        return {
            "ok": True,
            "decisions": [decision.to_dict() for decision in decisions],
            "refreshes": refreshes,
        }

    def _overlap_group(self, unit_id: str, task_id: str) -> List[Dict[str, Any]]:
        """同池（无池时同账户）按区间连通分组；运行/排队任务也参与。"""
        tasks: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for account_id in self._unit_account_ids(unit_id):
            for task in self._store.list_tasks(account_id=account_id, limit=10000):
                if task["task_id"] not in seen:
                    seen.add(task["task_id"])
                    tasks.append(task)
        by_id = {task["task_id"]: task for task in tasks}
        if task_id not in by_id:
            raise ValueError("unknown task: %s" % task_id)
        intervals = {
            task["task_id"]: (
                self._parse_dt(task.get("started_at")),
                self._parse_dt(task.get("ended_at")),
            )
            for task in tasks
        }
        parent = {task["task_id"]: task["task_id"] for task in tasks}

        def find(item: str) -> str:
            while parent[item] != item:
                parent[item] = parent[parent[item]]
                item = parent[item]
            return item

        def union(a: str, b: str) -> None:
            root_a, root_b = find(a), find(b)
            if root_a != root_b:
                parent[root_b] = root_a

        ids = list(by_id)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a_id, b_id = ids[i], ids[j]
                a_start, a_end = intervals[a_id]
                b_start, b_end = intervals[b_id]
                if _intervals_overlap(a_start, a_end, b_start, b_end):
                    union(a_id, b_id)
        root = find(task_id)
        return [by_id[tid] for tid in ids if find(tid) == root]

    # ---------------------------------------------------------------- 结算

    def _parse_dt(self, value: Any) -> Optional[_dt.datetime]:
        return _parse_dt(value)

    def _task_cost_input(
        self,
        task: Dict[str, Any],
        account: AccountConfig,
    ) -> TaskCostInput:
        request_inputs: List[RequestCostInput] = []
        for request in self._store.list_requests(
            task_id=task["task_id"], limit=10000
        ):
            request_inputs.append(
                RequestCostInput(
                    request_id=request.get("request_id") or "",
                    input_tokens=int(request.get("input_tokens") or 0),
                    output_tokens=int(request.get("output_tokens") or 0),
                    cached_input_tokens=int(request.get("cached_tokens") or 0),
                    upstream_cost=_to_decimal_optional(
                        request.get("upstream_cost")
                    ),
                    upstream_currency=request.get("currency"),
                )
            )
        return TaskCostInput(
            task_id=task["task_id"],
            account_id=task["account_id"],
            balance_pool_id=account.balance_pool_id,
            model=task.get("model"),
            provider=account.provider,
            requests=request_inputs or None,
            started_at=self._parse_dt(task.get("started_at")),
            ended_at=self._parse_dt(task.get("ended_at")),
        )

    @staticmethod
    def _balance_result_from_rows(
        rows: List[Dict[str, Any]],
        account: AccountConfig,
        balance_pool_id: Optional[str] = None,
    ) -> Optional[BalanceResult]:
        if not rows:
            return None
        entries = tuple(
            BalanceEntry(
                row["currency"],
                Decimal(str(row["total_balance"])),
                True,
            )
            for row in rows
            if row.get("currency") is not None
        )
        if not entries:
            return None
        first = rows[0]
        return BalanceResult(
            account_id=first["account_id"],
            balance_pool_id=balance_pool_id,
            provider=account.provider,
            entries=entries,
            fetched_at=_parse_dt(first["fetched_at"]),
            ok=True,
            error_category=ERROR_CATEGORY_OK,
            stale=False,
            reason=None,
        )

    def _settle_if_ready(
        self,
        task: Dict[str, Any],
        now: Optional[_dt.datetime] = None,
    ) -> Dict[str, Any]:
        """任务所属池级重叠组全部结束后才结算；运行中任务绝不结算。"""
        try:
            account_id = task.get("account_id")
            if not account_id:
                return {
                    "settled": False,
                    "reason": "task_has_no_account",
                    "task_ids": [task["task_id"]],
                }
            account = self._account_by_id(account_id)
            unit_id = (
                self._unit_for_account(account)
                if account is not None
                else account_id
            )
            group = self._overlap_group(unit_id, task["task_id"])
            if any(
                member.get("status") in ("running", "queued") for member in group
            ):
                # 组内仍有任务运行，余额差暂无法分摊；若本任务已有合法
                # Token 用量且 pricing.json 可匹配，先当场写入一条
                # token_local_estimate，避免任务结束后长期显示"未核算"。
                # 组结算后 balance_delta_estimate 会追加并优先展示。
                self._record_token_estimate_if_possible(task)
                return {
                    "settled": False,
                    "reason": "group_running",
                    "account_id": account_id,
                    "balance_pool_id": (
                        account.balance_pool_id if account is not None else None
                    ),
                    "task_ids": [member["task_id"] for member in group],
                }
            return self._settle_group(group, unit_id, now=now)
        except Exception as exc:  # noqa: BLE001 - 单账户结算失败不得影响其他账户
            return {
                "settled": False,
                "reason": "settlement_error:%s" % type(exc).__name__,
                "task_ids": [task["task_id"]],
            }

    def _record_token_estimate_if_possible(
        self, task: Dict[str, Any]
    ) -> None:
        """组未结算（并行任务仍在运行）时，用本地 pricing.json × Token
        用量给该任务当场写一条估算核算（fail-open，不改变结算流程）。

        组结算后 balance_delta_estimate / upstream_exact 会追加新核算行，
        展示视图按既有优先级自动覆盖，因此这里不会造成双重计价。
        """
        try:
            account_id = task.get("account_id")
            account = self._account_by_id(account_id) if account_id else None
            if account is None:
                return
            task_input = self._task_cost_input(task, account)
            estimate = self._cost_engine._token_estimate(task_input, account)
            if estimate is None:
                return
            amount, currency, _entry = estimate
            self._store.record_cost_result(
                task["task_id"],
                "token_local_estimate",
                amount=float(amount),
                currency=currency,
                confidence=0.95,
                account_delta=None,
                reason="token_local_estimate",
                uncertain=False,
            )
        except Exception:  # noqa: BLE001 - 估算失败不得影响事件流
            return

    def _settle_group(
        self,
        tasks: Sequence[Dict[str, Any]],
        unit_id: str,
        now: Optional[_dt.datetime] = None,
    ) -> Dict[str, Any]:
        accounts = {
            task["account_id"]: self._account_by_id(task["account_id"])
            for task in tasks
        }
        if any(account is None for account in accounts.values()):
            account_id = tasks[0]["account_id"]
            return {
                "settled": False,
                "reason": "unknown_account",
                "account_id": account_id,
                "task_ids": [task["task_id"] for task in tasks],
            }
        pool = self._pool_by_id(unit_id)
        account = next(
            (item for item in accounts.values() if item is not None), None
        )
        account_ids = sorted({task["account_id"] for task in tasks})
        starts = [
            parsed
            for parsed in (self._parse_dt(task.get("started_at")) for task in tasks)
            if parsed is not None
        ]
        ends = [
            parsed
            for parsed in (self._parse_dt(task.get("ended_at")) for task in tasks)
            if parsed is not None
        ]
        head_time = min(starts) if starts else None
        tail_time = max(ends) if ends else None
        if pool is not None:
            head_rows = (
                self._store.latest_ok_balance_pool(
                    pool.pool_id, at_or_before=_fmt_dt(head_time)
                )
                if head_time is not None
                else []
            )
            tail_rows = (
                self._store.latest_ok_balance_pool(
                    pool.pool_id, at_or_before=_fmt_dt(tail_time)
                )
                if tail_time is not None
                else []
            )
            before = self._balance_result_from_rows(
                head_rows, account, balance_pool_id=pool.pool_id
            )
            after = self._balance_result_from_rows(
                tail_rows, account, balance_pool_id=pool.pool_id
            )
        else:
            head_rows = (
                self._store.latest_ok_balance(
                    unit_id, at_or_before=_fmt_dt(head_time)
                )
                if head_time is not None
                else []
            )
            tail_rows = (
                self._store.latest_ok_balance(
                    unit_id, at_or_before=_fmt_dt(tail_time)
                )
                if tail_time is not None
                else []
            )
            before = self._balance_result_from_rows(head_rows, account)
            after = self._balance_result_from_rows(tail_rows, account)
        calculated_at = (
            _ensure_aware(now, "now")
            if now is not None
            else (tail_time or _now_utc())
        )
        inputs = [
            self._task_cost_input(task, accounts[task["account_id"]])
            for task in tasks
        ]
        results: List[Dict[str, Any]] = []
        for task, task_input in zip(tasks, inputs):
            task_account = accounts[task["account_id"]]
            result = self._cost_engine.compute_task_cost(
                task_input,
                account=task_account,
                before=before,
                after=after,
                group_tasks=inputs,
                now=calculated_at,
            )
            self._store.record_cost_result(
                task["task_id"],
                result.method,
                amount=float(result.amount) if result.amount is not None else None,
                currency=result.currency,
                confidence=float(result.confidence),
                account_delta=(
                    float(result.account_delta)
                    if result.account_delta is not None
                    else None
                ),
                reason=result.reason,
                uncertain=result.uncertain,
            )
            if result.uncertain:
                quality = "uncertain"
            elif result.method == "upstream_exact":
                quality = "exact"
            else:
                quality = "estimate"
            self._store.update_task_attribution_quality(
                task["task_id"], quality
            )
            results.append(result.to_dict())
        return {
            "settled": True,
            "account_id": account_ids[0] if account_ids else None,
            "account_ids": account_ids,
            "balance_pool_id": pool.pool_id if pool is not None else None,
            "task_ids": [task["task_id"] for task in tasks],
            "head": (
                {
                    "fetched_at": head_rows[0]["fetched_at"],
                    "entries": [
                        {
                            "currency": row["currency"],
                            "total_balance": row["total_balance"],
                        }
                        for row in head_rows
                    ],
                }
                if head_rows
                else None
            ),
            "tail": (
                {
                    "fetched_at": tail_rows[0]["fetched_at"],
                    "entries": [
                        {
                            "currency": row["currency"],
                            "total_balance": row["total_balance"],
                        }
                        for row in tail_rows
                    ],
                }
                if tail_rows
                else None
            ),
            "results": results,
        }


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _fixed_time(hour: int, minute: int = 0, second: int = 0) -> _dt.datetime:
    return _dt.datetime(2026, 8, 8, hour, minute, second, tzinfo=_UTC)


class _FakeKeychainReader(KeychainReader):
    def __init__(self, secret: str = "sk-b2-test-secret-9f3c2a71") -> None:
        self._secret = secret
        self.calls: List[Tuple[str, str]] = []

    def read(self, service: str, account: str) -> KeychainCredential:
        self.calls.append((service, account))
        return KeychainCredential(self._secret)

    def __repr__(self) -> str:
        return "<FakeKeychainReader redacted>"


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

    def get(
        self,
        url: str,
        headers: Dict[str, str],
        timeout: float = 30.0,
    ) -> Tuple[int, bytes]:
        self.calls.append((url, dict(headers), timeout))
        if self.error is not None:
            raise self.error
        return self.status, self.body


class _FakeBalanceProvider:
    """自检用假 Provider：按账户队列返回余额，或按账户固定失败。"""

    provider = "deepseek"

    def __init__(
        self,
        balances: Optional[Dict[str, List[List[Tuple[str, str]]]]] = None,
        failures: Optional[Dict[str, Tuple[str, str]]] = None,
        raises: Optional[Dict[str, Exception]] = None,
    ) -> None:
        self._balances = dict(balances or {})
        self._failures = dict(failures or {})
        self._raises = dict(raises or {})
        self.calls: List[Tuple[str, Optional[_dt.datetime]]] = []

    def fail_account(
        self, account_id: str, category: str, reason: str
    ) -> None:
        self._failures[account_id] = (category, reason)

    def fetch(
        self,
        account: AccountConfig,
        keychain: KeychainReader,
        now: Optional[_dt.datetime] = None,
    ) -> BalanceResult:
        self.calls.append((account.account_id, now))
        fetched_at = _ensure_aware(now, "now") if now is not None else _now_utc()
        if account.account_id in self._raises:
            raise self._raises[account.account_id]
        if account.account_id in self._failures:
            category, reason = self._failures[account.account_id]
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
        queue = self._balances.get(account.account_id)
        if not queue:
            raise AssertionError(
                "no fake balance queued for %s" % account.account_id
            )
        item = queue.pop(0)
        entries = tuple(
            BalanceEntry(currency, Decimal(str(balance)), True)
            for currency, balance in item
        )
        return BalanceResult(
            account_id=account.account_id,
            provider=account.provider,
            entries=entries,
            fetched_at=fetched_at,
            ok=True,
            error_category=ERROR_CATEGORY_OK,
            stale=False,
            reason=None,
        )


def _write_accounts(
    path: str, accounts: Sequence[AccountConfig]
) -> None:
    AccountRegistry(path).save(accounts)


def _iso(value: _dt.datetime) -> str:
    return _ensure_aware(value, "value").isoformat()


def _start_task(
    store: UnifiedStore,
    event_id: str,
    task_id: str,
    account_id: str,
    started_at: _dt.datetime,
    model: Optional[str] = None,
) -> None:
    event: Dict[str, Any] = {
        "event_id": event_id,
        "event_type": "tasks/start",
        "source_id": "codex-worker",
        "occurred_at": _iso(started_at),
        "task_id": task_id,
        "account_id": account_id,
    }
    if model:
        event["model"] = model
    store.task_start(event)


def _end_task(
    store: UnifiedStore,
    event_id: str,
    task_id: str,
    ended_at: _dt.datetime,
) -> None:
    store.task_end(
        {
            "event_id": event_id,
            "event_type": "tasks/end",
            "source_id": "codex-worker",
            "occurred_at": _iso(ended_at),
            "task_id": task_id,
            "ended_at": _iso(ended_at),
            "exit_status": "ok",
        }
    )


def _add_request(
    store: UnifiedStore,
    event_id: str,
    task_id: str,
    *,
    started_at: Optional[_dt.datetime] = None,
    ended_at: Optional[_dt.datetime] = None,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    cached_tokens: Optional[int] = None,
    upstream_cost: Optional[float] = None,
    currency: Optional[str] = None,
) -> None:
    started_at = started_at or _now_utc()
    ended_at = ended_at or started_at
    store.request_start(
        {
            "event_id": event_id + "-s",
            "event_type": "requests/start",
            "source_id": "codex-worker",
            "occurred_at": _iso(started_at),
            "task_id": task_id,
            "request_id": event_id + "-req",
        }
    )
    end: Dict[str, Any] = {
        "event_id": event_id + "-e",
        "event_type": "requests/end",
        "source_id": "codex-worker",
        "occurred_at": _iso(ended_at),
        "task_id": task_id,
        "request_id": event_id + "-req",
        "ended_at": _iso(ended_at),
        "status": "ended",
    }
    if input_tokens is not None:
        end["input_tokens"] = input_tokens
    if output_tokens is not None:
        end["output_tokens"] = output_tokens
    if cached_tokens is not None:
        end["cached_tokens"] = cached_tokens
    if upstream_cost is not None:
        end["upstream_cost"] = upstream_cost
    if currency is not None:
        end["currency"] = currency
    store.request_end(end)


def _db_scan(
    store: UnifiedStore, forbidden: Sequence[str]
) -> None:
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
                row[1]
                for row in connection.execute("PRAGMA table_info(%s)" % table)
            ]
            for column in columns:
                rows = connection.execute(
                    "SELECT %s FROM %s" % (column, table)
                ).fetchall()
                for row in rows:
                    value = row[0]
                    if value is None:
                        continue
                    text = str(value)
                    for token in forbidden:
                        _check(
                            token not in text,
                            "forbidden text leaked into %s.%s" % (table, column),
                        )

    store._in_read(read)


def _test_default_account_sync(tmp: str) -> None:
    data_dir = os.path.join(tmp, "default")
    coord = AccountingCoordinator(data_dir=data_dir)
    _check(len(coord.accounts) == 1, "default must contain one account")
    _check(
        coord.accounts[0].account_id == "codex-deepseek",
        "default account id mismatch",
    )
    _check(
        isinstance(coord.keychain, MacOSKeychainReader),
        "default keychain must be MacOSKeychainReader",
    )
    _check(
        isinstance(coord.balance_service, BalanceService),
        "default balance service missing",
    )
    _check(
        isinstance(
            coord.balance_service._providers.get("deepseek"),
            DeepSeekBalanceProvider,
        ),
        "default provider must be DeepSeekBalanceProvider",
    )
    view = coord.accounts_view()
    _check(len(view) == 1 and view[0]["account_id"] == "codex-deepseek", "view mismatch")
    _check("hermes" not in json.dumps(view), "hermes account created by default")
    db_accounts = coord.store.list_accounts()
    _check(len(db_accounts) == 1, "store account sync count mismatch")
    row = db_accounts[0]
    _check(row["provider"] == "deepseek", "provider not synced")
    _check(row["keychain_service"] == "codex-deepseek-api", "keychain service not synced")
    _check(row["keychain_account"] == "deepseek", "keychain account not synced")
    _check(row["currency"] == "CNY", "currency not synced")
    _check(row["enabled"] == 1, "enabled not synced")
    _check(
        not os.path.exists(os.path.join(data_dir, "pricing.json")),
        "pricing.json must remain optional",
    )
    accounts_raw = open(
        os.path.join(data_dir, "accounts.json"), "r", encoding="utf-8"
    ).read()
    _check("sk-" not in accounts_raw, "secret leaked into accounts.json")

    # 假 Transport + 假 Keychain 注入路径（绝不访问真实网络/Keychain）。
    transport = _FakeHTTPTransport(
        status=200,
        body=(
            b'{"is_available":true,"balance_infos":['
            b'{"currency":"CNY","total_balance":"88.00"}]}'
        ),
    )
    secret = "sk-b2-injected-secret-42"
    keychain = _FakeKeychainReader(secret)
    provider = DeepSeekBalanceProvider(transport)
    coord2 = AccountingCoordinator(
        data_dir=os.path.join(tmp, "injected"),
        keychain=keychain,
        balance_service=BalanceService(providers={"deepseek": provider}),
    )
    t0 = _fixed_time(9, 0)
    result = coord2.refresh_account("codex-deepseek", now=t0)
    _check(result["ok"], "injected refresh should succeed")
    _check(len(transport.calls) == 1, "transport must be called once")
    _check(transport.calls[0][0] == DEEPSEEK_BALANCE_URL, "endpoint must be fixed")
    auth = transport.calls[0][1].get("Authorization", "")
    _check(auth == "Bearer " + secret, "authorization header mismatch")
    _check(
        keychain.calls == [("codex-deepseek-api", "deepseek")],
        "keychain lookup arguments mismatch",
    )
    rows = coord2.store.list_balance_snapshots(account_id="codex-deepseek")
    _check(
        len(rows) == 1
        and rows[0]["ok"] == 1
        and abs(rows[0]["total_balance"] - 88.0) < 1e-9,
        "injected snapshot row mismatch",
    )


def _test_two_account_isolation(tmp: str) -> None:
    accounts_path = os.path.join(tmp, "isolation", "accounts.json")
    store = UnifiedStore(os.path.join(tmp, "isolation", "monitor.sqlite3"), sweep_on_open=False)
    _write_accounts(
        accounts_path,
        [
            AccountConfig.default_deepseek(),
            AccountConfig(
                account_id="hermes-codex",
                provider="hermes",
                keychain_service="hermes-keychain-svc",
                keychain_account="hermes-user",
                currency="USD",
            ),
        ],
    )
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [[("CNY", "100.00")], [("CNY", "99.00")]]
        }
    )
    coord = AccountingCoordinator(
        store=store,
        accounts_path=accounts_path,
        pricing_path=os.path.join(tmp, "isolation", "pricing.json"),
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(
            providers={"deepseek": DeepSeekBalanceProvider(_FakeHTTPTransport())}
        ),
    )
    # 覆盖协调器注入的 provider：hermes 无适配器，codex 用队列假 Provider。
    coord._balance_service = BalanceService(providers={"deepseek": fake})
    failed = coord.refresh_account("hermes-codex", now=_fixed_time(8, 0))
    _check(not failed["ok"], "hermes refresh should fail")
    _check(
        failed["error_category"] == "unsupported",
        "hermes failure category mismatch",
    )
    ok = coord.refresh_account("codex-deepseek", now=_fixed_time(8, 1))
    _check(ok["ok"], "codex refresh should succeed")
    hermes_rows = store.list_balance_snapshots(account_id="hermes-codex")
    _check(
        len(hermes_rows) == 1
        and hermes_rows[0]["ok"] == 0
        and hermes_rows[0]["failure_reason"] == "unsupported:no_provider_adapter",
        "hermes failure row mismatch",
    )
    codex_rows = store.list_balance_snapshots(account_id="codex-deepseek")
    _check(
        len(codex_rows) == 1 and codex_rows[0]["ok"] == 1,
        "codex success row mismatch",
    )
    # 失败账户再次刷新不影响成功账户的保留快照。
    failed_again = coord.refresh_account("hermes-codex", now=_fixed_time(8, 2))
    _check(not failed_again["ok"], "hermes second refresh should fail")
    _check(
        len(store.list_balance_snapshots(account_id="codex-deepseek")) == 1,
        "codex rows changed by hermes failure",
    )


def _test_task_boundary_snapshots(tmp: str) -> None:
    data_dir = os.path.join(tmp, "boundary")
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "100.00"), ("USD", "50.00")],
                [("CNY", "99.00"), ("USD", "49.50")],
            ]
        }
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    store = coord.store
    t0 = _fixed_time(8, 0)
    t1 = _fixed_time(8, 10)
    _start_task(store, "e-s-1", "task-snap", "codex-deepseek", t0)
    start_result = coord.on_task_start("task-snap", now=t0)
    _check(start_result["ok"], "task start coordinator failed")
    _check(
        len(start_result["decisions"]) == 1
        and start_result["decisions"][0]["reason"] == "task_start",
        "task start decision missing",
    )
    _end_task(store, "e-e-1", "task-snap", t1)
    end_result = coord.on_task_end("task-snap", now=t1)
    _check(end_result["ok"], "task end coordinator failed")
    settlement = end_result["settlement"]
    _check(settlement["settled"], "single task should settle")
    rows = store.list_balance_snapshots(account_id="codex-deepseek")
    _check(len(rows) == 4, "expected 4 snapshot rows (2 fetches x 2 currencies)")
    reasons = sorted({row["reason"] for row in rows})
    _check(reasons == ["task_end", "task_start"], "snapshot reasons mismatch")
    ids = [row["snapshot_id"] for row in rows]
    _check(len(set(ids)) == 4, "snapshot ids must be unique per currency")
    start_entries = {
        row["currency"]: row["total_balance"]
        for row in rows
        if row["reason"] == "task_start"
    }
    _check(
        abs(start_entries["CNY"] - 100.0) < 1e-9
        and abs(start_entries["USD"] - 50.0) < 1e-9,
        "multi-currency start snapshot mismatch",
    )
    costs = store.list_cost_results(task_id="task-snap")
    _check(len(costs) == 1, "expected one cost result")
    _check(costs[0]["method"] == "balance_delta_estimate", "cost method mismatch")
    _check(abs(costs[0]["amount"] - 1.0) < 1e-9, "cost amount mismatch")
    _check(abs(costs[0]["account_delta"] - 1.0) < 1e-9, "delta mismatch")
    _check(costs[0]["uncertain"] == 0, "single task delta must not be uncertain")
    _check(
        store.get_task("task-snap")["attribution_quality"] == "estimate",
        "attribution quality mismatch",
    )


def _test_idle_refresh(tmp: str) -> None:
    data_dir = os.path.join(tmp, "idle")
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "50.00")],
                [("CNY", "49.00")],
                [("CNY", "48.00")],
            ]
        }
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
        scheduler=BalanceScheduler(
            idle_refresh_seconds=Decimal("600"),
            cooldown_seconds=Decimal("5"),
        ),
    )
    store = coord.store
    t0 = _fixed_time(0)
    initial = coord.refresh_account("codex-deepseek", now=t0)
    _check(initial["ok"], "initial refresh failed")
    early = coord.idle_tick(now=t0 + _dt.timedelta(seconds=599))
    _check(early["decisions"] == [], "idle refresh fired too early")
    late = coord.idle_tick(now=t0 + _dt.timedelta(seconds=601))
    _check(
        len(late["decisions"]) == 1
        and late["decisions"][0]["reason"] == "idle_refresh",
        "idle refresh missing after 10 minutes",
    )
    _check(late["refreshes"]["codex-deepseek"]["ok"], "idle refresh failed")
    reasons = {
        row["reason"] for row in store.list_balance_snapshots(account_id="codex-deepseek")
    }
    _check("idle_refresh" in reasons, "idle refresh snapshot not recorded")
    # 运行中账户不触发空闲刷新。
    t1 = t0 + _dt.timedelta(seconds=700)
    _start_task(store, "e-idle-s", "task-idle", "codex-deepseek", t1)
    coord.on_task_start("task-idle", now=t1)
    later = coord.idle_tick(now=t1 + _dt.timedelta(seconds=700))
    _check(
        all(
            decision.account_id != "codex-deepseek"
            for decision in later["decisions"]
        ),
        "active account must not get idle refresh",
    )


def _test_orphan_reclaim(tmp: str) -> None:
    data_dir = os.path.join(tmp, "orphan")
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "pricing.json"), "w") as fh:
        json.dump(
            {
                "version": 1,
                "pricing": [
                    {
                        "provider": "deepseek",
                        "model": "deepseek-v4-flash",
                        "currency": "CNY",
                        "input_price_per_million": "1",
                        "output_price_per_million": "2",
                        "cached_input_price_per_million": "0.02",
                    }
                ],
            },
            fh,
        )
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "50.00")],
                [("CNY", "49.00")],
            ]
        }
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
        scheduler=BalanceScheduler(
            idle_refresh_seconds=Decimal("600"),
            cooldown_seconds=Decimal("5"),
        ),
    )
    store = coord.store
    t0 = _fixed_time(0)
    coord.refresh_account("codex-deepseek", now=t0)
    # 1) 已结束任务不受影响。
    _start_task(store, "e-orphan-ok", "task-ok", "codex-deepseek", t0)
    _end_task(store, "e-orphan-ok-end", "task-ok", t0 + _dt.timedelta(minutes=1))
    # 2) 新鲜 running 任务不受影响（默认 30 分钟宽限期）。
    _start_task(store, "e-orphan-fresh", "task-fresh", "codex-deepseek", t0)
    coord.on_task_start("task-fresh", now=t0)
    tick = coord.idle_tick(now=t0 + _dt.timedelta(minutes=5))
    _check(
        store.get_task("task-fresh")["status"] == "running",
        "fresh running task must survive idle_tick",
    )
    # 3) 无活动的 running 任务被回收为 orphaned 并结算（真实场景下
    #    进程强杀前往往已有部分请求，带 token 用量可出 token 估算核算）。
    _start_task(
        store, "e-orphan-stale", "task-stale", "codex-deepseek",
        t0 - _dt.timedelta(minutes=40),
        model="deepseek-v4-flash",
    )
    # updated_at 走真实时钟，测试需显式拨旧以模拟“长时间无活动”。
    store._in_write(
        lambda connection: connection.execute(
            "UPDATE tasks SET updated_at = ? WHERE task_id = ?",
            (_iso(t0 - _dt.timedelta(minutes=40)), "task-stale"),
        )
    )
    _add_request(
        store,
        "e-orphan-stale-req",
        "task-stale",
        started_at=t0 - _dt.timedelta(minutes=39),
        ended_at=t0 - _dt.timedelta(minutes=38),
        input_tokens=1000,
        output_tokens=200,
        cached_tokens=500,
    )
    coord.on_task_start("task-stale", now=t0 - _dt.timedelta(minutes=40))
    tick = coord.idle_tick(now=t0 + _dt.timedelta(minutes=10))
    _check(tick["ok"], "idle_tick failed")
    stale = store.get_task("task-stale")
    _check(
        stale["status"] == "ended" and stale["exit_status"] == "orphaned",
        "stale running task must be reclaimed as orphaned (got %s/%s)"
        % (stale["status"], stale["exit_status"]),
    )
    _check(
        stale["ended_at"] is not None and stale["ended_at"] != "",
        "orphan task must get an ended_at",
    )
    costs = store.list_cost_results(task_id="task-stale")
    _check(len(costs) == 1, "orphan task must settle a cost row")


def _test_failure_stale(tmp: str) -> None:
    data_dir = os.path.join(tmp, "stale")
    fake = _FakeBalanceProvider(
        balances={"codex-deepseek": [[("CNY", "42.00")]]}
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    store = coord.store
    t0 = _fixed_time(9, 0)
    ok = coord.refresh_account("codex-deepseek", now=t0)
    _check(ok["ok"], "first refresh should succeed")
    fake.fail_account("codex-deepseek", "network", "network_error")
    failed = coord.refresh_account("codex-deepseek", now=_fixed_time(9, 5))
    _check(not failed["ok"], "second refresh should fail")
    _check(failed["stale"] is True, "stale fallback flag missing")
    _check(
        failed["entries"] and abs(Decimal(failed["entries"][0]["balance"]) - Decimal("42.00")) == 0,
        "stale fallback balance mismatch",
    )
    rows = store.list_balance_snapshots(account_id="codex-deepseek")
    _check(len(rows) == 2, "expected success + failure rows")
    failure = [row for row in rows if row["ok"] == 0][0]
    _check(
        failure["total_balance"] is None
        and failure["failure_reason"] == "network:network_error",
        "failure row must only carry categorized reason",
    )
    latest = store.latest_ok_balance("codex-deepseek")
    _check(
        len(latest) == 1 and abs(latest[0]["total_balance"] - 42.0) < 1e-9,
        "last successful snapshot not retained",
    )
    view = coord.accounts_view()[0]
    _check(view["last_snapshot"]["ok"] is True, "view must show retained success")
    _check(view["last_snapshot"]["stale"] is True, "view must mark stale after failure")
    _check(
        view["last_failure"]["failure_reason"] == "network:network_error",
        "view last failure missing",
    )


def _test_four_level_costs(tmp: str) -> None:
    data_dir = os.path.join(tmp, "levels")
    pricing_path = os.path.join(data_dir, "pricing.json")
    os.makedirs(data_dir, exist_ok=True)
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
    pricing.save()
    accounts_path = os.path.join(data_dir, "accounts.json")
    _write_accounts(
        accounts_path,
        [
            AccountConfig.default_deepseek(),
            AccountConfig(
                account_id="no-snap",
                provider="deepseek",
                keychain_service="no-snap-svc",
                keychain_account="no-snap-user",
            ),
            AccountConfig(
                account_id="slow-snap",
                provider="deepseek",
                keychain_service="slow-snap-svc",
                keychain_account="slow-snap-user",
            ),
        ],
    )
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "100.00")],
                [("CNY", "99.97")],
                [("CNY", "99.97")],
                [("CNY", "99.90")],
                [("CNY", "99.90")],
                [("CNY", "99.80")],
                [("CNY", "99.80")],
                [("CNY", "99.80")],
                [("CNY", "99.80")],
                [("CNY", "100.00")],
            ],
            "slow-snap": [
                [("CNY", "100.00")],
            ]
        },
        failures={
            "no-snap": ("network", "network_error"),
            "slow-snap": ("network", "network_error"),
        },
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        accounts_path=accounts_path,
        pricing_path=pricing_path,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    store = coord.store
    t0 = _fixed_time(8, 0)
    t1 = _fixed_time(8, 10)
    t2 = _fixed_time(8, 20)
    t3 = _fixed_time(8, 30)
    t4 = _fixed_time(8, 40)
    t5 = _fixed_time(8, 50)
    t6 = _fixed_time(9, 0)
    t7 = _fixed_time(9, 10)
    t8 = _fixed_time(9, 20)
    t9 = _fixed_time(9, 30)

    _start_task(store, "e-exact-s", "task-exact", "codex-deepseek", t0, model="deepseek-chat")
    _add_request(
        store,
        "e-exact-r1",
        "task-exact",
        started_at=t0,
        ended_at=t1,
        upstream_cost=0.01,
        currency="CNY",
    )
    _add_request(
        store,
        "e-exact-r2",
        "task-exact",
        started_at=t0,
        ended_at=t1,
        upstream_cost=0.02,
        currency="CNY",
    )
    coord.on_task_start("task-exact", now=t0)
    _end_task(store, "e-exact-e", "task-exact", t1)
    exact_settlement = coord.on_task_end("task-exact", now=t1)["settlement"]
    _check(exact_settlement["settled"], "exact task should settle")

    _start_task(store, "e-token-s", "task-token", "codex-deepseek", t2, model="deepseek-chat")
    _add_request(
        store,
        "e-token-r",
        "task-token",
        started_at=t2,
        ended_at=t3,
        input_tokens=2000,
        output_tokens=100,
        cached_tokens=1000,
    )
    coord.on_task_start("task-token", now=t2)
    _end_task(store, "e-token-e", "task-token", t3)
    coord.on_task_end("task-token", now=t3)

    _start_task(store, "e-delta-s", "task-delta", "codex-deepseek", t4)
    coord.on_task_start("task-delta", now=t4)
    _end_task(store, "e-delta-e", "task-delta", t5)
    coord.on_task_end("task-delta", now=t5)

    # 零差值：结束余额与开始相同，余额差不可靠 -> 回退 Token。
    _start_task(
        store,
        "e-zero-s",
        "task-zero",
        "codex-deepseek",
        t6,
        model="deepseek-chat",
    )
    _add_request(
        store,
        "e-zero-r",
        "task-zero",
        started_at=t6,
        ended_at=t7,
        input_tokens=2000,
        output_tokens=100,
        cached_tokens=1000,
    )
    coord.on_task_start("task-zero", now=t6)
    _end_task(store, "e-zero-e", "task-zero", t7)
    zero_settlement = coord.on_task_end("task-zero", now=t7)
    _check(
        zero_settlement["settlement"]["settled"],
        "zero-delta task should settle",
    )

    # 充值/负差：结束余额高于开始 -> 回退 Token。
    _start_task(
        store,
        "e-recharge-s",
        "task-recharge",
        "codex-deepseek",
        t8,
        model="deepseek-chat",
    )
    _add_request(
        store,
        "e-recharge-r",
        "task-recharge",
        started_at=t8,
        ended_at=t9,
        input_tokens=2000,
        output_tokens=100,
        cached_tokens=1000,
    )
    coord.on_task_start("task-recharge", now=t8)
    _end_task(store, "e-recharge-e", "task-recharge", t9)
    recharge_settlement = coord.on_task_end("task-recharge", now=t9)
    _check(
        recharge_settlement["settlement"]["settled"],
        "recharge task should settle",
    )

    # 上游延迟：开始快照失败、结束快照成功，余额差缺失 -> 回退 Token。
    _start_task(
        store,
        "e-slow-s",
        "task-slow",
        "slow-snap",
        t6,
        model="deepseek-chat",
    )
    _add_request(
        store,
        "e-slow-r",
        "task-slow",
        started_at=t6,
        ended_at=t7,
        input_tokens=2000,
        output_tokens=100,
        cached_tokens=1000,
    )
    coord.on_task_start("task-slow", now=t6)
    fake._failures.pop("slow-snap", None)
    _end_task(store, "e-slow-e", "task-slow", t7)
    slow_settlement = coord.on_task_end("task-slow", now=t7)
    _check(
        slow_settlement["settlement"]["settled"],
        "slow-snapshot task should settle",
    )

    # 无 Token 且快照缺失 -> unavailable。
    _start_task(store, "e-none-s", "task-none", "no-snap", t6)
    coord.on_task_start("task-none", now=t6)
    _end_task(store, "e-none-e", "task-none", t7)
    coord.on_task_end("task-none", now=t7)

    # 有 Token 但缺本地价格 -> unavailable。
    _start_task(
        store,
        "e-noprice-s",
        "task-noprice",
        "no-snap",
        t8,
        model="unknown-model",
    )
    _add_request(
        store,
        "e-noprice-r",
        "task-noprice",
        started_at=t8,
        ended_at=t9,
        input_tokens=2000,
        output_tokens=100,
        cached_tokens=1000,
    )
    coord.on_task_start("task-noprice", now=t8)
    _end_task(store, "e-noprice-e", "task-noprice", t9)
    coord.on_task_end("task-noprice", now=t9)

    exact = store.list_cost_results(task_id="task-exact")[0]
    _check(exact["method"] == "upstream_exact", "upstream priority failed")
    _check(abs(exact["amount"] - 0.03) < 1e-9, "upstream amount mismatch")
    _check(exact["uncertain"] == 0, "exact must not be uncertain")
    _check(
        store.get_task("task-exact")["attribution_quality"] == "exact",
        "exact attribution mismatch",
    )

    expected_token = (
        Decimal(2000 - 1000) * Decimal("1.00")
        + Decimal(100) * Decimal("2.00")
        + Decimal(1000) * Decimal("0.10")
    ) / Decimal("1000000")

    token_delta = store.list_cost_results(task_id="task-token")[0]
    _check(
        token_delta["method"] == "token_local_estimate",
        "token estimate must beat balance delta",
    )
    _check(
        abs(token_delta["amount"] - float(expected_token)) < 1e-9,
        "token task must use the token estimate",
    )

    delta = store.list_cost_results(task_id="task-delta")[0]
    _check(delta["method"] == "balance_delta_estimate", "delta priority failed")
    _check(abs(delta["amount"] - 0.10) < 1e-9, "delta amount mismatch")
    _check(delta["uncertain"] == 0, "single delta must not be uncertain")

    for task_id in ("task-zero", "task-recharge", "task-slow"):
        row = store.list_cost_results(task_id=task_id)[0]
        _check(
            row["method"] == "token_local_estimate",
            "%s must fall back to token estimate" % task_id,
        )
        _check(
            abs(Decimal(str(row["amount"])) - expected_token) < Decimal("1e-9"),
            "%s token amount mismatch" % task_id,
        )
        _check(row["uncertain"] == 0, "%s token estimate must not be uncertain" % task_id)
        _check(
            store.get_task(task_id)["attribution_quality"] == "estimate",
            "%s token attribution mismatch" % task_id,
        )

    none = store.list_cost_results(task_id="task-none")[0]
    _check(none["method"] == "unavailable", "unavailable fallback failed")
    _check(none["amount"] is None, "unavailable must have no amount")
    _check(none["uncertain"] == 1, "unavailable must be uncertain")

    no_price = store.list_cost_results(task_id="task-noprice")[0]
    _check(
        no_price["method"] == "unavailable" and no_price["amount"] is None,
        "missing local price must stay unavailable",
    )


def _test_overlap_allocation(tmp: str) -> None:
    data_dir = os.path.join(tmp, "overlap")
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "10.00")],
                [("CNY", "9.20")],
                [("CNY", "8.00")],
                [("CNY", "8.00")],
                [("CNY", "7.00")],
            ]
        }
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    store = coord.store
    t0 = _fixed_time(8, 0)
    t_b_start = t0 + _dt.timedelta(seconds=2)
    t_b_end = _fixed_time(8, 8)
    t_a_end = _fixed_time(8, 10)
    t_c_start = _fixed_time(8, 20)
    t_c_end = _fixed_time(8, 30)

    _start_task(store, "e-a-s", "task-a", "codex-deepseek", t0)
    _start_task(store, "e-b-s", "task-b", "codex-deepseek", t_b_start)
    _start_task(store, "e-c-s", "task-c", "codex-deepseek", t_c_start)
    coord.on_task_start("task-a", now=t0)
    start_b = coord.on_task_start("task-b", now=t_b_start)
    _check(start_b["decisions"] == [], "overlap start must be cooldown-suppressed")
    _end_task(store, "e-b-e", "task-b", t_b_end)
    end_b = coord.on_task_end("task-b", now=t_b_end)
    _check(
        not end_b["settlement"]["settled"]
        and end_b["settlement"]["reason"] == "group_running",
        "overlap group must wait for running member",
    )
    _end_task(store, "e-a-e", "task-a", t_a_end)
    end_a = coord.on_task_end("task-a", now=t_a_end)
    _check(end_a["settlement"]["settled"], "overlap group should settle after last end")
    start_c = coord.on_task_start("task-c", now=t_c_start)
    _check(
        len(start_c["decisions"]) == 1
        and start_c["decisions"][0]["reason"] == "task_start",
        "non-overlap task start decision missing",
    )
    _end_task(store, "e-c-e", "task-c", t_c_end)
    coord.on_task_end("task-c", now=t_c_end)

    cost_a = store.list_cost_results(task_id="task-a")[0]
    cost_b = store.list_cost_results(task_id="task-b")[0]
    _check(cost_a["method"] == "balance_delta_estimate", "A method mismatch")
    _check(cost_b["method"] == "balance_delta_estimate", "B method mismatch")
    # A: 8:00-8:10 = 600s；B: 8:00:02-8:08 = 478s；组总变化 2.00。
    expected_a = (Decimal("2.00") * Decimal(600) / Decimal(1078)).quantize(
        Decimal("0.000001")
    )
    expected_b = (Decimal("2.00") * Decimal(478) / Decimal(1078)).quantize(
        Decimal("0.000001")
    )
    _check(
        abs(Decimal(str(cost_a["amount"])) - expected_a) < Decimal("1e-6"),
        "A share mismatch",
    )
    _check(
        abs(Decimal(str(cost_b["amount"])) - expected_b) < Decimal("1e-6"),
        "B share mismatch",
    )
    _check(cost_a["uncertain"] == 1 and cost_b["uncertain"] == 1, "allocations must be uncertain")
    _check(
        abs(cost_a["account_delta"] - 2.0) < 1e-9
        and abs(cost_b["account_delta"] - 2.0) < 1e-9,
        "group delta must be total for every member",
    )
    _check(
        store.get_task("task-a")["attribution_quality"] == "uncertain"
        and store.get_task("task-b")["attribution_quality"] == "uncertain",
        "overlap attribution must be uncertain",
    )
    cost_c = store.list_cost_results(task_id="task-c")[0]
    _check(cost_c["method"] == "balance_delta_estimate", "C method mismatch")
    _check(abs(cost_c["amount"] - 1.0) < 1e-9, "C share mismatch")
    _check(cost_c["uncertain"] == 0, "C singleton must not be uncertain")
    _check(
        len(store.list_balance_snapshots(account_id="codex-deepseek")) == 5,
        "snapshot count mismatch",
    )


def _test_cross_account_no_mix(tmp: str) -> None:
    accounts_path = os.path.join(tmp, "cross", "accounts.json")
    store = UnifiedStore(os.path.join(tmp, "cross", "monitor.sqlite3"), sweep_on_open=False)
    _write_accounts(
        accounts_path,
        [
            AccountConfig.default_deepseek(),
            AccountConfig(
                account_id="second-account",
                provider="deepseek",
                keychain_service="second-svc",
                keychain_account="second-user",
            ),
        ],
    )
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [[("CNY", "10.00")], [("CNY", "9.00")]],
            "second-account": [[("CNY", "20.00")], [("CNY", "18.00")]],
        }
    )
    coord = AccountingCoordinator(
        store=store,
        accounts_path=accounts_path,
        pricing_path=os.path.join(tmp, "cross", "pricing.json"),
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    t0 = _fixed_time(8, 0)
    t1 = _fixed_time(8, 10)
    _start_task(store, "e-a1-s", "task-a1", "codex-deepseek", t0)
    _start_task(store, "e-b1-s", "task-b1", "second-account", t0)
    coord.on_task_start("task-a1", now=t0)
    coord.on_task_start("task-b1", now=t0)
    _end_task(store, "e-a1-e", "task-a1", t1)
    _end_task(store, "e-b1-e", "task-b1", t1)
    coord.on_task_end("task-a1", now=t1)
    coord.on_task_end("task-b1", now=t1)

    settlement_a = store.list_cost_results(task_id="task-a1")
    settlement_b = store.list_cost_results(task_id="task-b1")
    _check(len(settlement_a) == 1 and len(settlement_b) == 1, "settlement count mismatch")
    _check(abs(settlement_a[0]["amount"] - 1.0) < 1e-9, "account1 amount mismatch")
    _check(abs(settlement_b[0]["amount"] - 2.0) < 1e-9, "account2 amount mismatch")
    _check(
        settlement_a[0]["task_id"] == "task-a1"
        and settlement_b[0]["task_id"] == "task-b1",
        "cross-account results mixed",
    )
    _check(
        len(store.list_cost_results(task_id="task-a1")) == 1
        and len(store.list_cost_results(task_id="task-b1")) == 1,
        "cross-account cost rows leaked",
    )


def _shared_pool_accounts():
    return [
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


def _make_pool_coordinator(
    tmp: str,
    name: str,
    provider,
    accounts=None,
    secret: str = "sk-b2-pool-secret-9f3c2a71",
):
    data_dir = os.path.join(tmp, name)
    accounts_path = os.path.join(data_dir, "accounts.json")
    store = UnifiedStore(
        os.path.join(data_dir, "monitor.sqlite3"), sweep_on_open=False
    )
    _write_accounts(
        accounts_path,
        accounts if accounts is not None else _shared_pool_accounts(),
    )
    coord = AccountingCoordinator(
        store=store,
        accounts_path=accounts_path,
        pricing_path=os.path.join(data_dir, "pricing.json"),
        keychain=_FakeKeychainReader(secret),
        balance_service=BalanceService(providers={"deepseek": provider}),
    )
    return coord, store, data_dir


def _test_shared_pool_single_refresh(tmp: str) -> None:
    secret = "sk-b2-pool-secret-9f3c2a71"
    provider = _FakeBalanceProvider(
        balances={"codex-deepseek": [[("CNY", "88.00")], [("CNY", "87.00")]]}
    )
    coord, store, _data_dir = _make_pool_coordinator(
        tmp, "pool-single", provider, secret=secret
    )
    t0 = _fixed_time(8, 0)
    first = coord.refresh_account("codex-deepseek", now=t0)
    second = coord.refresh_account("hermes-deepseek", now=t0)
    _check(first["ok"] and second["ok"], "pool member refresh failed")
    _check(first["pool_id"] == "deepseek-main", "pool id missing on reply")
    _check(
        second["account_id"] == "hermes-deepseek",
        "member account id lost in reply",
    )
    _check(
        provider.calls == [("codex-deepseek", t0)],
        "pool must be queried exactly once for both members",
    )
    codex_rows = store.list_balance_snapshots(account_id="codex-deepseek")
    hermes_rows = store.list_balance_snapshots(account_id="hermes-deepseek")
    _check(
        len(codex_rows) == 1 and len(hermes_rows) == 1,
        "each member should have one snapshot row",
    )
    _check(
        codex_rows[0]["balance_pool_id"] == "deepseek-main"
        and hermes_rows[0]["balance_pool_id"] == "deepseek-main",
        "snapshot rows lost pool id",
    )
    _check(
        store.latest_ok_balance_pool("deepseek-main")[0]["total_balance"] == 88.0,
        "pool dedup failed",
    )
    pools = coord.balance_pools_view()
    _check(len(pools) == 1, "expected exactly one pool card")
    _check(
        pools[0]["display_name"] == "DeepSeek 共享余额",
        "pool card display name mismatch",
    )
    _check(
        "codex-deepseek" in pools[0]["description"]
        and "hermes-deepseek" in pools[0]["description"],
        "pool card must mention both member accounts",
    )
    _check(
        pools[0]["last_snapshot"]["entries"][0]["currency"] == "CNY",
        "pool card snapshot missing",
    )
    accounts = coord.accounts_view()
    _check(
        all(
            account.get("balance_pool_id") == "deepseek-main"
            for account in accounts
        ),
        "accounts view lost pool membership",
    )
    serialized = json.dumps(
        {"pools": pools, "accounts": accounts}, ensure_ascii=False
    )
    _check(secret not in serialized, "secret leaked into pool/account views")
    _db_scan(store, (secret,))

    # 旧配置兼容：无 balance_pool_id 时不产生任何池卡。
    old_coord, _old_store, _old_dir = _make_pool_coordinator(
        tmp,
        "pool-old-config",
        _FakeBalanceProvider(
            balances={"codex-deepseek": [[("CNY", "1.00")]]}
        ),
        accounts=[
            AccountConfig.default_deepseek(),
            AccountConfig(
                account_id="hermes-deepseek",
                provider="deepseek",
                keychain_service="codex-deepseek-api",
                keychain_account="deepseek",
            ),
        ],
    )
    _check(old_coord.balance_pools_view() == [], "old config created pool cards")


def _test_shared_pool_cross_source_allocation(tmp: str) -> None:
    provider = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "100.00")],
                [("CNY", "95.00")],
                [("CNY", "94.00")],
            ]
        }
    )
    coord, store, _data_dir = _make_pool_coordinator(
        tmp, "pool-allocation", provider
    )
    t0 = _fixed_time(8, 0)
    t_hermes_start = t0 + _dt.timedelta(seconds=2)
    t_hermes_end = _fixed_time(8, 15)
    t_codex_end = _fixed_time(8, 20)
    _start_task(store, "e-c-s", "task-codex", "codex-deepseek", t0)
    _start_task(store, "e-h-s", "task-hermes", "hermes-deepseek", t_hermes_start)
    coord.on_task_start("task-codex", now=t0)
    coord.on_task_start("task-hermes", now=t_hermes_start)
    _end_task(store, "e-h-e", "task-hermes", t_hermes_end)
    hermes_end = coord.on_task_end("task-hermes", now=t_hermes_end)
    _check(
        not hermes_end["settlement"]["settled"]
        and hermes_end["settlement"]["reason"] == "group_running",
        "running codex member must block hermes settlement",
    )
    _end_task(store, "e-c-e", "task-codex", t_codex_end)
    codex_end = coord.on_task_end("task-codex", now=t_codex_end)
    _check(codex_end["settlement"]["settled"], "pool group did not settle")
    _check(
        provider.calls == [
            ("codex-deepseek", t0),
            ("codex-deepseek", t_hermes_end),
            ("codex-deepseek", t_codex_end),
        ],
        "pool boundary snapshots must be fetched once per boundary event",
    )
    costs = store.list_cost_results()
    _check(len(costs) == 2, "expected one cost per pool task")
    by_task = {row["task_id"]: row for row in costs}
    total = by_task["task-codex"]["amount"] + by_task["task-hermes"]["amount"]
    _check(abs(total - 6.0) < 1e-9, "pool cost shares must sum to one delta")
    _check(
        by_task["task-codex"]["uncertain"] == 1
        and by_task["task-hermes"]["uncertain"] == 1,
        "pool overlap allocation must be uncertain",
    )
    _check(
        by_task["task-codex"]["account_delta"] == 6.0
        and by_task["task-hermes"]["account_delta"] == 6.0,
        "each task must carry the same pool delta (no double counting)",
    )
    tasks = store.list_tasks()
    task_accounts = {task["task_id"]: task["account_id"] for task in tasks}
    _check(
        task_accounts["task-codex"] == "codex-deepseek"
        and task_accounts["task-hermes"] == "hermes-deepseek",
        "task rows must keep their own accounts",
    )


def _test_shared_pool_different_pools_isolated(tmp: str) -> None:
    provider = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [[("CNY", "100.00")], [("CNY", "99.00")]],
            "other-account": [[("CNY", "200.00")], [("CNY", "198.00")]],
        }
    )
    accounts = _shared_pool_accounts() + [
        AccountConfig(
            account_id="other-account",
            balance_pool_id="other-pool",
            provider="deepseek",
            keychain_service="other-balance",
            keychain_account="other-main",
            currency="CNY",
        ),
        AccountConfig(
            account_id="other-b",
            balance_pool_id="other-pool",
            provider="deepseek",
            keychain_service="other-balance",
            keychain_account="other-main",
            currency="CNY",
        ),
    ]
    coord, store, _data_dir = _make_pool_coordinator(
        tmp, "pool-isolation", provider, accounts=accounts
    )
    t0 = _fixed_time(9, 0)
    t1 = _fixed_time(9, 10)
    _start_task(store, "e-a-s", "task-a", "codex-deepseek", t0)
    _start_task(store, "e-b-s", "task-b", "other-account", t0)
    coord.on_task_start("task-a", now=t0)
    coord.on_task_start("task-b", now=t0)
    _end_task(store, "e-a-e", "task-a", t1)
    _end_task(store, "e-b-e", "task-b", t1)
    coord.on_task_end("task-a", now=t1)
    coord.on_task_end("task-b", now=t1)
    costs = {row["task_id"]: row for row in store.list_cost_results()}
    _check(abs(costs["task-a"]["amount"] - 1.0) < 1e-9, "pool A delta wrong")
    _check(abs(costs["task-b"]["amount"] - 2.0) < 1e-9, "pool B delta wrong")
    _check(
        costs["task-a"]["uncertain"] == 0
        and costs["task-b"]["uncertain"] == 0,
        "different pools must not be joined into one allocation",
    )
    _check(
        {row["pool_id"] for row in coord.balance_pools_view()} == {
            "deepseek-main",
            "other-pool",
        },
        "pool card isolation mismatch",
    )


def _test_shared_pool_restart_recovery(tmp: str) -> None:
    data_dir = os.path.join(tmp, "pool-restart")
    accounts_path = os.path.join(data_dir, "accounts.json")
    _write_accounts(accounts_path, _shared_pool_accounts())
    db_path = os.path.join(data_dir, "monitor.sqlite3")

    store1 = UnifiedStore(db_path, sweep_on_open=False)
    provider1 = _FakeBalanceProvider(
        balances={"codex-deepseek": [[("CNY", "100.00")]]}
    )
    coord1 = AccountingCoordinator(
        store=store1,
        accounts_path=accounts_path,
        pricing_path=os.path.join(data_dir, "pricing.json"),
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": provider1}),
    )
    t0 = _fixed_time(10, 0)
    _start_task(store1, "e-r-s", "task-restart", "codex-deepseek", t0)
    coord1.on_task_start("task-restart", now=t0)
    _check(provider1.calls == [("codex-deepseek", t0)], "restart start fetch failed")

    # 模拟重启：同一 SQLite 打开新的协调器，运行中任务必须保留。
    store2 = UnifiedStore(db_path, sweep_on_open=True)
    provider2 = _FakeBalanceProvider(
        balances={"codex-deepseek": [[("CNY", "95.00")]]}
    )
    coord2 = AccountingCoordinator(
        store=store2,
        accounts_path=accounts_path,
        pricing_path=os.path.join(data_dir, "pricing.json"),
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": provider2}),
    )
    running = store2.list_tasks(status="running")
    _check(
        len(running) == 1 and running[0]["task_id"] == "task-restart",
        "running task lost across restart",
    )
    pools = coord2.balance_pools_view()
    _check(
        pools[0]["last_snapshot"]["ok"] is True,
        "pool history not recovered from SQLite after restart",
    )
    t1 = _fixed_time(10, 10)
    _end_task(store2, "e-r-e", "task-restart", t1)
    end = coord2.on_task_end("task-restart", now=t1)
    _check(end["settlement"]["settled"], "restarted coordinator did not settle")
    cost = store2.list_cost_results(task_id="task-restart")[0]
    _check(abs(cost["amount"] - 5.0) < 1e-9, "restart recovery delta wrong")

    # 跨重启 stale 回退：查询失败时余额卡仍显示最后成功快照。
    provider3 = _FakeBalanceProvider(
        failures={"codex-deepseek": ("network", "fake_network_failure")}
    )
    store3 = UnifiedStore(db_path, sweep_on_open=False)
    coord3 = AccountingCoordinator(
        store=store3,
        accounts_path=accounts_path,
        pricing_path=os.path.join(data_dir, "pricing.json"),
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": provider3}),
    )
    failed = coord3.refresh_pool("deepseek-main", now=t1 + _dt.timedelta(seconds=60))
    _check(not failed["ok"] and failed["stale"], "restart stale fallback missing")
    _check(
        failed["entries"][0]["currency"] == "CNY",
        "stale fallback entries missing",
    )
    recovered = coord3.balance_pools_view()[0]
    _check(
        recovered["last_snapshot"]["ok"] is True
        and recovered["last_snapshot"]["stale"] is True,
        "pool card must keep retained success after failure",
    )


def _test_shared_pool_idle_refresh(tmp: str) -> None:
    provider = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "100.00")],
                [("CNY", "99.00")],
                [("CNY", "98.00")],
            ]
        }
    )
    coord, store, _data_dir = _make_pool_coordinator(
        tmp, "pool-idle", provider
    )
    t0 = _fixed_time(11, 0)
    tick = coord.idle_tick(now=t0)
    _check(
        list(tick["refreshes"].keys()) == ["deepseek-main"],
        "idle refresh must be decided per pool, not per member account",
    )
    _check(provider.calls == [("codex-deepseek", t0)], "pool idle fetched twice")
    rows = store.list_balance_snapshots()
    _check(
        len(rows) == 2
        and all(row["balance_pool_id"] == "deepseek-main" for row in rows),
        "pool idle snapshot rows missing for members",
    )

    # 池内任一成员有运行任务时，整个池不触发空闲刷新。
    _start_task(store, "e-i-s", "task-idle", "hermes-deepseek", t0)
    coord.on_task_start("task-idle", now=t0 + _dt.timedelta(seconds=1))
    early = coord.idle_tick(now=t0 + _dt.timedelta(minutes=9))
    _check(early["decisions"] == [], "active pool must not idle-refresh")
    _end_task(store, "e-i-e", "task-idle", t0 + _dt.timedelta(minutes=10))
    coord.on_task_end("task-idle", now=t0 + _dt.timedelta(minutes=10))
    late = coord.idle_tick(now=t0 + _dt.timedelta(minutes=20))
    _check(
        list(late["refreshes"].keys()) == ["deepseek-main"],
        "pool idle refresh missing after all members idle",
    )


def _test_shared_pool_illegal_members(tmp: str) -> None:
    data_dir = os.path.join(tmp, "pool-illegal")
    accounts_path = os.path.join(data_dir, "accounts.json")
    os.makedirs(data_dir, exist_ok=True)
    # 直接写原始 JSON，绕过注册表写入校验，专门验证启动加载时拒绝。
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
    try:
        AccountingCoordinator(
            data_dir=data_dir,
            accounts_path=accounts_path,
            keychain=_FakeKeychainReader(),
            balance_service=BalanceService(
                providers={"deepseek": _FakeBalanceProvider()}
            ),
        )
    except ValueError as exc:
        message = str(exc)
        _check("deepseek-main" in message, "pool rejection must name the pool")
        _check("keychain_service" in message, "rejection must explain the conflict")
    else:
        raise AssertionError("illegal pool members must be rejected at startup")


def _test_idempotent_replay(tmp: str) -> None:
    data_dir = os.path.join(tmp, "replay")
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "5.00")],
                [("CNY", "4.00")],
                [("CNY", "4.00")],
                [("CNY", "4.00")],
                [("CNY", "4.00")],
            ]
        }
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    store = coord.store
    t0 = _fixed_time(8, 0)
    t1 = _fixed_time(8, 10)
    _start_task(store, "e-r-s", "task-replay", "codex-deepseek", t0)
    coord.on_task_start("task-replay", now=t0)
    _end_task(store, "e-r-e", "task-replay", t1)
    coord.on_task_end("task-replay", now=t1)
    snapshot_count = len(store.list_balance_snapshots(account_id="codex-deepseek"))
    cost_count = len(store.list_cost_results(task_id="task-replay"))
    _check(snapshot_count == 2, "initial snapshot count mismatch")
    _check(cost_count == 1, "initial cost count mismatch")

    # 同边界重放：调度冷却 + snapshot_id 幂等，绝不新增行。
    coord.on_task_start("task-replay", now=t0)
    coord.on_task_end("task-replay", now=t1)
    _check(
        len(store.list_balance_snapshots(account_id="codex-deepseek")) == snapshot_count,
        "replayed boundaries created snapshots",
    )
    _check(
        len(store.list_cost_results(task_id="task-replay")) == cost_count,
        "replayed boundaries created cost rows",
    )

    # 直接 refresh 同一时间/原因：INSERT OR IGNORE 幂等。
    coord.refresh_account(
        "codex-deepseek",
        now=t0,
        reason="task_start",
        task_group_id="task-replay",
    )
    coord.refresh_account(
        "codex-deepseek",
        now=t0,
        reason="task_start",
        task_group_id="task-replay",
    )
    _check(
        len(store.list_balance_snapshots(account_id="codex-deepseek")) == snapshot_count,
        "duplicate snapshot_id not ignored",
    )

    # 冷却后重放结束边界：结算重跑但 cost_results 保持单行同值。
    replay_now = t1 + _dt.timedelta(seconds=600)
    replay = coord.on_task_end("task-replay", now=replay_now)
    _check(replay["settlement"]["settled"], "replay settlement failed")
    _check(
        len(store.list_cost_results(task_id="task-replay")) == 1,
        "replay settlement duplicated cost rows",
    )
    cost = store.list_cost_results(task_id="task-replay")[0]
    _check(abs(cost["amount"] - 1.0) < 1e-9, "replay changed cost amount")


def _test_running_protection(tmp: str) -> None:
    data_dir = os.path.join(tmp, "protect")
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "10.00")],
                [("CNY", "9.00")],
                [("CNY", "8.00")],
            ]
        }
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    store = coord.store
    t0 = _fixed_time(8, 0)
    t_r_start = t0 + _dt.timedelta(seconds=1)
    t_e_end = _fixed_time(8, 2)
    t_r_end = _fixed_time(8, 4)
    _start_task(store, "e-e-s", "task-e", "codex-deepseek", t0)
    _start_task(store, "e-r-s", "task-r", "codex-deepseek", t_r_start)
    coord.on_task_start("task-e", now=t0)
    coord.on_task_start("task-r", now=t_r_start)
    _end_task(store, "e-e-e", "task-e", t_e_end)
    end_e = coord.on_task_end("task-e", now=t_e_end)
    _check(
        not end_e["settlement"]["settled"]
        and end_e["settlement"]["reason"] == "group_running",
        "running member must block settlement",
    )
    _check(store.list_cost_results() == [], "running group must not settle")
    _check(
        store.get_task("task-e")["attribution_quality"] is None,
        "running group must not set attribution",
    )
    try:
        store.record_cost_result("task-r", "unavailable", uncertain=True)
        raise AssertionError("record_cost_result must refuse running tasks")
    except ValueError:
        pass
    try:
        store.update_task_attribution_quality("task-r", "uncertain")
        raise AssertionError("attribution update must refuse running tasks")
    except ValueError:
        pass
    _end_task(store, "e-r-e", "task-r", t_r_end)
    end_r = coord.on_task_end("task-r", now=t_r_end)
    _check(end_r["settlement"]["settled"], "group should settle after running task ends")
    _check(len(store.list_cost_results()) == 2, "group cost rows missing")
    _check(
        store.get_task("task-e")["attribution_quality"] == "uncertain"
        and store.get_task("task-r")["attribution_quality"] == "uncertain",
        "overlap attribution must be uncertain",
    )


def _test_no_secrets_on_disk(tmp: str) -> None:
    data_dir = os.path.join(tmp, "privacy")
    secret = "sk-b2-super-secret-77ab"
    fake = _FakeBalanceProvider(
        balances={"codex-deepseek": [[("CNY", "6.00")], [("CNY", "5.00")]]}
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(secret),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    store = coord.store
    t0 = _fixed_time(10, 0)
    t1 = _fixed_time(10, 10)
    coord.refresh_account("codex-deepseek", now=t0)
    _start_task(store, "e-p-s", "task-privacy", "codex-deepseek", t0)
    coord.on_task_start("task-privacy", now=t0)
    _end_task(store, "e-p-e", "task-privacy", t1)
    coord.on_task_end("task-privacy", now=t1)
    forbidden = (
        secret,
        "Bearer",
        "Authorization",
        "granted_balance",
        "topped_up_balance",
        "trace_id",
        "prompt",
        "response",
    )
    _db_scan(store, forbidden)
    for relative in ("accounts.json", "pricing.json"):
        path = os.path.join(data_dir, relative)
        if os.path.exists(path):
            raw = open(path, "r", encoding="utf-8").read()
            for token in forbidden:
                _check(token not in raw, "%s leaked into %s" % (token, relative))


def _test_cross_restart_stale_fallback(tmp: str) -> None:
    """协调器重启后（内存 ledger 为空）失败刷新仍从 SQLite 返回 stale 回退。"""
    data_dir = os.path.join(tmp, "restart-stale")
    fake_ok = _FakeBalanceProvider(
        balances={"codex-deepseek": [[("CNY", "77.00"), ("USD", "33.00")]]}
    )
    coord1 = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake_ok}),
    )
    t0 = _fixed_time(9, 0)
    ok = coord1.refresh_account("codex-deepseek", now=t0)
    _check(ok["ok"], "first refresh should succeed")

    fake_fail = _FakeBalanceProvider(
        failures={"codex-deepseek": ("network", "network_error")}
    )
    coord2 = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake_fail}),
    )
    _check(
        coord2.balance_service.ledger.latest_success("codex-deepseek") is None,
        "restarted coordinator must start with empty in-memory ledger",
    )
    failed = coord2.refresh_account("codex-deepseek", now=_fixed_time(9, 5))
    _check(not failed["ok"], "restart refresh should fail")
    _check(failed["stale"] is True, "restart stale fallback flag missing")
    entries = {
        entry["currency"]: Decimal(entry["balance"])
        for entry in failed["entries"]
    }
    _check(
        abs(entries["CNY"] - Decimal("77.00")) == 0
        and abs(entries["USD"] - Decimal("33.00")) == 0,
        "restart stale fallback balances mismatch",
    )
    rows = coord2.store.list_balance_snapshots(account_id="codex-deepseek")
    _check(len(rows) == 3, "expected success rows + failure row after restart")
    failure = [row for row in rows if row["ok"] == 0]
    _check(
        len(failure) == 1
        and failure[0]["failure_reason"] == "network:network_error",
        "restart failure row must carry categorized reason",
    )
    view = coord2.accounts_view()[0]
    _check(
        view["last_snapshot"]["ok"] is True
        and view["last_snapshot"]["stale"] is True,
        "view must mark stale from SQLite after restart",
    )


def _test_provider_exception_stale_fallback(tmp: str) -> None:
    """Provider 抛异常时同样持久化失败分类并从 SQLite 返回 stale 回退。"""
    data_dir = os.path.join(tmp, "exception-stale")
    fake_ok = _FakeBalanceProvider(
        balances={"codex-deepseek": [[("CNY", "66.00")]]}
    )
    coord1 = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake_ok}),
    )
    _check(
        coord1.refresh_account("codex-deepseek", now=_fixed_time(9, 0))["ok"],
        "first refresh should succeed",
    )
    raising = _FakeBalanceProvider(
        raises={"codex-deepseek": RuntimeError("provider boom")}
    )
    coord2 = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": raising}),
    )
    _check(
        coord2.balance_service.ledger.latest_success("codex-deepseek") is None,
        "restarted coordinator must start with empty in-memory ledger",
    )
    failed = coord2.refresh_account("codex-deepseek", now=_fixed_time(9, 5))
    _check(not failed["ok"], "raising refresh should fail")
    _check(failed["stale"] is True, "exception stale fallback flag missing")
    _check(
        failed["error_category"] == "unknown"
        and failed["reason"] == "refresh_error:RuntimeError",
        "exception must be reduced to classified type",
    )
    _check(
        failed["entries"]
        and abs(Decimal(failed["entries"][0]["balance"]) - Decimal("66.00")) == 0,
        "exception stale fallback balance mismatch",
    )
    _check("boom" not in json.dumps(failed), "exception message must not leak")
    rows = coord2.store.list_balance_snapshots(account_id="codex-deepseek")
    _check(len(rows) == 2, "expected success + classified failure rows")
    failure = [row for row in rows if row["ok"] == 0][0]
    _check(
        failure["failure_reason"] == "unknown:refresh_error:RuntimeError",
        "exception failure row mismatch",
    )
    _db_scan(coord2.store, ("boom",))


def _test_task_group_id_snapshots(tmp: str) -> None:
    """同账户重叠连通组边界快照共用稳定 task_group_id，组间互不干扰。"""
    data_dir = os.path.join(tmp, "group-id")
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "10.00")],  # A start
                [("CNY", "9.80")],   # B end（同组 A）
                [("CNY", "9.50")],   # A end
                [("CNY", "9.50")],   # C start
                [("CNY", "9.00")],   # C end
                [("CNY", "8.80")],   # A start 重放
            ]
        }
    )
    coord = AccountingCoordinator(
        data_dir=data_dir,
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    store = coord.store
    t0 = _fixed_time(8, 0)
    t_b_start = t0 + _dt.timedelta(seconds=2)
    t_b_end = _fixed_time(8, 8)
    t_a_end = _fixed_time(8, 10)
    t_c_start = _fixed_time(8, 20)
    t_c_end = _fixed_time(8, 30)

    _start_task(store, "e-g-a-s", "task-a", "codex-deepseek", t0)
    _start_task(store, "e-g-b-s", "task-b", "codex-deepseek", t_b_start)
    _start_task(store, "e-g-c-s", "task-c", "codex-deepseek", t_c_start)
    _check(
        coord._group_id_for_task("codex-deepseek", "task-a") == "task-a",
        "group leader mismatch",
    )
    _check(
        coord._group_id_for_task("codex-deepseek", "task-b") == "task-a",
        "overlap member must share earliest-started group id",
    )
    start_a = coord.on_task_start("task-a", now=t0)
    _check(start_a["ok"], "A start failed")
    start_b = coord.on_task_start("task-b", now=t_b_start)
    _check(start_b["decisions"] == [], "overlap start must be suppressed")
    _end_task(store, "e-g-b-e", "task-b", t_b_end)
    coord.on_task_end("task-b", now=t_b_end)
    _end_task(store, "e-g-a-e", "task-a", t_a_end)
    coord.on_task_end("task-a", now=t_a_end)
    _check(
        coord._group_id_for_task("codex-deepseek", "task-c") == "task-c",
        "non-overlap group leader mismatch",
    )
    coord.on_task_start("task-c", now=t_c_start)
    _end_task(store, "e-g-c-e", "task-c", t_c_end)
    coord.on_task_end("task-c", now=t_c_end)

    rows = store.list_balance_snapshots(account_id="codex-deepseek")
    _check(len(rows) == 5, "expected 5 boundary snapshot rows")
    _check(
        all(row["task_group_id"] for row in rows),
        "boundary snapshots must carry task_group_id",
    )
    group_by_time = {row["fetched_at"]: row["task_group_id"] for row in rows}
    _check(group_by_time[_fmt_dt(t0)] == "task-a", "A start group mismatch")
    _check(group_by_time[_fmt_dt(t_b_end)] == "task-a", "B end group mismatch")
    _check(group_by_time[_fmt_dt(t_a_end)] == "task-a", "A end group mismatch")
    _check(group_by_time[_fmt_dt(t_c_start)] == "task-c", "C start group mismatch")
    _check(group_by_time[_fmt_dt(t_c_end)] == "task-c", "C end group mismatch")

    # 同组同时间/原因重放：snapshot_id 幂等，绝不新增行。
    replay = coord.refresh_account(
        "codex-deepseek", now=t0, reason="task_start", task_group_id="task-a"
    )
    _check(replay["ok"], "grouped replay refresh should succeed")
    _check(replay["recorded"]["ignored"] == 1, "grouped replay must be ignored")
    _check(
        len(store.list_balance_snapshots(account_id="codex-deepseek")) == 5,
        "grouped replay created snapshot rows",
    )


def _test_cross_account_task_group_id(tmp: str) -> None:
    """跨账户不共享组 ID；不同组同时间/原因 snapshot_id 不碰撞；manual 为空。"""
    accounts_path = os.path.join(tmp, "cross-group", "accounts.json")
    store = UnifiedStore(
        os.path.join(tmp, "cross-group", "monitor.sqlite3"),
        sweep_on_open=False,
    )
    _write_accounts(
        accounts_path,
        [
            AccountConfig.default_deepseek(),
            AccountConfig(
                account_id="second-account",
                provider="deepseek",
                keychain_service="second-svc",
                keychain_account="second-user",
            ),
        ],
    )
    fake = _FakeBalanceProvider(
        balances={
            "codex-deepseek": [
                [("CNY", "10.00")],
                [("CNY", "9.00")],
                [("CNY", "8.00")],
                [("CNY", "7.00")],
                [("CNY", "6.00")],
                [("CNY", "5.00")],
            ],
            "second-account": [
                [("CNY", "20.00")],
                [("CNY", "18.00")],
                [("CNY", "17.00")],
            ],
        }
    )
    coord = AccountingCoordinator(
        store=store,
        accounts_path=accounts_path,
        pricing_path=os.path.join(tmp, "cross-group", "pricing.json"),
        keychain=_FakeKeychainReader(),
        balance_service=BalanceService(providers={"deepseek": fake}),
    )
    t0 = _fixed_time(8, 0)
    t1 = _fixed_time(8, 10)
    _start_task(store, "e-g-a1-s", "task-a1", "codex-deepseek", t0)
    _start_task(store, "e-g-b1-s", "task-b1", "second-account", t0)
    coord.on_task_start("task-a1", now=t0)
    coord.on_task_start("task-b1", now=t0)
    _end_task(store, "e-g-a1-e", "task-a1", t1)
    _end_task(store, "e-g-b1-e", "task-b1", t1)
    coord.on_task_end("task-a1", now=t1)
    coord.on_task_end("task-b1", now=t1)

    rows_a = store.list_balance_snapshots(account_id="codex-deepseek")
    rows_b = store.list_balance_snapshots(account_id="second-account")
    _check(len(rows_a) == 2 and len(rows_b) == 2, "boundary snapshot count mismatch")
    _check(
        {row["task_group_id"] for row in rows_a} == {"task-a1"},
        "account1 group id mismatch",
    )
    _check(
        {row["task_group_id"] for row in rows_b} == {"task-b1"},
        "account2 group id must not be polluted by account1",
    )
    ids_a = {row["snapshot_id"] for row in rows_a}
    ids_b = {row["snapshot_id"] for row in rows_b}
    _check(not (ids_a & ids_b), "cross-account snapshot ids must not mix")

    # 不同组同一时间/原因：snapshot_id 必须不同，避免 INSERT OR IGNORE 吞行。
    t_same = _fixed_time(8, 5)
    coord.refresh_account(
        "codex-deepseek", now=t_same, reason="task_start", task_group_id="grp-a"
    )
    coord.refresh_account(
        "codex-deepseek", now=t_same, reason="task_start", task_group_id="grp-b"
    )
    _check(
        len(store.list_balance_snapshots(account_id="codex-deepseek")) == 4,
        "different groups collided on snapshot_id",
    )
    # 同组重放幂等。
    coord.refresh_account(
        "codex-deepseek", now=t_same, reason="task_start", task_group_id="grp-a"
    )
    _check(
        len(store.list_balance_snapshots(account_id="codex-deepseek")) == 4,
        "grouped replay created snapshot rows",
    )
    # 跨账户即使使用同一组 ID 也不碰撞。
    coord.refresh_account(
        "second-account", now=t_same, reason="task_start", task_group_id="grp-a"
    )
    _check(
        len(store.list_balance_snapshots(account_id="codex-deepseek")) == 4
        and len(store.list_balance_snapshots(account_id="second-account")) == 3,
        "cross-account snapshot ids collided",
    )
    # manual 快照不要求组 ID。
    manual = coord.refresh_account(
        "codex-deepseek", now=_fixed_time(8, 6), reason="manual"
    )
    _check(manual["ok"] and manual["task_group_id"] is None, "manual refresh failed")
    manual_rows = [
        row
        for row in store.list_balance_snapshots(account_id="codex-deepseek")
        if row["reason"] == "manual"
    ]
    _check(
        len(manual_rows) == 1 and manual_rows[0]["task_group_id"] is None,
        "manual snapshot must have empty task_group_id",
    )


_SELF_CHECK_TESTS = (
    ("default account sync & defaults", _test_default_account_sync),
    ("two-account isolation", _test_two_account_isolation),
    ("task boundary snapshots & multi-currency", _test_task_boundary_snapshots),
    ("10-minute idle refresh", _test_idle_refresh),
    ("orphan task reclamation", _test_orphan_reclaim),
    ("failure stale fallback", _test_failure_stale),
    ("cross-restart stale fallback", _test_cross_restart_stale_fallback),
    ("provider exception stale fallback", _test_provider_exception_stale_fallback),
    ("task_group_id stable snapshots", _test_task_group_id_snapshots),
    (
        "cross-account task_group_id & no id collision",
        _test_cross_account_task_group_id,
    ),
    ("four-level cost priority & token fallback", _test_four_level_costs),
    ("overlap group allocation", _test_overlap_allocation),
    ("cross-account no mixing", _test_cross_account_no_mix),
    ("shared pool single refresh & no duplicate cards", _test_shared_pool_single_refresh),
    (
        "shared pool cross-source concurrent allocation",
        _test_shared_pool_cross_source_allocation,
    ),
    ("different balance pools stay isolated", _test_shared_pool_different_pools_isolated),
    ("shared pool restart recovery", _test_shared_pool_restart_recovery),
    ("shared pool 10-minute idle refresh", _test_shared_pool_idle_refresh),
    ("illegal pool members rejected", _test_shared_pool_illegal_members),
    ("idempotent replay", _test_idempotent_replay),
    ("running task protection", _test_running_protection),
    ("no secrets on disk", _test_no_secrets_on_disk),
)


def run_self_check() -> int:
    tmp = tempfile.mkdtemp(prefix="accounting-service-selfcheck-")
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
        "usage: python3 accounting_service.py --self-check",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
