# DeepSeek 鲸鱼娘 macOS 移植包

这是交给 Mac 上 Codex 的**原生移植源码包**，不是可以直接双击运行的 Mac 安装包。

请先阅读：

1. `docs/DeepSeek鲸鱼娘-macOS移植交接说明.md`
2. `docs/DeepSeek桌面小助手-产品与技术架构.md`
3. `docs/DeepSeek-Worker-Monitor-任务历史与余额核算-实施手册.md`

目录：

- `desktop-pet/`：Windows 已验收的 Tauri/React/Rust 鲸鱼娘源码与最终资产；
- `monitor-source/`：最新 Monitor 前端与 Windows 后端参考；
- `deepseek-worker-skill/`：当前 skill 与 Windows Runner 协议参考；
- `profile-reference/`：不含 Key 的隔离 DeepSeek profile 参考；
- `docs/`：产品、技术、测试与 macOS 复现/使用说明。

安全规则：

- 不要把 API Key 写入源码、配置模板、日志或任务参数；
- 不要覆盖 Mac 上完整的 `~/.codex/config.toml`；只合并 DeepSeek provider 小节；
- 默认 Codex/GPT 模型保持不变；DeepSeek 只通过隔离 profile 使用；
- Worker 固定 `deepseek-v4-flash`、reasoning `max`；
- Monitor 只监听 `127.0.0.1:4174`；
- Windows 的 `.ps1`、`.vbs` 和 Win32 后端只作移植参考，不得在 macOS 执行。

建议 Mac Codex 先完成 Monitor 与 `.sh` Runner，再移植 Tauri 窗口层；验收通过后才构建 `.app/.dmg`。
