# DeepSeek 鲸鱼娘与 Worker Monitor：macOS 移植交接说明

## 目标

在 macOS 上原生重建当前 Windows 端的三部分能力：

1. DeepSeek Worker：固定使用隔离的 `deepseek` profile，模型为 `deepseek-v4-flash`，推理强度为 `max`；
2. 本机 Worker Monitor：仅监听 `127.0.0.1:4174`，展示真实 Worker 状态、任务、30 天历史及余额；
3. Tauri 桌面鲸鱼娘：工作、休息、断线三态，双击 Monitor、长按拖动、锁定、位置记忆、托盘/菜单栏退出。

不得修改默认 GPT/Codex 模型；不得把 API Key、Codex 对话正文或 Windows 本机运行数据复制到 Mac。

## 建议随包提供的源码

### A. `desktop-pet/`

复制 Windows 项目源码，但排除生成物：

- 根目录的 `package.json`、TypeScript/Vite/Vitest 配置、`index.html`、`.gitignore`、README；
- `src/` 全部，包括最终 PNG 资产与 CSS 动效；
- `core/` 的 `Cargo.toml`、`Cargo.lock`、`src/`；
- `src-tauri/` 的 `Cargo.toml`、`Cargo.lock`、`build.rs`、`tauri.conf.json`、`capabilities/`、`icons/`、`src/`。

排除：`node_modules/`、`dist/`、所有 `target/`、`src-tauri/gen/`、Windows `.exe`/NSIS 安装器、日志和临时文件。

### B. `monitor-source/`

从 Monitor 的最新“源码目录”复制：

- `monitor_server.py`
- `index.html`
- `styles.css`
- `app.js`
- `pet-working.png`
- `pet-resting.png`
- `pet-disconnected.png`
- `sleep-z.png`
- README

Windows 的 `install-monitor.ps1` 与 `launch-monitor.vbs` 可放入 `reference/windows/` 供理解安装语义，但 macOS 不得直接执行。

注意：源任务仍在修改 Monitor 动效；只在该任务完成并验收后制作最终归档。

### C. `deepseek-worker-skill/`

复制无备份、无运行数据的用户 skill 源码：

- `SKILL.md`
- `agents/openai.yaml`
- Windows Runner `scripts/run-deepseek-worker.ps1`，放入 `reference/windows/` 作为协议参考。

macOS 需要新增 `scripts/run-deepseek-worker.sh`，保持相同事件与调度协议：

- `POST /api/slots/acquire`
- `POST /api/events`
- `POST /api/slots/release`
- Monitor 不可用时写入本机 `pending/`；
- 事件字段、3 个全局槽位、同项目串行、不同项目可并行的语义保持一致；
- 调用 `codex exec -p deepseek`，不得改变默认 Codex profile。

### D. `docs/`

- 当前产品与技术架构文档；
- 当前最终实施/测试报告；
- Monitor 的任务历史与余额核算实施手册；
- 本交接说明。

## 严禁打包

- API Key、Windows Credential Manager 导出、macOS Keychain 导出；
- 整个 `~/.codex/config.toml` 或账号配置；
- Codex 的 `state*.sqlite`、任务 JSONL、对话正文；
- Monitor 的 `state.json`、`tasks.db`、`events.jsonl`、`pending/`、日志、余额快照；
- 桌宠的 `settings.json`、机器位置和显示器信息；
- Windows 安装器、编译缓存、`node_modules`、Rust `target`。

## macOS 必须重写/补齐的适配层

### 1. Worker Runner

- PowerShell `.ps1` 改为 POSIX shell/zsh `.sh`；
- `codex.exe` 搜索改为 Mac 上的 `codex` CLI 定位；
- `%LOCALAPPDATA%` 改为 `~/Library/Application Support/DeepSeekWorkerMonitor`；
- 保留 UTF-8、退出码、pending 事件、项目锁与 3 槽调度；
- skill 的调用命令同步改为 `.sh`。

### 2. Monitor 后端

- Windows Credential Manager `CredReadW` 改为 macOS Keychain；Key 只能由用户在 Mac 本机创建；
- WMI/CIM `Win32_Process` 和 `codex.exe` 检测改为 macOS `ps`/`sysctl`/libproc，仅匹配真实 `codex exec -p deepseek`；
- `OpenProcess/GetExitCodeProcess` 改为 `kill(pid, 0)`、libproc 或等价只读存活检查；
- Windows 数据目录改为 `~/Library/Application Support/DeepSeekWorkerMonitor`；
- Codex 本地状态库路径必须在 Mac 上重新探测，只读标题快照，不读取正文；
- 安装/启动从计划任务、VBS、快捷方式改为 LaunchAgent 或一个本地 `.app` 启动器；仍只绑定 loopback。

