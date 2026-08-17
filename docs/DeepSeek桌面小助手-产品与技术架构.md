# DeepSeek 桌面小助手：产品与技术架构

版本：0.1（待用户审阅）  
日期：2026-08-06  
阶段：架构设计，不代表已实施

## 1. 目标

构建一个独立的 Windows/Tauri 桌面小助手，用角色动作让用户一眼判断本机 DeepSeek Worker 是否正在执行真实任务。

小助手不嵌入、不修改以下现有系统：

- DeepSeek Worker；
- DeepSeek Worker Monitor；
- 花笺；
- Codex/GPT 默认模型及其配置；
- Windows 系统级配置。

小助手只读取本机已经存在的、经过过滤的 Worker 状态，不伪造任务，不接触或显示 API Key。

## 2. 已确认的产品决定

### 2.1 核心价值

- 首要价值是“一眼确认 Worker 是否正在干活”。
- 陪伴感服务于状态辨识，不能牺牲真实性。

### 2.2 三种可见状态

| 状态 | 真实含义 | 视觉 |
|---|---|---|
| 工作 | 已检测到真实 DeepSeek Worker 进程 | 蓝发鲸尾角色坐在电脑前打字，屏幕有轻微光效 |
| 休息 | 状态读取成功，且没有检测到 Worker 进程 | 角色趴着休息，带轻微呼吸起伏 |
| 断线 | 本机状态读取失败、超时或返回不可识别数据 | 独立疑惑姿态，头顶显示断线标志 |

排队、初始化、执行命令和等待工具返回，在现有数据源只能确认 Worker 进程仍存在时，统一归入“工作”。不得凭时间、动画或历史记录细分为来源没有提供的状态。

任务结束后不立即切图：进入 4 秒视觉收尾期（允许配置为 3–5 秒）。收尾期的摘要应显示“任务已结束，正在收尾”，不得继续宣称 Worker 正在运行。收尾结束后切换到休息态。

### 2.3 交互

- 未锁定时短按角色：使用 Windows 默认浏览器打开 `http://127.0.0.1:4174/`。
- 未锁定时长按角色后移动：拖动窗口。
- 长按阈值建议 350 ms；指针移动超过 5 个逻辑像素后进入拖动，避免误触打开 Monitor。
- 悬停角色：出现轻量摘要气泡；移开即消失。
- 摘要字段：状态、任务名称、运行时长。
- 锁定键平时隐藏，悬停时显示在角色角落。
- 锁定后禁止移动、短按打开 Monitor、任务摘要等角色交互；锁定键是角色窗口内唯一可交互例外，用于解锁。
- 不提供点击穿透。
- 角色尺寸固定，不允许用户缩放。

### 2.4 启动与退出

- 用户手动启动，不注册开机自启。
- 关闭主角色窗口时默认隐藏到托盘，避免误退出。
- 托盘提供：显示/隐藏、打开 Monitor、锁定/解锁、恢复默认位置、退出。
- 只有托盘“退出”或明确的退出命令真正终止应用。

### 2.5 花笺协作

- 小助手与花笺均处于桌面底层。
- 两者地位相同，不建立父子关系，不跨进程控制对方。
- 允许重叠，用户自行摆放；不自动避让，不强制调整 Z 顺序。
- 小助手不读取、修改或迁移花笺的任何设置。

## 3. 已核实的现有数据源

本机 Monitor 当前监听：

```text
http://127.0.0.1:4174/
```

已有只读状态接口：

```text
GET http://127.0.0.1:4174/api/worker-status
```

接口当前通过本机 WMI/CIM 查找命令行包含 `exec -p deepseek` 的 `codex.exe` 进程，返回经过过滤的数据：

```json
{
  "is_available": true,
  "active": true,
  "pid": 12345,
  "task_hint": "经过截断的本地任务提示"
}
```

空闲响应：

```json
{
  "is_available": true,
  "active": false
}
```

读取失败响应：

```json
{
  "is_available": false,
  "active": false
}
```

此接口不返回 API Key。桌面小助手禁止调用 `/api/balance`，禁止访问 Windows Credential Manager。

## 4. 总体架构

