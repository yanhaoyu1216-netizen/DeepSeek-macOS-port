# DeepSeek 桌面小助手 第二阶段实施报告

日期：2026-08-06

范围：`work/deepseek-desktop-pet/` 内新增第二阶段功能。第一阶段核心（只读状态源、严格
schema、进程创建时间、状态机）未重写，仅新增模块；状态解析代码零改动。

## 一、已实现

### 1. 状态可靠推送与初始读取（防永久断线）

- `src-tauri/src/lib.rs`：`relay_worker` 每 200ms 读取轮询器最新快照，快照变化时通过
  `worker-status` 事件推送给前端；同时更新托盘粗粒度状态标题（不含任务名）。
- 保留 `latest_status` 命令：前端挂载时先注册事件监听、再调用命令拉取初始快照；
  两条路径进入同一纯函数状态机，重复快照幂等；即使漏掉一个事件，下一轮（≤2 秒）也会补齐。
- `src/features/worker-status/use-worker-status.ts` 已接入初始读取与订阅。

### 2. 窗口配置

`src-tauri/src/window.rs` 创建固定约 240×240 逻辑像素的角色窗口：

`transparent(true)`、`decorations(false)`、`resizable(false)`、
`shadow(false)`、`always_on_bottom(true)`、`always_on_top(false)`、
`skip_taskbar(true)`、`visible(false)`（由持久化设置决定是否显示）；
`min_inner_size`/`max_inner_size` 同时锁定为 240×240。

显示窗口（创建时或托盘“显示小助手”时）都会再次调用 `set_always_on_bottom(true)`。

### 3. 三态素材与克制 CSS 动效

接入现有 `src/assets/pet/` 三张 PNG（1254×1254），在 240×240 窗口内按比例显示：

- 工作/收尾：屏幕微光（`drop-shadow` 缓慢脉动，仅滤镜，不位移）；
- 休息：呼吸起伏（`scale` 1→1.012）；
- 断线：轻晃（±1px 平移、±0.5° 旋转）。

`prefers-reduced-motion: reduce` 时全部动画关闭，只保留静态状态图；动画只用
transform/filter，不会造成窗口尺寸跳动。

### 4. 悬停气泡

`src/components/HoverBubble.tsx`：悬停且未锁定时显示，内容来自 `describeState`：
真实状态 + 清洗后任务名（控制字符移除、空白归一化、60 字符含省略号截断）+
真实运行时长（每秒刷新）；缺失任务名显示固定兜底文案、缺失开始时间不显示假时长。
气泡关闭时组件卸载，DOM 不保留隐藏文本。

### 5. 短按 / 长按拖动互斥

`src/features/interaction/pointer-gesture.ts` 纯函数仲裁：

- 350ms 内释放且移动 ≤5px → 短按，`openUrl` 打开固定 `http://127.0.0.1:4174/`；
- 移动超过 5px（任意时长）→ 立即进入原生拖动（`getCurrentWindow().startDragging()`），
  短按永久取消；
- 按住 ≥350ms 且继续移动 → 进入原生拖动；
- 拖动开始后不再产生短按决策。

`src/features/interaction/use-pet-gestures.ts` 负责把决策接到 Tauri API；
打开失败时显示 2.5 秒非阻塞提示。

### 6. 锁定

- `src/components/LockButton.tsx`：平时隐藏（`opacity:0`），悬停角色时显示；
- 锁定后：手势全部禁用（`usePetGestures(false)`）、悬停摘要不渲染，解锁键是唯一可交互元素；
- 解锁键的 pointer/click 事件全部 `stopPropagation`，不会顺带触发短按；
- 锁定状态通过 `set_locked` 命令持久化，托盘菜单同步刷新“锁定位置/解锁位置”。

### 7. 持久化：锁定、可见、位置

- `core/src/settings.rs`（新增，零依赖）：设置解析/序列化/默认值/夹取纯逻辑，带单元测试；
- `src-tauri/src/settings.rs`：应用配置目录 `settings.json`，临时文件 + 重命名原子替换，
  损坏或版本不支持时回退默认值；
- 位置按逻辑像素 + 显示器名 + scaleFactor 保存；`capture_current_position` 在拖动
  `Moved` 事件后由 `PositionSaver` 防抖（最后一次移动后静默 600ms）落盘；
- 恢复时 `resolve_position`：原显示器仍在则夹取到该显示器；显示器丢失但位置落在其它屏
  则用该屏；完全不可见则夹取到主屏；主屏缺失用第一个显示器；默认位置为主屏右下、
  距底边 24px。
- 退出（托盘“退出”）前保存最终位置；关闭窗口隐藏时保存 `visible=false`。

### 8. 托盘与退出

