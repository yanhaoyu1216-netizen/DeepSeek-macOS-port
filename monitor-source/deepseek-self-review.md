# DeepSeek 自审报告：Codex 与 Hermes 共享 DeepSeek 余额池

交付范围：`accounting.py`、`accounting_service.py`、`unified_store.py`、
`monitor_server.py`、`app.js` 的向后兼容实现，以及本文档。

## 1. 根因与目标

当前系统把“任务来源账户”和“余额/计费单位”绑定为同一个 `account_id`：
Codex 任务用 `codex-deepseek`，Hermes 任务用 `hermes-deepseek`。两把执行
Key 属于同一个 DeepSeek 登录账户，因此若继续按账户独立查询余额，会出现：

- 同一上游余额被查询两次、显示两次；
- 同一笔余额消耗在 Codex/Hermes 两侧被重复分摊或重复计费；
- 10 分钟空闲刷新和任务边界快照按账户独立触发，调度与计费分裂。

目标：保留两个任务 `account_id` 用于来源/历史筛选，但以共享
`balance_pool_id=deepseek-main` 作为调度、快照、刷新、余额差与并发费用
分摊的唯一单位；API/UI 只渲染一张“DeepSeek 共享余额”卡。

## 2. 架构设计

引入三层概念，旧配置完全不受影响：

| 概念 | 作用 | 兼容性 |
| --- | --- | --- |
| `account_id` | 任务行/来源/历史筛选 | 不变 |
| `balance_pool_id` | 可选；同一池成员共享 provider/currency/Keychain 标签 | 新增，缺省 None |
| 调度单位（unit） | 有池时=池 id，无池时=account_id | 无池时与旧行为逐字节一致 |

核心改动：

- `AccountRegistry.build_pools()` 在加载 `accounts.json` 时校验：同一池成员
  的 `provider`、`currency`、`keychain_service`、`keychain_account` 必须
  完全一致，否则抛 `ValueError`，进程启动即拒绝；绝不静默选一个。
- `BalanceScheduler` 的 `task_start/task_end/idle_refresh` 决策按 unit 进行，
  池内任意成员任务只产生一次查询决策。
- `BalanceService`/`BalanceSnapshotLedger` 按 unit 保存最后成功快照；
  池级查询给结果附加 `balance_pool_id`。
- `BalanceResult`/`TaskCostInput` 携带 `balance_pool_id`，`CostEngine`
  按 unit 判断快照匹配并把同池重叠任务放进同一组分摊；不同池任务不会混入。
- 池级刷新一次上游查询，把同一余额写入每个成员账户的快照行
  （`balance_snapshots.balance_pool_id` 参与幂等 snapshot_id）；池级读取按
  币种去重，保证结算/展示只使用一份余额。
- 结算组按 unit 跨成员账户连通分组：Codex 与 Hermes 重叠任务共享组总变化，
  按既有 CostEngine 规则（upstream_exact > balance_delta_estimate >
  token_local_estimate > unavailable）分配，所有分摊仍标 uncertain。
- `/api/v1/accounts` 新增 `balance_pools` 数组（旧 `accounts` 数组保留），
  `/api/v1/balance-pools/{id}/refresh` 新增；旧
  `/api/v1/accounts/{id}/refresh` 对池成员自动委托池刷新（5 秒 manual 去重，
  防止旧客户端逐个成员触发时重复查询）。
- UI 优先渲染 `balance_pools` 卡片（标题“DeepSeek 共享余额”，副标题
  “包含 Codex / Hermes”），旧无池配置仍渲染逐账户卡；任务列表仍显示各自
  source/account。

## 3. 代码自审

- 账户白名单新增 `balance_pool_id`，未知/敏感字段仍严格拒绝；`to_dict`
  只在有值时输出该字段。
- `unified_store.py` 通过 `_ensure_accounting_columns()` 增量 ALTER：
  `accounts.balance_pool_id`、`balance_snapshots.balance_pool_id` 缺失才补，
  补完登记 `SCHEMA_VERSION_BALANCE_POOL=3`（`INSERT OR IGNORE`，幂等）；
  不删除、不重写既有行，legacy import 路径不接触新列。
