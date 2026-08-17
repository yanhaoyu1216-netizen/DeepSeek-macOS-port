# Desktop Pet Architecture

这份文档只记录维护时必须知道的边界。详细代码审查见 `CODE-REVIEW-REPORT.md`。

## 状态主链路

```text
DeepSeek Worker Monitor (127.0.0.1:4174)
  → core/status_source（固定 loopback、严格解析、v1 失败回退 legacy）
  → core/poller（每 2 秒轮询；连续 3 次失败才显示断线）
  → src-tauri/status_relay（白名单事件 + 托盘状态）
  → src/features/worker-status（前端状态机）
  → PetCanvas / HoverBubble / TaskTimerBar
```

## 三层职责

- `core/`：纯 Rust 业务逻辑，无 Tauri 依赖。状态读取、严格解析、轮询、任务槽、设置数据模型都在这里。
- `src-tauri/`：macOS/Windows 系统能力。窗口、托盘、命令、事件中继、单实例和更新接管。
- `src/`：React 展示与交互。不要在这里读取 Monitor HTTP 或管理系统进程。

## Tauri 入口

`src-tauri/src/lib.rs` 只做应用装配：

- `commands.rs`：前端可调用的 Tauri 命令。
- `status_relay.rs`：Rust 快照转成前端白名单事件，并更新托盘。
- `update_handoff.rs`：安装新版时让旧实例正常退出并接管。
- `window.rs`：宠物窗口与视觉预览菜单窗口。
- `single_instance.rs`：跨平台单实例锁。

## 状态源

`core/src/status_source/`：

- `mod.rs`：对外类型、常量和稳定导出。
- `parse.rs`：严格 JSON schema 与任务提示清洗。
- `fetch.rs`：固定 loopback HTTP、1 秒超时、v1 → legacy fallback。
- `tests.rs`：协议、安全边界和 fallback 测试。

不要读取或透出余额、Keychain、API key、run_id 等非白名单字段。

## 视觉预览菜单

窗口 label 固定为：

- `pet`：主宠物窗口。
- `preview-menu`：独立预览菜单窗口。

`src-tauri/capabilities/default.json` 必须同时授权这两个 label。菜单窗口是长期复用的单例：失焦时 `hide()`，不要改成 `close()`，否则 Tauri 异步销毁期间会出现再次右键打不开。

前端菜单逻辑集中在 `src/features/interaction/use-preview-menu.ts`；10 秒视觉状态集中在 `use-visual-preview.ts`。视觉预览不能修改真实 Worker 状态。

## 更新接管

直接替换 `/Applications/DeepSeek Desktop Pet.app` 后：

1. 运行中实例每 15 秒检查自身二进制的修改时间和大小。
2. 发现被替换后拉起新二进制并正常退出，保存位置和可见性。
3. 新实例通过退出信号等待旧实例释放单实例锁。

macOS `flock` 文件描述符必须保留 `FD_CLOEXEC`，否则新实例会继承旧锁而无法启动。

## 质量门

在 `desktop-pet/` 运行：

```bash
npm run typecheck
npm test
cargo fmt --all --manifest-path core/Cargo.toml -- --check
cargo fmt --all --manifest-path src-tauri/Cargo.toml -- --check
cargo test --offline --manifest-path core/Cargo.toml
cargo test --offline --manifest-path src-tauri/Cargo.toml
cargo check --offline --manifest-path src-tauri/Cargo.toml
```

结构重构必须保持全部测试通过，不能顺手修改 Monitor API、轮询节奏、矩阵雨视觉或预览时长。