`src-tauri/src/tray.rs`：菜单含“显示/隐藏小助手”“打开 Worker Monitor”“锁定位置/
解锁位置”“恢复默认位置”“退出”；托盘图标为代码生成的 32×32 图标（避免图像解码依赖）。
菜单标签随状态刷新，托盘标题只显示“工作/休息/断线”粗粒度状态。

关闭窗口（`CloseRequested`）时 `prevent_close()` + 隐藏到托盘；只有托盘“退出”置
`quitting` 标志后调用 `app.exit(0)` 真正终止。

### 9. 启动与花笺协作

- 不注册开机自启、不调用余额接口、不接触凭据、不修改 Worker/Monitor/花笺/系统/模型；
- `always_on_bottom` 与花笺同处桌面底层，不建立父子关系、不读取或控制花笺。

## 二、文件清单（新增/修改）

```text
core/src/settings.rs                 新增：设置纯逻辑 + 单元测试
core/src/lib.rs                      修改：导出 settings 模块
src/features/interaction/pointer-gesture.ts        新增：手势仲裁 + 测试
src/features/interaction/use-pet-gestures.ts       新增：手势钩子
src/features/settings/types.ts       新增：设置防御性解析 + 夹取 + 测试
src/features/settings/use-app-settings.ts          新增：设置读写钩子
src/features/worker-status/use-worker-status.ts    修改：初始读取 + 订阅
src/components/HoverBubble.tsx       新增
src/components/LockButton.tsx        新增
src/components/PetCanvas.tsx         修改：去掉常驻摘要，接入动效类
src/app/PetApp.tsx                   修改：悬停/锁定/手势组装
src/styles.css                       修改：动效、气泡、锁定键、reduced-motion
src-tauri/src/settings.rs            新增：设置文件持久化
src-tauri/src/window.rs              新增：窗口/位置/防抖保存
src-tauri/src/tray.rs                新增：托盘
src-tauri/src/lib.rs                 重写：事件中继、命令、窗口事件、托盘接线
src-tauri/Cargo.toml / tauri.conf.json / capabilities/default.json  修改
README.md                            修改：第二阶段说明
```

## 三、实现/自动验证状态

| 项目 | 状态 |
|---|---|
| 状态解析（第一阶段） | 未改动，既有测试继续通过 |
| core cargo check（含测试代码） | 已自动验证通过 |
| 前端 typecheck | 已自动验证通过 |
| 前端单元测试 | 已自动验证通过（36/36） |
| 前端生产构建 | 已自动验证通过 |
| src-tauri 编译 | 未验证（环境不可达 crates.io，详见测试报告） |
| Windows 人工验收 | 未执行（需真实 Tauri 运行环境） |

## 四、安全边界核对

- 状态请求仍为固定 `http://127.0.0.1:4174/api/worker-status`，无 Cookie/
  Authorization/Referer；Monitor URL 固定，不接受拼接；
- 设置文件只读写本应用自己的 `settings.json`；
- 不调用 `/api/balance`、不读取凭据、不启动/停止 Worker、不添加自启/遥测；
- 未修改 Worker/Monitor/花笺/系统/模型/凭据，未安装系统软件，未执行 push。

## 五、尚未验证 / 受环境限制

1. `src-tauri` 全部 Rust 代码只完成了 rustfmt 语法/格式校验，未经过真实编译
   （本机无 crates.io 访问与依赖缓存，也没有 MSVC 链接器）；
2. 窗口层级、托盘、原生拖动、DPI/显示器恢复属于 Windows 运行时行为，需人工验收；
3. 三张 PNG 为现有素材，动画效果（微光/呼吸/轻晃）的视觉观感需用户确认。

## 六、Codex 最终审查与修正（2026-08-06）

DeepSeek 交付后，Codex 对实际文件和当前已下载的 Tauri 2.11 crate 源码做了独立审查，并完成以下修正：

- 手势改为严格“长按 350ms 后再移动超过 5px才拖动”；350ms 内明显移动只取消短按，不提前拖动，也不会移回原位后误开 Monitor；
- 增加 `settings-changed` 事件，使托盘锁定/解锁与角色窗口内的 React 状态同步；
- Worker 状态和设置都改为先注册事件监听，再读取初始快照，消除初始化竞态；
- Windows 设置文件改用 `ReplaceFileW` 原子替换，写入前 `sync_all`；失败时保留原文件；
- 设置目录解析失败不再静默回退到系统临时目录；
- 按 tauri-plugin-opener 2.5 的真实签名修正 Rust `open_url` 调用。

最终前端验证：类型检查通过、36/36 测试通过、生产构建通过。Tauri 依赖已经从 crates.io 成功下载；原生编译当前唯一已确认的环境阻塞是本机缺少 MSVC `link.exe`。因此源码已完成静态审查，但仍不能声称 Windows 原生运行验收通过。