- `ensure_account` 对 `balance_pool_id` 使用 `COALESCE` 语义，事件入口不会
  意外清空既有池归属；accounts.json 仍是配置真源。
- 结算前仍检查组成员状态：任一成员 running/queued 则整组不结算，运行任务
  保护未削弱。
- 手动刷新去重只作用于 `reason="manual"` 且无 `task_group_id` 的场景，
  任务边界/空闲刷新仍由调度器按 unit 冷却控制，不会吞掉不同组的边界快照。
- 启动路径：`monitor_server.main()` 若协调器构造失败（例如非法池成员），
  打印明确错误并返回非零退出码，不再带病启动。

## 4. 安全与隐私自审

- 不硬编码、不读取真实 Keychain；测试全部使用假 Keychain/假 Transport。
- 余额结果/账户视图/池视图只含白名单字段；`BalanceResult.to_dict()` 明确
  包含 `balance_pool_id`，不含任何密钥或原始上游响应。
- 快照行只落余额、币种、分类失败原因与 Keychain 标签（标签本身是白名单
  允许引用，不含秘密）。
- `_db_scan` 与序列化断言覆盖：secret 不进入 SQLite、accounts.json、
  池视图、账户视图或日志。
- Host/Origin 白名单、ingress token、静态路径穿越保护、90 天/300MB、
  10 分钟启动空闲门均未改动且原有自检全部通过；四级费用优先级按本节
  语义更新并新增回退自检。

## 5. 迁移与兼容自审

- 无 `balance_pool_id` 的旧 accounts.json：加载后 `balance_pools=[]`，
  调度单位=account_id，行为与改动前一致（回归自检覆盖）。
- 旧 SQLite：无池列时打开自动 ALTER，旧余额/任务行原样保留，重复打开
  幂等（迁移自检覆盖）。
- 运行中任务：重启后仍保留且不结算；池卡从 SQLite 恢复最近成功快照；
  查询失败返回 stale 回退（重启恢复自检覆盖）。
- 旧 API：`/api/balance`、`/api/v1/accounts`（新增字段为纯增量）、
  `/api/v1/accounts/{id}/refresh`、`/api/v1/tasks` 形状不变；任务行
  account_id/source_id 仍逐任务保留。

## 6. 测试清单（自检内建）

1. 共享池单次刷新：两个成员账户刷新只触发一次上游查询（accounting_service
   + monitor_server 双层覆盖）。
2. 跨来源并发分配：Codex/Hermes 重叠任务共享组总变化，分摊总和=一次 delta，
   每个任务恰一行 cost result，`account_delta` 相同且不重复。
3. 不重复成本：cost_results 每任务每方法唯一（既有唯一索引 + 自检）。
4. 不同 pool 隔离：两个池同时运行，各自独立快照/独立 delta/独立卡。
5. 旧配置兼容：无池配置不产生池卡，单账户刷新/边界/空闲行为不变。
6. 重启恢复：运行任务保留、历史快照恢复、失败时 stale 回退、结算可完成。
7. API 单卡：`/api/v1/accounts` 只返回一个 `deepseek-main` 池卡。
8. UI 单卡：`app.js` 有池时只渲染池卡、不渲染成员余额行，刷新只打池端点。
9. 非法池成员拒绝：provider/currency/Keychain 标签不一致在加载/启动即拒绝。
10. 无秘密落盘：secret 不进入 DB/JSON/视图/日志。

自检统计：`accounting.py` 12/12、`accounting_service.py` 21/21、
`unified_store.py` 10/10、`monitor_server.py` 36/36、`node --check app.js`
通过。实现期间未出现验收命令失败（内部迭代均为测试预期修正），无需自修复。

## 7. 已知边界

- 手动刷新去重窗口为 5 秒（与快照冷却一致），仅限 manual 且无组 ID。
- 池级低余额 `low` 标记按任一启用成员阈值聚合；顶层 `low_balance_alerts`
  仍按账户给出（旧 API 兼容），UI 池卡只用聚合标记。