```mermaid
flowchart LR
    P["本机 DeepSeek Worker 进程"] --> M["现有 Monitor 状态过滤器"]
    M -->|"127.0.0.1 /api/worker-status"| A["Tauri Rust 状态适配器"]
    A --> S["状态机与收尾计时器"]
    S --> U["透明桌面角色窗口"]
    A --> T["任务名与运行时长摘要"]
    T --> U
    C["本地 UI 设置文件"] <--> A
    U -->|"短按"| B["默认浏览器中的 Monitor"]
```

推荐新建独立应用，而不是在现有三个项目中增加功能。建议工作目录：

```text
work/deepseek-desktop-pet/
```

建议技术栈：

- Tauri 2；
- Rust 原生后端；
- React + TypeScript 前端；
- CSS 动画或受控精灵帧动画；
- Tauri tray-icon；
- Tauri opener；
- Rust 侧 HTTP loopback 读取与 Windows 进程创建时间查询。

## 5. 模块划分

```text
deepseek-desktop-pet/
├─ src/
│  ├─ app/
│  │  └─ PetApp.tsx
│  ├─ components/
│  │  ├─ PetCanvas.tsx
│  │  ├─ HoverBubble.tsx
│  │  └─ LockButton.tsx
│  ├─ features/
│  │  ├─ worker-status/
│  │  │  ├─ types.ts
│  │  │  ├─ state-machine.ts
│  │  │  └─ use-worker-status.ts
│  │  ├─ interaction/
│  │  │  └─ pointer-gesture.ts
│  │  └─ settings/
│  │     └─ types.ts
│  └─ assets/
│     ├─ working/
│     ├─ resting/
│     └─ disconnected/
└─ src-tauri/
   ├─ src/
   │  ├─ lib.rs
   │  ├─ status_source.rs
   │  ├─ process_time.rs
   │  ├─ window.rs
   │  ├─ settings.rs
   │  └─ tray.rs
   └─ capabilities/
```

### 5.1 `status_source.rs`

职责：

- 每 2 秒读取一次 `GET /api/worker-status`；
- 仅允许固定的 loopback 地址，不接受用户输入 URL；
- 请求不携带 Cookie、Authorization、Referer 或任何凭据；
- 连接和总请求超时建议 1 秒；
- 严格校验 JSON 字段类型；
- 不记录响应正文或任务名称到日志；
- 不把上一次成功状态冒充为当前状态。

Tauri WebView 不直接 fetch 该接口。当前 Monitor 会校验浏览器 `Origin`，Tauri 页面直接请求可能收到 403；因此由 Rust 后端发起无 Origin 的 loopback 请求，再向前端发送过滤后的事件。

### 5.2 `process_time.rs`

现有接口没有运行时长。Rust 后端可使用响应中的 PID，只读查询该进程的创建时间：

- PID 仍存在且创建时间可读：`elapsed = now - creation_time`；
- PID 已消失：立即触发一次状态复查；
- 创建时间不可读：省略运行时长，不用轮询开始时间代替真实开始时间；
- 不读取进程环境变量、标准输入输出、文件句柄或凭据。

### 5.3 前端状态机

内部状态建议：

```ts
type PetState =
  | { kind: "working"; pid: number; taskName?: string; startedAt?: string }
  | { kind: "finishing"; endedAt: string }
  | { kind: "resting" }
  | { kind: "disconnected"; reason: "timeout" | "unavailable" | "invalid" };
```

转换规则：

```text
active=true                         -> working
working + active=false              -> finishing（4 秒）
finishing + 4 秒内 active=true      -> working
finishing + 4 秒结束                -> resting
非 working + active=false           -> resting
超时 / is_available=false / 非法数据 -> disconnected
任意状态 + 下一次有效 active=true   -> working
任意状态 + 下一次有效 active=false  -> resting（working 除外，先 finishing）
```

断线状态不复用休息图，以免把“未知”误报为“没有任务”。

### 5.4 任务名称与隐私

- `task_hint` 是唯一允许进入 UI 的任务文字来源。
- 归一化空白，移除控制字符，最多显示 60 个字符；超出以省略号结尾。
- 不持久化、不写日志、不写崩溃报告、不复制到剪贴板。
- 字段缺失时显示“DeepSeek Worker 正在执行任务”，不能猜测名称。
- 悬停气泡关闭时，DOM 中也不保留完整隐藏文本。

