# DeepSeek Desktop Pet“小而美”渐进式重构计划

> **For Hermes:** 按任务逐项执行；每阶段必须通过测试和人工验收后才能进入下一阶段。未经用户要求，不提交 Git、不推送、不扩大改动范围。

**目标：** 在不改变桌面宠物现有功能和视觉效果的前提下，清理死代码、缩小核心文件、明确模块职责，让后来的人能快速看懂“状态从哪里来、如何显示、窗口如何管理、更新如何接管”。

**架构原则：** 保留现有三层结构：`core` 负责纯业务逻辑，`src-tauri` 负责系统窗口和生命周期，`src` 负责 React 展示。只拆真实过大的文件，不新增 service/factory/manager 等抽象层，不更换框架，不推倒重写。

**技术栈：** Rust、Tauri 2、React 19、TypeScript、Vitest。

**依据报告：** `CODE-REVIEW-REPORT.md`

---

## 一、什么叫“小而美”

对本项目而言，验收标准不是“文件越多越好”，而是：

1. **入口清楚**：打开 `src-tauri/src/lib.rs`，能在几分钟内看明白应用启动了哪些模块。
2. **一个文件做一类事**：窗口、命令、状态中继、更新接管不混在同一大文件里。
3. **状态流简单**：Monitor 状态 → Rust 轮询 → Tauri 事件 → React 状态机 → 宠物视觉，一条主线可追踪。
4. **装饰与业务分离**：矩阵雨、动画、预览属于视觉；Worker 状态、任务信息属于业务，彼此不绑死。
5. **不为抽象而抽象**：没有真实重复或职责混杂，就不额外造层。
6. **核心行为有测试**：断线容忍、菜单复用、自动更新、矩阵列长度等关键行为不能靠人工记忆。
7. **每一步可回退**：每阶段只处理一个主题，测试通过后再继续。

---

## 二、不能改变的行为契约

以下内容是重构红线：

1. `core/src/status_source.rs` 继续严格解析 Monitor v1/legacy 状态，不扩大字段读取范围。
2. `core/src/poller.rs` 连续 3 次失败才断线；短暂阻塞时保留上一次有效状态。
3. `src-tauri/src/single_instance.rs` 保留 macOS `flock` 与 `FD_CLOEXEC`，防止新实例继承旧锁。
4. 自动更新继续每 15 秒检查已安装二进制是否被替换，并正常保存状态后接管。
5. `preview-menu` 窗口继续复用：失焦 `hide`，不能恢复成 `close` 后反复重建。
6. `src-tauri/capabilities/default.json` 必须同时授权 `pet` 和 `preview-menu`。
7. 矩阵雨只变化字符；每列字符数量、绿光、扫描线和动画保持不变。
8. 右键视觉预览仍为 10 秒临时效果，不修改真实 Worker 状态。
9. 窗口位置、可见性、锁定状态继续正常保存，更新时不得再次写成错误的 `visible: false`。
10. Monitor/Hermes 状态接入与现有 API 路径不变。

---

## 三、每阶段统一质量门

每完成一个阶段，必须运行：

```bash
npm run typecheck
npm test
cargo fmt --all -- --check
cargo test --offline --manifest-path core/Cargo.toml
cargo test --offline --manifest-path src-tauri/Cargo.toml
cargo check --offline --manifest-path src-tauri/Cargo.toml
```

预期：

- TypeScript 类型检查通过。
- 前端 97 个现有测试全部通过（若新增测试，数量只增不减）。
- core 现有 57 个测试全部通过。
- src-tauri 现有 9 个测试全部通过。
- `cargo check` 不出现新警告；阶段 1 后应清除当前 3 个死代码警告。

每个阶段还要做人工检查：

- 宠物窗口可见，位置和设置保留。
- Monitor 工作时显示工作态，休息时显示休息态。
- 短暂刷新余额时不闪成断线。
- 右键菜单可重复打开，点窗口外能关闭，菜单不被宠物窗口截断。
- 点击工作/休息/断线预览能生效并在 10 秒后恢复。
- 直接替换 `.app` 后旧实例能自动退出并由新版接管。

---

## 四、分阶段实施

### 阶段 0：建立基线，不改业务代码

**目的：** 确认当前源码、已安装 app 和测试状态，避免把已有改动误当重构问题。

**只读检查：**

- `git status --short`
- `git diff --stat`
- `git diff -- src core/src src-tauri/src src-tauri/capabilities`
- 运行“三、统一质量门”全部命令。
- 记录当前测试数量、编译警告和已安装应用 PID。

**产物：** 一份简短基线记录，列出当前未提交修改和测试结果。

**停止条件：** 任一现有测试失败时，不开始重构；先判断失败是否为当前基线问题。

---

