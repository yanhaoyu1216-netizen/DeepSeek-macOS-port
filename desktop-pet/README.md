# DeepSeek 桌面小助手（第二阶段）

独立 Tauri 2 + React + TypeScript 桌面宠物。第一阶段核心（只读状态源、严格 schema、
进程创建时间、`working → finishing(4s) → resting / disconnected` 状态机）保持通过；第二阶段新增：

- Rust 轮询器最新状态可靠推送（`worker-status` 事件）与前端初始读取（`latest_status` 命令），前端不会永久断线；
- 透明底层角色窗口：固定约 240×240、`decorations false`、`transparent true`、`resizable false`、`always_on_bottom true`、`always_on_top false`、`shadow false`、`skip_taskbar true`；
- 接入 `src/assets/pet/` 三张 PNG，用克制 CSS 动效表达工作（屏幕微光）、休息（呼吸）、断线（轻晃），支持 `prefers-reduced-motion`；
- 悬停气泡：真实状态、清洗后任务名（控制字符移除/空白归一化/60 字符截断）、真实运行时长，缺失时不显示假数据；
- 短按（350ms 内、移动 ≤5px）打开固定 Monitor URL；长按/移动进入原生拖动，互斥不误触；
- 锁定键悬停显示；锁定后短按、拖动、摘要全部失效，仅解锁键可交互；
- 持久化锁定、可见、位置；拖动结束防抖（600ms 静默）保存；恢复时处理 DPI 缩放与显示器丢失，夹取到可见区域；
- 系统托盘：显示/隐藏、打开 Worker Monitor、锁定/解锁、恢复默认位置、退出；
- 关闭窗口隐藏到托盘，只有托盘“退出”真正终止；手动启动，不注册开机自启；
- 与花笺同为桌面底层窗口（`always_on_bottom`），不读取、不修改、不控制花笺。

## 目录

```text
core/             Rust 核心（零外部依赖，可离线编译与测试）
src/              React + TypeScript 前端（状态机、手势、设置视图、组件、样式）
src-tauri/        Tauri 2 壳（窗口、托盘、设置持久化、事件中继；依赖 crates.io）
```

安全边界与第一阶段一致：只读固定 loopback 状态接口，不调用 `/api/balance`，
不接触凭据，不修改 Worker/Monitor/花笺/系统/模型配置，不 push、不安装系统软件。

## 验证命令

```powershell
# 前端类型检查与单元测试（离线可运行）
npm run typecheck
npm test

# 前端生产构建（使用 runner 加载配置，避开本机 esbuild 目录探测限制）
npm run build

# Rust 核心编译检查（含测试代码，离线可运行）
cargo check --offline --all-targets --manifest-path core/Cargo.toml

# Rust 核心单元测试（需要 MSVC 链接器；当前机器未安装 VS Build Tools）
cargo test --offline --manifest-path core/Cargo.toml

# 尝试编译 Tauri 壳（需要 crates.io 可达且已拉取依赖）
cargo check --manifest-path src-tauri/Cargo.toml
```

## 环境限制（如实记录）

- 本机没有 MSVC `link.exe` 或 GNU/MinGW 工具链，`cargo test` 无法链接执行；
- crates.io 当前不可达且本机无 tauri/serde 缓存，`src-tauri` 的 `cargo check` 无法解析依赖；
- 因此 `src-tauri` 的 Tauri 壳与 `npm run tauri` 尚未在本机实际编译验证
  （代码已按 Tauri 2 API 编写，并完成 rustfmt 语法/格式校验）；
- 本机沙箱拒绝 esbuild 对上层目录的探测，vite/vitest 默认配置加载（bundle 模式）不可用，
  已改用 `--configLoader runner`；对纯前端类型检查、测试与生产构建无影响。