- 池内成员若在任务运行期间被移出池配置，历史任务按当时单位结算，之后按新
  配置单位结算；accounts.json 是唯一配置真源。

## 8. 余额差优先与官方 Token 定价兜底（2026-08-08）

目标：新任务优先采用有效且可可靠分摊的账户余额差核算；余额差因上游延迟、
零差值、充值/负差、快照缺失/过期/币种异常等无法可靠分摊时，不再直接判
unavailable，而是继续尝试本地官方定价 + 合法 Token 用量回退
`token_local_estimate`；两种依据都不可用才 `unavailable`。

### 8.1 语义

- 新优先级：`upstream_exact > balance_delta_estimate > token_local_estimate
  > unavailable`。`COST_METHODS`、`unified_store._COST_METHODS`、
  `monitor_server._COST_METHOD_PRIORITY` 同步改为该顺序（后两者只影响
  合法值集合/展示视图选择，不改变任何既有行）。
- `CostEngine.compute_task_cost`：先算余额差，只有 `method ==
  balance_delta_estimate` 才返回；余额差路径返回 unavailable 时继续计算
  Token 估算，有合法结果就返回 `token_local_estimate`；仍无结果才返回
  unavailable，并优先保留余额差路径的具体原因（如
  `missing_snapshot` / `stale_snapshot` / `recharge_or_negative_delta`），
  绝不笼统 `no_cost_source`。
- 安全约束全部保留：cached_tokens 必须是 input_tokens 子集、未知模型/币种/
  账户不得估价、Decimal 本地计算、重叠任务分摊只把余额差当组总变化、
  不造数、不回填/改写旧数据库记录、不伪造旧费用。

### 8.2 定价配置

新增生产安装用 [pricing.json](pricing.json)，严格符合
`PricingRegistry`/`PricingEntry.from_record` schema（无任何备注或未知
字段）：

- provider=`deepseek`、model=`deepseek-v4-flash`、currency=`CNY`；
- 每百万 token：缓存命中输入 0.02 元（`cached_input_price_per_million`）、
  缓存未命中输入 1 元（`input_price_per_million`）、输出 2 元
  （`output_price_per_million`）；
- 价格数据来自 DeepSeek 官方“模型 & 价格”页面，2026-08-08 核验；
- 仅包含 deepseek / deepseek-v4-flash / CNY，不包含任何默认 Codex/GPT 模型。

安装目标：`~/Library/Application Support/DeepSeekWorkerMonitor/pricing.json`
（`accounting.DEFAULT_PRICING_FILE`，与 accounts.json 同一目录）。权限：
文件 0600（`FILE_MODE_PRIVATE`；`PricingRegistry.ensure_permissions()` 与
`save()` 会按 0600 写入），目录沿用现有应用支持目录权限。若用户使用
`DEEPSEEK_WORKER_MONITOR_DATA` 或 `--data-dir` 覆盖数据目录，则安装到该
覆盖目录下的 `pricing.json`。

### 8.3 自检覆盖更新

- `accounting.py`：有效余额差优先于 Token；零差值/充值/负差/快照缺失/过期/
  币种变化回退 Token；缺缓存定价或非法 Token 且无快照时仍 unavailable；
  部分上游费用不回退 exact；现有重叠分摊行为不回归。
- `accounting_service.py`：四层优先级 + Token 回退集成自检（零差值、充值、
  开始快照失败的上游延迟、缺价格仍 unavailable）。
- `monitor_server.py`：v1 任务视图在同时存在余额差与 Token 两行时按新
  优先级只读选择余额差估算，cost_results 原样保留。
- `app.js`：保留“余额差估算”“本地 Token 估算”不同标签及旧记录原因文案
  （未改动前端文案/逻辑）。

自检统计（本次实现后）：`accounting.py` 12/12、
`accounting_service.py` 21/21、`unified_store.py` 10/10、
`monitor_server.py` 36/36、`node --check app.js` 通过。
