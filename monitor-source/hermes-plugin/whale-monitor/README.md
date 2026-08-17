# 鲸鱼娘 Hermes 监控插件（whale-monitor）

独立、可安装但**尚未安装**的 Hermes 插件包，把 Hermes 会话/回合/API 请求
生命周期以白名单事件上报到本机鲸鱼娘统一监管（`127.0.0.1:4174 /api/v1`）。

## 功能

- 只注册 9 个钩子：`on_session_start`、`pre_llm_call`、`pre_api_request`、
  `post_api_request`、`api_request_error`、`post_llm_call`、
  `on_session_end`、`finalize`、`reset`。
- `pre_llm_call` 只用于 turn 生命周期（session + turn = 任务），
  绝不读取、保存或发送 `user_message` / `history`。
- API 钩子绝不读取或发送 `request` / `response` / `assistant_message` /
  `error` 正文，只读取白名单标识（session/turn/api_request_id/model）与
  `usage` 元数据。
- `display_task` 只由 `Hermes` + 模型/平台白名单拼接，默认模型白名单为
  DeepSeek 已知模型，平台白名单为 `deepseek` / `hermes`。
- usage 映射 Hermes CanonicalUsage：
  `input_tokens = input_tokens + cache_read_tokens`、
  `cached_tokens = cache_read_tokens`、`output_tokens = output_tokens`；
  不发送 `upstream_cost`，避免本地计价重复，也不伪造上游费用。
- 上报 `source_id=hermes`、`account_id=hermes-deepseek`（可配置）。
- 复用 `clients/whale_monitor_client.py`：loopback urllib 超时 <=0.5 秒、
  失败 fail-open、离线事件以 0600 原子 JSON 写入 `data-dir/hermes-pending/`
  并按 `event_id` 幂等回放；`ingress-token` 只读/创建不输出。
- 默认数据目录与 Monitor 一致：macOS 为
  `~/Library/Application Support/DeepSeekWorkerMonitor`，从而共享同一个
  0600 `ingress-token` 与 `hermes-pending` 离线队列；Windows 为
  `%LOCALAPPDATA%\DeepSeekWorkerMonitor`，其他平台为
  `~/.local/share/DeepSeekWorkerMonitor`（或 `XDG_DATA_HOME`）。
- 所有回调异常 fail-open，不改变 Hermes 行为，不触碰模型配置。

## 安装（手动，当前未安装）

1. 把 `hermes-plugin/whale-monitor` 目录复制到 Hermes 插件目录；
2. 让 Hermes 可导入 `clients/whale_monitor_client.py`（保持本仓库目录结构，
   或把该文件一并复制到插件同级/已加入 `sys.path` 的位置）；
3. 在 Hermes 配置中启用该插件，并按需配置：

```yaml
whale-monitor:
  data_dir: /path/to/monitor-data   # 默认 macOS: ~/Library/Application Support/DeepSeekWorkerMonitor
  account_id: hermes-deepseek
  enabled: true
  display_model_whitelist:
    - deepseek-v4-flash
    - deepseek-v4-pro
  display_platform_whitelist:
    - deepseek
    - hermes
```

插件通过 `register(ctx)` 注册钩子，兼容 `ctx.register_hook(name, fn)` /
`ctx.on(name, fn)` / `ctx.hook(name, fn)` / `ctx.add_hook(name, fn)` 中任一种
Hermes 正式注册接口；若上下文都不支持会明确报错而不是静默失效。

## 数据目录与覆盖优先级

监控数据目录（存放 `ingress-token` 与 `hermes-pending/` 离线队列）按以下
顺序解析，第一个非空值生效：

1. Hermes 配置 `whale-monitor.data_dir`；
2. 环境变量 `WHALE_MONITOR_DATA_DIR`；
3. 环境变量 `HERMES_DATA_DIR`；
4. Hermes 上下文 `ctx.data_dir`；
5. 平台默认：macOS 为 `~/Library/Application Support/
   DeepSeekWorkerMonitor`（与 Monitor 后端一致），Windows 为
   `%LOCALAPPDATA%\DeepSeekWorkerMonitor`，其他平台为
   `XDG_DATA_HOME/DeepSeekWorkerMonitor`（未设置时
   `~/.local/share/DeepSeekWorkerMonitor`）。

macOS 默认目录不写 `~/.hermes`，保证插件与 Monitor 读写同一个
0600 `ingress-token`，离线事件也进入同一数据目录。

## 自检

```bash
PYTHONDONTWRITEBYTECODE=1 python3 hermes-plugin/whale-monitor/__init__.py --self-check
```

自检全部使用临时目录与假 HTTP，不访问网络、不读取真实数据、不读取 Keychain。

## 安全与隐私

- 事件字段严格白名单：任何 `prompt` / `response` / `api_key` /
  `authorization` / `user_message` / `messages` / `history` /
  `assistant_message` / `content` 等字段一律被客户端拒绝。
- 插件与客户端均不打印 token、API Key、提示词、回复或错误正文。
- 离线队列单文件 <=64KB、总量 <=5MB、最多 256 个文件，超出丢最旧。
- 只写 `127.0.0.1:4174`；本机失败不阻塞 Hermes。