## 6. Windows/Tauri 窗口设计

参考花笺现有桌面磁贴实现，角色窗口使用：

```rust
WebviewWindowBuilder::new(...)
    .decorations(false)
    .transparent(true)
    .resizable(false)
    .always_on_top(false)
    .always_on_bottom(true)
    .shadow(false)
    .skip_taskbar(true);
```

关键约束：

- 固定为约 `240 × 240` 逻辑像素，视觉体量与 Codex 桌面宠物接近；最终可根据透明素材边界微调一次，但不暴露用户缩放。
- 窗口背景完全透明；只有角色、气泡和锁定键参与命中。
- 不启用点击穿透。
- 显示或重新创建窗口时再次应用 `always_on_bottom(true)`。
- 不在获取状态时抢焦点或改变窗口层级。
- 打开默认浏览器应由 Tauri opener 完成，固定 URL，不接收任务文本拼接。

Windows 的 `always_on_bottom` 只能保证位于普通窗口之下，并不等同于把窗口嵌入 Explorer 的 WorkerW/Progman。第一版沿用花笺已经采用的 Tauri 底层方式，不引入易碎的 Explorer 父窗口注入。

## 7. 拖动、短按与锁定

### 7.1 手势仲裁

1. `pointerdown` 记录时间和起点；
2. 350 ms 内释放且移动不超过 5 px：短按，打开 Monitor；
3. 达到 350 ms 且继续移动：调用窗口原生拖动；
4. 拖动结束不再触发短按；
5. 锁定时不启动以上手势。

### 7.2 锁定

- 未锁定：可短按、长按拖动、悬停摘要、点击锁定。
- 已锁定：角色本体不响应短按、拖动或摘要；悬停仅显示解锁键。
- 锁定键事件必须阻止冒泡，不能顺带打开 Monitor。
- 托盘仍可解锁，作为窗口控制失效时的恢复通道。

## 8. 位置记忆

持久化内容仅限 UI 设置：

```json
{
  "version": 1,
  "locked": false,
  "visible": true,
  "position": {
    "x": 1200,
    "y": 620,
    "monitor": "stable-monitor-id",
    "scaleFactor": 1.25
  }
}
```

规则：

- 只在拖动结束后防抖保存，不在每个鼠标移动事件写盘；
- 应用自身配置目录保存，原子替换，损坏时回退默认值；
- 启动时按显示器和 DPI 恢复逻辑位置；
- 原显示器不存在或位置完全不可见时，夹取到主屏工作区；
- 默认位置建议为主屏右下方、任务栏上方留出 24 px 边距；
- “恢复默认位置”只重置本应用位置，不动花笺。

## 9. 视觉资产契约

当前环境没有 Hatchpet skill，也没有可验证的“Codex 桌面宠物专用 skill”。不得在实现记录中声称使用了它。

现有参考素材：

```text
<Windows临时目录>\codex-clipboard-a734689b-5b85-4427-908e-8a38b8cb28a8.png
<Windows临时目录>\codex-clipboard-65d75f8d-74eb-4432-b781-41cd854d5063.png
```

第二张可作为休息态造型参考。第一张实际是站立角色，不是“坐在电脑前工作”，因此不能假称已满足工作态要求。

正式资产至少需要：

- `working`：坐在电脑前打字，屏幕微光循环；
- `resting`：趴着，轻微呼吸循环；
- `disconnected`：独立疑惑姿态，头顶断线标志；
- 所有素材透明背景、相同角色比例和统一锚点；
- 动画循环不造成窗口尺寸跳动；
- 支持 `prefers-reduced-motion`：关闭位移动画，只保留静态状态图。

代码实施可先接好三个资产槽位，但“正式完成”必须以用户认可的三态素材替换临时占位。若需要生成新素材，应单独使用当前可用的图像生成能力，并由用户视觉确认。

## 10. 托盘设计

菜单项：

```text
显示/隐藏小助手
打开 Worker Monitor
锁定位置 / 解锁位置
恢复默认位置
退出
```

- 不提供余额、API Key、模型切换或 Worker 控制命令。
- 托盘标题可展示粗粒度状态，但不得包含任务名称。
- 退出时停止轮询并保存最终窗口位置。

## 11. 安全边界

禁止事项：