### 3. Tauri 桌宠

- Windows 原生单实例 Mutex 当前在非 Windows 是空实现；改用跨平台单实例插件或 macOS 原生方案；
- Windows 浏览器窗口标题枚举在 Mac 当前只会回退为新开 URL；要保留“已打开则前置”需设计 Mac 方案。避免依赖需要 Automation 权限的 AppleScript，除非用户明确接受；
- 非 Windows 的进程开始时间当前返回 unsupported；需用 macOS libproc/sysctl 补齐，否则悬停运行时长会缺失；
- 验证 `always_on_bottom` 在 Finder 桌面、多个 Space、Mission Control、全屏应用下的实际层级；必要时增加 macOS `NSWindow` level/collectionBehavior 适配；
- 透明窗口可能需要 Tauri 的 macOS private API 配置；本地分发可以接受，但不能误称为可上 Mac App Store；
- `skip_taskbar` 在 Mac 上不等于隐藏 Dock 图标；应使用 accessory/agent 应用语义，并保留菜单栏图标；
- 增加 `.icns`，构建 `.app` 和 `.dmg`；Windows `.ico`/NSIS 不可复用；
- 验证 Retina 缩放、不同坐标原点、多显示器位置恢复、睡眠唤醒和菜单栏行为。

### 4. 安装与签名

- Mac 本机构建需 Node/npm、Rust、Xcode Command Line Tools，以及 Tauri 所需系统依赖；
- 未签名 `.app` 只适合本机测试，可能触发 Gatekeeper；跨机器分发应使用 Developer ID 签名与 notarization；
- 第一轮应先做本机 debug `.app` 验收，再决定是否制作签名 `.dmg`。

## 可直接复用的部分

- React 组件、右键预览、失焦关闭菜单、锁定与手势状态逻辑；
- 三态最终 PNG、睡眠 ZZZ、工作矩阵雨和 CSS 动效；
- Rust 的 loopback HTTP 严格解析、状态机、任务槽数据模型、设置 schema 与位置夹取算法；
- Monitor 的 HTML/CSS/JS、事件模型、任务历史/费用分摊规则、30 天保留策略；
- 安全边界：只读真实状态、不伪造、不显示 Key、不改默认模型。

## macOS 验收条件

1. `codex exec -p deepseek` 的真实运行能在 3 秒左右反映为工作态；
2. 无任务显示休息，Monitor 不可用显示断线；任务结束后保留自然收尾；
3. 任务事件、3 槽调度、同项目排队、30 天历史均为真实数据；
4. 双击、长按拖动、锁定、位置记忆、菜单栏退出、单实例均可用；
5. 点击桌面或其他应用后右键预览菜单关闭；
6. Mac 重启、睡眠唤醒、切换 Space/显示器后窗口仍可找回；
7. Monitor 仍只监听 `127.0.0.1:4174`，Key 仅在 Mac Keychain；
8. 不读取或传输对话正文，不复制 Windows 历史，不改默认 GPT/Codex 模型。

## 建议实施顺序

1. 先在 Mac 单独配置并验证隔离的 `deepseek` profile；
2. 移植 Worker Runner 与 Monitor，确认 `/api/worker-status`、`/api/tasks`、槽位和事件；
3. 再构建 Tauri 桌宠，复用前端与资产；
4. 做 Mac 专属单实例、窗口层级、Dock/菜单栏和运行时长适配；
5. 本机验收通过后再制作 `.dmg`，最后再考虑签名/公证。

## 从零复现说明（交给 Mac Codex 执行）

以下命令是目标流程，不代表 Windows 源码可以原样运行。Mac Codex 应先完成前述平台适配，再逐步执行，不得跳过测试直接安装。

### 第 0 步：检查归档

1. 将最终归档复制到 Mac 并解压到一个普通项目目录；
2. 确认归档内只有 `desktop-pet/`、`monitor-source/`、`deepseek-worker-skill/`、`docs/`；
3. 搜索并确认不存在 Key、`state*.sqlite`、`tasks.db`、`events.jsonl`、`state.json`、日志、Windows `.exe`、`node_modules` 或 Rust `target`；
4. 阅读 `docs/` 后再实施，不直接运行 `reference/windows/` 中的脚本。

### 第 1 步：准备 Mac 构建环境

在 Mac 终端检查：

```zsh
uname -m
xcode-select -p
node --version
npm --version
rustc --version
cargo --version
python3 --version
codex --version
```

缺少 Xcode Command Line Tools、Node、Rust 或 Python 时，由用户确认后使用官方安装方式补齐。不要为了省事关闭 Gatekeeper、SIP 或全局安全策略。

