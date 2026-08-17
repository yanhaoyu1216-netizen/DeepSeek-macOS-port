# DeepSeek Desktop Pet — 代码健康度检测报告

> 生成时间：2026-08-09 · 检测范围：`desktop-pet/` 全仓（前端 + Rust core + Tauri 壳）
> 目的：给重构/优化提供输入，本报告只列问题与建议，不含修改。

---

## 1. 项目概览

| 项 | 值 |
|---|---|
| 技术栈 | Tauri 2.11（macOS）+ React 19 + TypeScript（strict）+ Rust core 库 |
| 用途 | 桌面透明宠物：显示 DeepSeek Worker/Monitor 状态、矩阵雨动画、右键视觉预览菜单、自动更新 |
| 总代码量 | ~7,900 行（前端 2,935 + core 3,438 + src-tauri 1,537，含测试） |
| 测试 | 前端 vitest 97 个 / core cargo 57 个 / src-tauri 9 个（12 个测试文件） |
| 前端质量门 | tsconfig `strict` + `noUnusedLocals` + `noUnusedParameters` 全开 |
| 遗留 TODO/FIXME | 0 |
| 编译警告 | 3 个（均为死代码/未用字段，见 §3.1） |

## 2. 架构（现状）

```
desktop-pet/
├── core/                    # 纯 Rust 逻辑库（无 Tauri 依赖，可单测）
│   └── src/
│       ├── status_source.rs   # 状态源：HTTP 请求 + 严格 JSON 解析（v1/legacy 双端点）
│       ├── poller.rs          # 轮询器：2s 轮询、连续失败容忍、PID 复查
│       ├── task_slots.rs      # Monitor /api/tasks 读取 + 计时字段裁剪
│       ├── settings.rs        # UiSettings 数据模型 + 序列化 + 位置解析/钳制
│       ├── process_time.rs    # 进程创建时间查询（macOS sysctl）
│       └── json.rs            # 自研严格 JSON 解析器（依赖最少化）
├── src/                    # React 前端
│   ├── app/PetApp.tsx         # 主界面：手势/菜单/预览/锁定装配
│   ├── components/            # PetCanvas（含矩阵雨）、HoverBubble、LockButton、PreviewMenuWindow
│   └── features/
│       ├── worker-status/     # 状态机（纯函数）+ hook + 展示文案
│       ├── interaction/       # 命中测试、手势、菜单关闭、视觉预览、矩阵雨
│       ├── task-timer/        # 计时条 + 格式化
│       └── settings/          # 设置 hook + 类型
└── src-tauri/              # Tauri 壳
    ├── lib.rs                 # 555 行：commands + 事件中继 + 自动更新 + 托盘 + 生命周期
    ├── window.rs              # 宠物窗口 + 菜单窗口（坐标换算/屏幕钳制）
    ├── single_instance.rs     # 单实例锁（macOS flock / Windows mutex）+ 退出信号 + 自检更新
    ├── browser_window.rs      # 浏览器窗口复用（Monitor 打开）
    ├── monitor_presence.rs    # Monitor 页面在线检测
    ├── settings.rs            # SettingsStore 文件读写（原子替换）
    └── tray.rs                # 托盘菜单
```

分层评价：**总体健康**。core 无 Tauri 依赖、前端状态机为纯函数、测试覆盖关键路径。问题集中在"文件规模"与"补丁式增量"。

## 3. 问题清单

### 3.1 死代码 / 编译警告（3 处，应清理）

| # | 位置 | 问题 |
|---|---|---|
| 1 | `src-tauri/src/browser_window.rs:10` | 常量 `MONITOR_TITLE_SUBSTR` 从未使用 |
| 2 | `src-tauri/src/browser_window.rs:13` | 函数 `title_matches` 从未使用（与 #1 配套，疑似功能被移除后的残留） |
| 3 | `core/src/poller.rs:143` | 结构体字段 `last_ok` 从未读取——"失败容忍"逻辑中只写不读（`thread_last_ok` 写入后无消费方），要么用上要么删 |

### 3.2 大文件（>500 行，建议拆分）

| # | 文件 | 行数 | 内容混杂 | 建议拆分 |
|---|---|---|---|---|
| 1 | `core/src/status_source.rs` | 1,109 | 网络请求 + 两套 schema 解析 + 任务提示清洗 + ~600 行测试 | 拆为 `fetch.rs`（请求/回退）+ `parse.rs`（v1/legacy 解析）+ `tests/` |
| 2 | `src-tauri/src/lib.rs` | 555 | 10+ 个 command + 事件中继线程 + 自动更新自检线程 + 托盘/生命周期 + 3 个单元测试 | 拆为 `commands.rs`（invoke 命令）、`updates.rs`（自检更新线程）、`relay.rs`（worker 事件中继）；lib.rs 只留 `run()` 装配 |
| 3 | `core/src/task_slots.rs` | 548 | 请求 + 解析 + 字段裁剪 + 测试 | 可拆 `fetch`/`parse`，或保持（职责单一，优先级低于 #1/#2） |