- 不读取 Windows Credential Manager；
- 不调用 `/api/balance` 或 DeepSeek 外部 API；
- 不显示、记录或传递 API Key；
- 不修改 DeepSeek Worker、Monitor 或花笺源码；
- 不修改 Codex/GPT 模型配置；
- 不启动、停止或杀死 Worker；
- 不把进程存在以外的信息推断成细分执行阶段；
- 不发送任务内容到网络；
- 不加入遥测、自动更新、开机自启或全局快捷键；
- 不执行 Git push、发布或安装系统级软件。

## 12. 故障策略

| 故障 | UI 行为 |
|---|---|
| Monitor 未监听 4174 | 断线态，不沿用旧工作/休息状态 |
| 请求超过 1 秒 | 断线态；下一轮继续尝试 |
| JSON 字段不合法 | 断线态，不尝试宽松猜测 |
| Worker 在收尾期重新出现 | 立即回到工作态 |
| PID 创建时间不可读 | 工作态仍成立，但隐藏运行时长 |
| 默认浏览器打开失败 | 保持当前状态，显示短暂非阻塞提示 |
| 设置文件损坏 | 使用默认位置和未锁定状态，不覆盖其他应用配置 |
| 显示器拔出 | 将窗口夹取到主屏工作区内 |

## 13. 测试方案

### 13.1 Rust 单元测试

- 严格解析三类合法响应；
- 非法 JSON、缺字段和错类型进入断线；
- URL 固定为 loopback；
- 任务名控制字符清理与 60 字符截断；
- 设置文件版本、损坏回退和位置夹取；
- 不存在任何读取余额或凭据的代码路径。

### 13.2 前端单元测试

- 状态机所有转换；
- 4 秒收尾期和工作恢复；
- 短按/长按/拖动互斥；
- 锁定后仅解锁键可用；
- 悬停摘要出现和消失；
- 缺失任务名或运行时长时不展示假数据。

### 13.3 Windows 人工验收

第一版完成标准：

1. 真实 Worker 进程出现时进入工作态；
2. Worker 结束后 3–5 秒自然切换休息态；
3. 状态源失败时进入独立断线态；
4. 短按打开默认浏览器中的 Monitor；
5. 长按可拖动且不误开 Monitor；
6. 锁定后角色交互全部失效，仍可原地解锁；
7. 重启应用后恢复位置和锁定状态；
8. 与花笺同时运行时均位于普通窗口之下，互不修改；
9. 未读取或显示 API Key；
10. 未修改默认 GPT/Codex 模型。

## 14. DeepSeek 实施边界与阶段

DeepSeek 只在本架构经用户确认后执行，并限制在当前项目的 `work/deepseek-desktop-pet/` 中。

建议阶段：

1. 新建独立 Tauri 2 工程；
2. 先实现 Rust 状态适配器、严格 schema 与单元测试；
3. 实现前端状态机及测试；
4. 实现透明底层窗口、托盘、拖动、锁定和位置恢复；
5. 接入三个视觉资产槽位与动画降级；
6. 完成构建、自动化测试和 Windows 人工验收记录。

DeepSeek 不得：

- 修改本设计文件中的外部系统路径；
- 修改 `<Windows LocalAppData>\DeepSeekWorkerMonitor\`；
- 修改花笺工作副本或安装程序；
- 更改系统配置、权限、模型、凭据或默认浏览器；
- 自行生成或声称存在未经用户确认的正式角色素材；
- Git push、发布或安装。

## 15. 交付物

实施完成应产生：

```text
work/deepseek-desktop-pet/          新独立源码
outputs/DeepSeek桌面小助手-实施报告.md
outputs/DeepSeek桌面小助手-测试报告.md
```

实施报告必须明确区分：已实现、已自动验证、已人工验证、受素材或环境限制尚未验证。

## 16. 待用户最终确认

进入 DeepSeek 实施前只剩一个非代码门槛：正式工作态与断线态素材尚不存在。可选择：

1. 先让 DeepSeek 完成架构、状态和交互，使用明确标注的临时资产槽位，之后再制作正式视觉；
2. 先生成并确认三态视觉资产，再让 DeepSeek 一次性接入并完成。

推荐第 2 种，能够避免临时素材尺寸影响窗口命中区与动画实现。