### 阶段 1：清理死代码与编译警告

**目的：** 先做最小、最确定的整理，让编译输出干净。

**文件：**

- 修改：`core/src/poller.rs`
- 修改：`src-tauri/src/browser_window.rs`
- 可能修改：对应测试文件或同文件测试模块

**步骤：**

1. 追踪 `StatusPoller.last_ok`、`thread_last_ok` 的所有读写。
2. 若确认外部没有读取结构体字段，删除无用字段，只保留线程内部为失败容忍所需的快照；不得删除“失败时沿用上次成功快照”的行为。
3. 追踪 `MONITOR_TITLE_SUBSTR` 与 `title_matches`；若没有调用者，删除二者及仅为它们存在的测试。
4. 运行统一质量门。

**验收：** `cargo check` 不再出现这 3 个警告；断线容忍测试仍通过。

**风险：** 误把 `last_ok` 的行为和字段混为一谈。删除字段可以，删除失败容忍快照不可以。

---

### 阶段 2：把 `src-tauri/src/lib.rs` 变成清晰入口

**目的：** 将 555 行主文件缩成“应用装配说明书”，先解决最影响可读性的文件。

**建议结构：**

```text
src-tauri/src/
├── lib.rs              # AppState + run() + 模块装配
├── commands.rs         # Tauri invoke commands
├── status_relay.rs     # WorkerSnapshot → 前端事件、tray 更新
├── update_handoff.rs   # 退出信号监听、二进制替换检测、自动接管
├── window.rs           # 保持现有职责
├── single_instance.rs  # 保持现有职责
└── ...
```

**文件：**

- 创建：`src-tauri/src/commands.rs`
- 创建：`src-tauri/src/status_relay.rs`
- 创建：`src-tauri/src/update_handoff.rs`
- 修改：`src-tauri/src/lib.rs`
- 移动/保留测试：对应模块内的 `#[cfg(test)]`

**拆分边界：**

1. `commands.rs`：`latest_status`、`task_slots`、`get_settings`、`set_locked`、`set_visible`、`open_monitor_if_absent`、`open_preview_menu`。
2. `status_relay.rs`：`snapshot_to_event`、`tray_tooltip`、`relay_worker` 以及事件负载测试。
3. `update_handoff.rs`：退出信号监听与每 15 秒二进制替换检测；公开一个 `spawn_update_watchers(app)`。
4. `lib.rs`：只保留共享 `AppState`、少量设置/窗口生命周期辅助函数、`run()` 装配。

**约束：**

- 不引入 trait、manager、service 容器。
- 不修改命令名称、事件名称或前端调用参数。
- 自动接管逻辑必须原样保留 `FD_CLOEXEC` 相关契约。

**验收：**

- `lib.rs` 目标控制在约 250–320 行；不是硬指标，以职责清楚为准。
- 统一质量门全部通过。
- 人工完成一次 `.app` 直接替换接管测试，确认 PID 发生变化且 `visible: true`。

**回退方式：** 只回退本阶段新增模块和 `lib.rs` 的搬移，不影响阶段 1。

---

### 阶段 3：拆分 `core/src/status_source.rs`

**目的：** 将 1,109 行“请求 + 解析 + 测试”拆成容易理解的状态源模块。

**建议结构：**

```text
core/src/status_source/
├── mod.rs       # 对外类型和 StatusSource 入口
├── fetch.rs     # HTTP 请求、超时、v1 → legacy 回退
├── parse.rs     # 严格 JSON 解析、白名单字段、状态转换
└── tests.rs     # 模块级行为测试
```

**文件：**

- 删除/转换：`core/src/status_source.rs`
- 创建：`core/src/status_source/mod.rs`
- 创建：`core/src/status_source/fetch.rs`
- 创建：`core/src/status_source/parse.rs`
- 创建：`core/src/status_source/tests.rs`
- 可能修改：`core/src/lib.rs`（仅模块声明方式）

**步骤：**

1. 先列出该模块当前对外导出的类型和函数；重构后导出路径必须兼容。
2. 只搬移代码，不重写解析算法。
3. 把网络请求与 JSON 解析之间的参数/返回值保持为简单数据，不新增泛型抽象层。
4. 移动测试后先运行 status_source 相关测试，再运行全部 core 测试。

**验收：**

- v1 正常路径、legacy 回退、非法 JSON、超时、无 PID 工作态全部保持。
- 外部调用文件无需大面积改 import。
- 单个实现文件尽量不超过 350 行；测试文件可更长。

**主要风险：** 在搬移时放宽了严格解析或改变 fallback 顺序。必须以现有测试为准，不“顺便优化协议”。

---

### 阶段 4：收拢右键菜单与视觉预览逻辑

