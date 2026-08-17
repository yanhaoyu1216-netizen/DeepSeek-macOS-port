# DeepSeek 自审报告

## 1. Shell 自审

- `deepseek-worker` 通过 `sh -n`；执行参数、`--profile deepseek`、model、
  reasoning、sandbox、snapshot、`log_run` 与既有退出码（1/2/3/5/6/7/100）
  均未改动。
- 上报全部走 `monitor_cmd`：`|| true` 吞掉任何失败；`monitor_enabled` 需要
  helper 与 `python3` 可用且 run/request id 生成成功，否则静默跳过。
- `monitor_finish` 补全缺失的 start 事件后再发 end 事件，保证事件序列合法；
  `monitor_task_ended` 标志保证结束事件只发一轮，重复路径由幂等 event_id 兜底。
- SIGINT/SIGTERM 陷阱先 `trap - INT TERM` 防重入，尽力补发
  requests/end + tasks/end 后 `exit 128+signum`，退出码保持 130/143。
- 临时文件 `final_file`/`event_file` 生命周期不变（mktemp + EXIT cleanup），
  helper 只读不复制。

## 2. Python 自审

- helper 零第三方依赖，`make_client()` 复用 whale_monitor_client 的
  0.5s 超时、fail-open、0600 离线队列与幂等 event_id。
- `extract_usage()` 只接受 `turn.completed`/`turn_completed`，只复制
  input/output/cached 三个非负整数键；非法值只省略对应键，缺失 usage 返回空，
  绝不读取 message/prompt 等字段。
- 所有事件发送前再经 `sanitize_event()` 白名单校验；非法参数返回 2 且不发送。
- `PendingStore` 增加跨进程单调序号（扫描现有文件 + `time.time_ns()`），
  离线文件按写入顺序回放，修复了原每次新建 store 序号归零导致顺序错乱的问题。
- 按后端严格契约修正账户字段：`account_id` 只允许出现在 `tasks/start` /
  `tasks/end`；`requests/start` / `requests/end` 与 heartbeat 白名单不再
  包含 `account_id`（账户从任务继承）。builder 即使传入 `account_id`，
  `sanitize_event()` 也会在 request/heartbeat 事件清洗时剥离；旧离线队列中
  带 `account_id` 的 request/heartbeat 在回放前同样重新清洗剥离，事件 id、
  task/request 关联与 usage 数字保持不变，既不删除也不伪造。

## 2b. 后端字段契约回归

- 新增客户端回归：task 事件保留 `account_id`；request/heartbeat 剥离
  `account_id`；builder 发送体逐类型等于/包含于后端白名单。
- 新增回放回归：手工构造旧版本 pending 文件（request/start、request/end、
  heartbeat 均带 `account_id`），重放后发送体不含 `account_id`，`event_id`、
  `external_task_id`/`external_request_id` 与 usage 数字逐一保持，队列清空。
- 新增 helper 回归：raw request 事件不构造 `account_id`；即使注入也会在
  发送前清洗剥离；任务事件 raw 与清洗后均含 `account_id=codex-deepseek`。

## 3. 安全与隐私自审

- 上报字段仅限任务要求清单；自检断言 goal 文本、`prompt`/`content` 等
  敏感键与值不出现在任何事件中。
- `ingress-token` 与离线队列文件均为 0600，token 只进 HTTP 头、不打印。
- 事件文件里的非 usage 字段（含错误正文）不记录、不打印、不转发；Worker
  原有的错误输出行为不变。
- helper 不接触真实 `~/.codex/bin`、Codex/GPT 配置、API Key、Keychain 或
  Monitor 后端；自检全部使用假 HTTP 传输、临时目录、假 Codex 命令。

## 4. 并发自审

- 单次 Worker 运行内事件按 task-start → request-start → request-end →
  task-end 串行发送；离线回放按文件名序号保持顺序。
- 跨进程 pending 写入使用原子 `mkstemp`+`os.replace`、实例锁与扫描式序号，
  文件名含幂等 event_id，重复/并发写入不会互相覆盖。
- 并发 Worker 运行之间只共享 token 与离线目录，无共享可变内存；事件按
  occurred_at 可排序，event_id 幂等去重。

## 5. 信号自审

- INT/TERM 陷阱补发结束事件并原样保留 130/143 退出码，自检覆盖两种信号。
- 陷阱内先禁用同类信号再发送，避免重入；结束事件幂等，重复发送无害。

## 6. 验证结果

```text
sh -n deepseek-worker                                   PASS
clients/whale_monitor_client.py --self-check            7/7 PASS
codex_worker_monitor.py --self-check                    11/11 PASS
```

覆盖项：完整成功链、验收失败、Codex 执行失败、协议错误、离线队列与幂等回放、
usage 映射（部分/非法/缺失）、隐私字段、SIGINT/SIGTERM、退出码保持。