### 第 2 步：在 Mac 本机创建 DeepSeek 凭据

API Key 不放进迁移包，也不发给 Codex。由用户在 Mac 终端本地输入并写入 Keychain：

```zsh
read -s "DEEPSEEK_KEY?DeepSeek API Key: "
echo
/usr/bin/security add-generic-password \
  -a deepseek \
  -s codex-deepseek-api \
  -w "$DEEPSEEK_KEY" \
  -U
unset DEEPSEEK_KEY
```

Monitor 和隔离 DeepSeek profile 可读取同一个 Keychain 项，但任何脚本都不得打印其值。

### 第 3 步：配置隔离 DeepSeek profile

不要替换整个 `~/.codex/config.toml`。Mac Codex 应在备份后，只合并以下非敏感 provider 配置，并用 Keychain 命令认证：

```toml
[model_providers.deepseek]
name = "DeepSeek"
base_url = "https://api.deepseek.com/"
wire_api = "responses"
supports_websockets = false
stream_idle_timeout_ms = 600000

[model_providers.deepseek.auth]
command = "/usr/bin/security"
args = ["find-generic-password", "-a", "deepseek", "-s", "codex-deepseek-api", "-w"]
refresh_interval_ms = 0
timeout_ms = 5000
```

在 `~/.codex/deepseek.config.toml` 中保持隔离配置：

```toml
model = "deepseek-v4-flash"
model_provider = "deepseek"
model_reasoning_effort = "max"
model_catalog_json = "/Users/<你的用户名>/.codex/deepseek.models.json"
```

归档应提供经过脱敏、仅含所需 DeepSeek 模型定义的 catalog 参考。Mac Codex 必须按本机 Codex 版本验证格式；不得用它覆盖默认模型目录。验证调用：

```zsh
codex exec -p deepseek \
  --sandbox read-only \
  --skip-git-repo-check \
  --color never \
  "只回复 profile-ok，不修改文件"
```

实际启动信息必须显示 `deepseek-v4-flash` 与 reasoning `max`。随后再检查普通 Codex 任务的默认模型未变化。

### 第 4 步：移植并启动 Monitor

Mac Codex 先完成 `monitor_server.py` 的 Keychain、进程探测、PID 存活、数据目录和 Codex 状态库路径适配，并运行后端自检。建议运行目录：

```text
~/Library/Application Support/DeepSeekWorkerMonitor/runtime
```

开发验收时先前台运行，便于看到错误：

```zsh
cd "<解压目录>/monitor-source"
python3 monitor_server.py --host 127.0.0.1 --port 4174
```

另开终端检查：

```zsh
curl --fail --silent http://127.0.0.1:4174/api/worker-status
curl --fail --silent http://127.0.0.1:4174/api/tasks
open http://127.0.0.1:4174/
```

通过后再创建用户级 LaunchAgent（推荐标识 `com.deepseek.worker-monitor`）或本地启动 `.app`。LaunchAgent 只能调用固定的 Python、固定脚本和 `127.0.0.1:4174`，运行数据写入 Application Support；不要把 Key 写进 plist。先用前台方式验收，最后才启用后台启动。

### 第 5 步：安装 macOS Worker skill

将适配后的目录放到：

```text
~/.codex/skills/deepseek-worker/
```

目录至少包含：

```text
SKILL.md
agents/openai.yaml
scripts/run-deepseek-worker.sh
```

并执行：

```zsh
chmod 700 ~/.codex/skills/deepseek-worker/scripts/run-deepseek-worker.sh
```

`SKILL.md` 中的执行入口必须从 PowerShell 改为 `.sh`。重新打开一个 Codex 任务，使新 skill 被发现。先执行一个只读小任务，确认 Monitor 依次收到 slot acquire、start event、end event、slot release，且页面显示真实中文任务名和耗时。

### 第 6 步：移植并调试鲸鱼娘

在 `desktop-pet/` 中安装依赖并跑纯逻辑测试：

```zsh
npm install
npm test
npm run build
cargo test --manifest-path core/Cargo.toml
```

完成 macOS 单实例、进程开始时间、窗口层级、透明窗口、Dock/菜单栏、浏览器恢复策略及 `.icns` 适配后启动开发版：

```zsh
npm run tauri -- dev
```

先在真实 Mac 桌面人工验收三态、拖动、锁定、右键菜单、失焦关闭、Monitor 打开和多显示器，再构建：

```zsh
npm run tauri -- build
```

本机架构产物通常位于 `src-tauri/target/release/bundle/macos/` 与 `dmg/`。只在需要同时支持 Intel 与 Apple Silicon 时，再安装两个 Rust target 并构建 universal 产物；不要默认增加构建复杂度。