**目的：** 让 `PetApp.tsx` 只负责页面装配，不直接包含系统菜单的 IPC 细节。

**建议结构：**

```text
src/features/interaction/
├── use-visual-preview.ts       # 保留 10 秒预览状态
├── use-preview-menu.ts         # 新：右键命中、Tauri 菜单打开、事件监听
├── preview-menu-dismiss.ts     # 浏览器 fallback 关闭规则
└── ...
```

**文件：**

- 创建：`src/features/interaction/use-preview-menu.ts`
- 修改：`src/app/PetApp.tsx`
- 修改/新增测试：`src/features/interaction/use-preview-menu.test.tsx`（若现有测试设施适合）
- 保留：`src/components/PreviewMenuWindow.tsx`

**边界：**

- hook 负责：命中检测、Tauri `open_preview_menu` 调用、`preview-selected` 监听、浏览器 fallback 菜单坐标。
- `PetApp.tsx` 负责：传入 locked 状态、接收菜单状态和选择回调、渲染组件。
- 不把窗口创建逻辑移到前端；系统窗口仍属于 Rust/Tauri 层。

**验收：**

- `PetApp.tsx` 变得更像装配文件，不追求极端短小。
- 右键菜单可连续打开至少 5 次。
- 菜单靠屏幕四角都不被截断。
- 点击桌面/其他窗口立即隐藏。
- 三种预览均生效，10 秒后恢复真实状态。

---

### 阶段 5：评估 `task_slots.rs`，只在有真实收益时拆

**目的：** 避免为“文件行数”过度设计。

**文件：** `core/src/task_slots.rs`

**决策标准：**

- 若实现代码与测试混在一起导致导航困难，只把测试移到 `task_slots/tests.rs`。
- 若请求和解析各自形成明确、独立的逻辑块，再拆 `fetch.rs` / `parse.rs`。
- 若拆分会制造大量只被调用一次的薄包装函数，则保持现状。

**验收：** 职责更清楚，而不是单纯文件数量增加。

---

### 阶段 6：统一格式与维护说明

**目的：** 防止整理后重新变乱。

**文件：**

- 修改：项目脚本或 CI 配置（仅在仓库已有对应机制时）
- 修改：`README.md` 或创建短小的 `ARCHITECTURE.md`

**内容：**

1. 文档用一张短流程描述状态链：Monitor → core poller → Tauri relay → React state machine → PetCanvas。
2. 记录两个窗口 label：`pet`、`preview-menu`，以及 capabilities 同步要求。
3. 记录自动更新的三个关键点：二进制自检、退出信号、`FD_CLOEXEC`。
4. 增加或记录 `cargo fmt --all -- --check`、TypeScript typecheck、完整测试命令。

**约束：** 文档保持短小，不写成重复代码的百科全书。

---

## 五、不建议做的事

1. 不重写整个项目。
2. 不把 React 改成其他框架。
3. 不引入全局状态库；当前状态规模不需要 Redux/Zustand。
4. 不给每个动作都创建 service/manager/factory。
5. 不用 serde_json 重写 core 的自研严格 JSON 解析器，除非另有明确依赖策略决定。
6. 不因为追求短文件把一个简单流程拆成十几个薄模块。
7. 不在结构重构期间修改视觉、刷新间隔、费用逻辑或 Monitor API。
8. 不在未通过阶段测试时继续叠加下一阶段。

---

## 六、推荐执行顺序与风险

| 阶段 | 内容 | 收益 | 风险 | 是否推荐立即做 |
|---|---|---:|---:|---|
| 0 | 建立基线 | 高 | 极低 | 是 |
| 1 | 清理警告 | 中 | 低 | 是 |
| 2 | 拆 Tauri 主入口 | 很高 | 中低 | 是 |
| 3 | 拆状态源 | 高 | 中 | 是，阶段 2 稳定后 |
| 4 | 收拢前端菜单 hook | 中 | 中 | 是，单独阶段 |
| 5 | 评估 task_slots | 低到中 | 中 | 可选 |
| 6 | 格式与架构说明 | 中 | 低 | 最后做 |

**建议默认范围：** 完成阶段 0–4 与 6；阶段 5 根据实际代码阅读结果决定，不强拆。

---

## 七、最终验收

最终版本必须满足：

- 全部自动测试通过，数量不低于当前基线。
- `cargo check` 无死代码警告。
- `src-tauri/src/lib.rs` 成为清晰入口，更新/中继/命令各有明确文件。
- `core/status_source` 的请求和解析边界清楚。
- `PetApp.tsx` 不直接承载全部右键系统窗口细节。
- 现有矩阵雨、状态显示、菜单预览、断线容忍、设置保存、自动更新全部人工验收通过。
- 不新增不必要依赖。
- 不提交、不推送，除非用户另行要求。
