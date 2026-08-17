# DeepSeek Worker 统一监管生命周期与 Token 上报

本目录是 macOS DeepSeek Worker 的集成副本，目标是在 **不改动原 Worker
执行行为、参数、退出码、快照与验收逻辑** 的前提下，把每次 Codex 调用的
生命周期与 Token 用量上报到本机监管服务（`127.0.0.1:4174/api/v1`）。

## 文件布局

```
worker-integration/
├── deepseek-worker                  # Worker 副本（已接入生命周期上报）
├── codex_worker_monitor.py          # 最小 Python helper（上报/自检/回放）
├── clients/
│   └── whale_monitor_client.py      # 通用本机事件客户端（复用，已小幅扩展）
├── README.md                        # 本文档（安装布局说明）
└── tests/
    └── fixtures/                    # 自检与人工复现用的假数据
        ├── task-package.yaml
        ├── fake-codex.sh
        └── codex-events.jsonl
```

三个运行文件必须放在同一目录树中：`deepseek-worker` 会按自身所在目录查找
`codex_worker_monitor.py`，helper 再从该目录导入 `clients.whale_monitor_client.py`。
复制或部署时请保持相对位置不变，并保留可执行位（`deepseek-worker`、
`clients/whale_monitor_client.py` 原样即可，helper 无需可执行位）。

## 数据目录与配置

默认数据目录：`~/Library/Application Support/DeepSeekWorkerMonitor`

- 首次运行在该目录创建/复用 `ingress-token`（0600），仅用于本机上报请求头，
  绝不打印、绝不外发。
- 离线事件写入 `codex-worker-pending/`（0600、单事件 64KB、总量 5MB、256 个
  文件上限），文件名带跨进程单调序号，回放顺序与写入顺序一致。

可用环境变量（均为可选）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_WORKER_MONITOR_DIR` | `~/Library/Application Support/DeepSeekWorkerMonitor` | 数据目录 |
| `DEEPSEEK_WORKER_MONITOR_PORT` | `4174` | 本机监管服务端口 |

`DEEPSEEK_WORKER_MONITOR_FAKE_HTTP` 仅供 helper 自检注入假 HTTP 传输，生产环境
不要设置。

## 上报流程与白名单

每次 Worker 调用产生一个随机稳定的 `run_id` 与 `request_id`，按以下顺序上报：

1. `tasks/start`（task 标题清洗截断到 300 字符、model、reasoning、PID）
2. `requests/start`（run/task/request id、model）
3. `requests/end`（`ended`/`failed` + 最终 `turn.completed` 的
   `input_tokens`/`output_tokens`/`cached_tokens`）
4. `tasks/end`（`exit_status`、`exit_code`）

所有事件固定 `source_id=codex-worker`；`account_id=codex-deepseek` 只随
`tasks/start`/`tasks/end` 上报（后端契约：账户从任务继承），
`requests/start`、`requests/end` 与 heartbeat 事件不携带 `account_id`，
即使 builder 或旧离线队列传入也会在发送前清洗剥离。event_id 由稳定业务键
生成，重复发送/离线回放均幂等。上报只含上述字段，绝不包含
goal/constraints/deliverables、prompt、system/user 消息、命令全文、agent
回复、文件内容、API Key 或错误正文。helper 只从 Worker 已有的 Codex
`--json` 事件临时文件中提取最终 `turn.completed` 的三个 usage 数字，临时
文件生命周期不变。

真实 Codex `--json` 事件信封为顶层
`{"type":"turn.completed","usage":{...}}`，helper 优先识别该结构；同时兼容
既有 `{"event_type":"turn.completed","payload":{"usage":{...}}}` 形式。事件
类型仅接受 `turn.completed`/`turn_completed`，其他事件即使带 usage 也忽略。

真实 Codex `turn.completed` usage 的 `cached_input_tokens` 映射为上报用的
`cached_tokens`；旧字段 `cached_tokens` 仅在真实字段缺失/非法时作为兼容回退。
`reasoning_output_tokens`、`cache_write_input_tokens` 等一律不读取，绝不重复
计算（`output_tokens` 不会叠加 reasoning，`cached_tokens` 不会叠加 cache
write）。非法/负数/布尔值按既有规则拒绝（省略对应键）；`cached > input` 时
夹紧到 `input`，保证 cached 始终是 input 的子集，且单项异常不会把其他合法
usage 清零。

## 离线与回放

本机服务不可用时，上报失败自动转离线队列，Worker 结果不受影响（HTTP 超时
强制 `<=0.5s`，fail-open）。服务恢复后回放：

```sh
DEEPSEEK_WORKER_MONITOR_DIR="$HOME/Library/Application Support/DeepSeekWorkerMonitor" \
python3 codex_worker_monitor.py replay
```

回放按 `event_id` 幂等，成功一条删除一条；同一事件重复回放不会产生重复数据。
旧版本离线队列中带 `account_id` 的 request/heartbeat 事件会在发送前重新
清洗并剥离多余 `account_id`，事件 id、task/request 关联与 usage 数字保持不变，
可安全恢复；不会被删除或伪造。

## 自检

```sh
sh -n deepseek-worker
PYTHONDONTWRITEBYTECODE=1 python3 clients/whale_monitor_client.py --self-check
PYTHONDONTWRITEBYTECODE=1 python3 codex_worker_monitor.py --self-check
```

helper 自检使用假 HTTP 传输、临时目录与假 `codex` 命令，覆盖：完整成功链、
验收失败、Codex 执行失败、协议错误、SIGINT/SIGTERM、离线队列与幂等回放、
usage 映射（真实顶层 type+usage 39416/273/39168、legacy 兼容、非
turn.completed 忽略、部分/非法/缺失、cached 夹紧）、隐私字段、退出码保持。
自检不调用真实模型、Keychain 或外网。