### 第 7 步：安装与最终验收

1. 退出开发版，避免形成两个鲸鱼娘；
2. 将构建出的 `.app` 放入 `/Applications`；
3. 本机自建但未签名时，按 macOS 的“右键 → 打开”正常流程确认，不关闭 Gatekeeper；
4. 先启动 Monitor，再启动鲸鱼娘；
5. 做一项真实 DeepSeek Worker 小任务，观察工作 → 收尾 → 休息；
6. 停止 Monitor，确认进入断线；恢复 Monitor，确认回到真实状态；
7. 重启 App、切换 Space/显示器、睡眠唤醒后复验位置和单实例。

## 日常使用说明（macOS）

### 启动

1. 如果已安装 LaunchAgent，Monitor 会在登录后运行；否则先启动 Monitor 的本地 `.app`/脚本；
2. 在浏览器打开 `http://127.0.0.1:4174/` 可查看任务、历史和余额；
3. 从 `/Applications` 启动 DeepSeek Desktop Pet；鲸鱼娘本身仍为用户手动启动，不注册开机自启。

### 鲸鱼娘交互

- 工作态：显示坐在电脑前、屏幕光、打字与较亮较密的矩阵雨；下方最多三个真实任务时长；
- 休息态：趴着呼吸，三枚放大的像素 ZZZ 依次向右上漂浮；
- 断线态：仅显示生成的黑白角色原图与更明显但平滑的轻晃，不叠加头顶装饰；
- 双击角色：打开 Monitor；若 Mac 版没有可靠的浏览器前置能力，必须在说明中明确可能新开标签页；
- 长按后拖动：移动角色；短促移动不应只跟随一小段；
- 悬停：查看真实状态、任务名和耗时；
- 锁定：锁住位置和角色交互，锁按钮是唯一可解锁入口；
- 右键角色：临时预览三态，10 秒后恢复真实状态；点击鲸鱼娘窗口空白、桌面或其他应用时菜单关闭；
- 菜单栏图标：显示/隐藏、打开 Monitor、锁定/解锁、恢复默认位置、退出。

### DeepSeek Worker 使用

- 用户无需直接运行 Runner；在 Codex 中明确说“用 DeepSeek 做”，或在已有详细设计且任务为长程/重代码时，由 skill 调用；
- 每次调用仍固定隔离的 `deepseek` profile，`deepseek-v4-flash` / `max`；
- 默认最多 3 个并行，不同项目可并行，同一项目自动排队；
- Monitor 未运行时允许 Worker 继续，但必须把事件写入本机 pending，Monitor 恢复后再导入；
- 当前状态、任务名称、耗时和历史必须来自真实事件或进程，不得为了展示效果伪造。

### 退出与升级

- 关闭角色窗口只隐藏到菜单栏；使用菜单栏“退出”才真正结束；
- Monitor 可保持后台运行；若要停止，应使用对应 LaunchAgent/本地启动器提供的停止方式；
- 升级鲸鱼娘：退出旧 App，替换 `/Applications` 中的 `.app`，保留 Application Support 下本应用设置；
- 升级 Monitor：先停止服务，备份本机任务数据库，再替换 `runtime/` 源码并重启；不得用 Windows 的运行数据覆盖 Mac 数据；
- 升级 skill：替换 `SKILL.md`、agent 元数据和 `.sh` Runner，保留 Keychain 与 Codex 默认配置。

### 快速故障判断

- 网页打不开：检查 4174 端口和 Monitor 进程；
- 鲸鱼娘一直断线：先直接访问 `/api/worker-status`，区分 Monitor 离线与进程识别失败；
- Worker 在跑但显示休息：检查 Mac 进程命令行匹配是否识别 `codex exec -p deepseek`；
- 余额失败：检查 Keychain 项是否存在及 Monitor 是否有读取权限，不打印 Key；
- 出现两个鲸鱼娘：macOS 单实例适配未完成；
- 点击桌面菜单不消失：检查窗口失焦事件，而不是监听整个系统鼠标；
- 运行时长缺失：检查 libproc/sysctl 进程开始时间实现；
- 角色跑到普通窗口上方或在 Space 消失：检查 NSWindow level 与 collectionBehavior。

## Suggested skills

- `deepseek-worker`：仅在本交接说明确认后，用于多文件、长程 macOS 移植；必须在 Mac 上固定 `deepseek-v4-flash` / `max`。
- `diagnose`：用于 macOS 窗口层级、Keychain、LaunchAgent、进程识别或打包故障。
- `handoff`：再次切换任务或机器前更新本交接说明，且持续去除密钥和本机数据。