### 3.3 补丁式增量（近期功能，风格未统一）

| # | 位置 | 观察 |
|---|---|---|
| 1 | `src-tauri/src/lib.rs` setup 段 | 退出信号监听 + 二进制自检更新两个线程是"平铺"写法，与原有 `relay_worker` 风格不统一；建议抽成独立模块统一启动/停止 |
| 2 | `src-tauri/src/window.rs` 菜单窗口 | 坐标换算/屏幕钳制为手写逻辑；`core/settings.rs` 已有 `clamp_position`/`resolve_position` 同类能力，存在**重复概念**（一个操作窗口、一个操作数据，可评估是否收敛） |
| 3 | 前端 `main.tsx` | 通过注入标记 `__PREVIEW_MENU_WINDOW__` 分支渲染两个根组件；可行但入口语义靠"魔法标记"，重构时可考虑更显式的路由（hash/query） |
| 4 | `src/app/PetApp.tsx`（203 行） | 主界面已较克制，但右键菜单逻辑（Tauri invoke vs DOM fallback 双路径）可再下沉到 hook |

### 3.4 潜在风险（重构时需保留行为，勿"顺手改坏"）

| # | 位置 | 行为契约（必须保持） |
|---|---|---|
| 1 | `core/src/status_source.rs` | 严格解析白名单：v1 只读 `ok/active_tasks/latest_active/other_active_count/low_balance_alerts`；不读余额/凭据字段；`active_tasks>0` 即工作态（UnifiedNoPid） |
| 2 | `core/src/poller.rs` | 失败容忍：**连续 3 次失败**才断线；单次失败保留 `last_ok` 快照（这是修复 Monitor 阻塞闪灰的关键） |
| 3 | `src-tauri/src/single_instance.rs` | 锁 fd 必须 `FD_CLOEXEC`（否则自检更新 spawn 新实例时锁被继承、永远拿不到锁）；退出信号文件路径固定 |
| 4 | `src-tauri/src/lib.rs` | 自检更新：每 15s 对比二进制 mtime/len，变化则 spawn 新实例 + 正常退出（保存位置/可见性） |
| 5 | `src-tauri/src/window.rs` | 菜单窗口为**复用单例**（失焦 hide 而非 close，避免异步销毁期重建失败）；位置"向右下展开、空间不足向左上弹出" |
| 6 | `src-tauri/capabilities/default.json` | 窗口权限列表 `["pet", "preview-menu"]`——**若改名窗口 label 必须同步**，否则菜单窗口事件/隐藏失效 |
| 7 | `core/src/settings.rs` vs `src-tauri/src/settings.rs` | 前者=数据模型/序列化（core），后者=文件存储（Tauri）；**不是重复**，勿合并 |
| 8 | 前端矩阵雨 | `MATRIX_COLUMNS` 初始列 + `randomMatrixColumns()` 重采样：列长度固定、字符集 `MATRIX_GLYPHS`、160ms 节奏；相关测试断言"列长度不变" |

### 3.5 风格观察（非阻塞）

- 前端与 Rust 注释均为中文、风格统一，无需改
- `src-tauri/src/window.rs` 有 rustfmt 未格式化痕迹（多行参数压缩），`cargo fmt --check` 未纳入 CI
- `core/src/json.rs`（520 行）为自研 JSON 解析器——有意为之（依赖最少化），重构时勿替换为 serde_json（core 无外部依赖是设计约束）；src-tauri 侧可用 serde_json

## 4. 测试覆盖

| 层 | 数量 | 覆盖点 |
|---|---|---|
| 前端 vitest | 97 | 状态机、命中测试、手势、矩阵雨（列长度不变）、菜单关闭、设置、计时、PetCanvas |
| core cargo | 57 | 状态解析（合法/非法/超时）、轮询分类、进程时间、设置序列化、任务槽位 |
| src-tauri cargo | 9 | 事件负载白名单（无伪 PID）、单实例锁、退出信号让位 |

**重构安全网**：全部测试本地可跑——
- 前端：`npm test`（在 `desktop-pet/`）
- Rust：`cargo test --offline --manifest-path core/Cargo.toml` 与 `--manifest-path src-tauri/Cargo.toml`

## 5. 给重构方案的建议顺序（供参考）

1. **清理死代码**（§3.1，零风险，立即做）
2. **拆 `src-tauri/lib.rs`**（§3.2#2，收益最大：555 行 → 模块化）
3. **拆 `core/status_source.rs`**（§3.2#1，纯搬移，测试保护）
4. **评估 `task_slots.rs`**（§3.2#3，可选）
5. **统一补丁式增量的风格**（§3.3，改完 2/3 后自然收敛）
6. **CI 补 `cargo fmt --check`**（防 rustfmt 漂移）

> 注：以上均为结构优化，**不改变任何行为**；改动需满足 §3.4 的 8 条行为契约，并以 §4 测试全绿为验收。
