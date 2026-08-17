# DeepSeek 桌面小助手 第二阶段测试报告

日期：2026-08-06

## 一、环境

- Windows；Node v24.15.0；Rust stable 1.97.1（x86_64-pc-windows-msvc）；
- 无 MSVC `link.exe`/`cl.exe`，无法链接运行 Rust 测试；
- crates.io 与 npm registry 不可达；本机无 tauri/serde 依赖缓存；
- 前端依赖已存在于 `node_modules`，离线可完成 typecheck/test/build。

## 二、自动化验证结果

### 1. core cargo check（含全部测试代码）

```text
cargo check --offline --all-targets --manifest-path core/Cargo.toml
Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.34s
```

通过。`cargo test` 因缺少 MSVC 链接器无法执行（与第一阶段相同，如实记录）；
新增测试代码已随 `--all-targets` 完成编译检查。

### 2. 前端 typecheck

```text
npm run typecheck
> tsc --noEmit
```

通过，无类型错误。

### 3. 前端单元测试

```text
npm test  (vitest run --configLoader runner)
Test Files  4 passed (4)
Tests       36 passed (36)
```

新增 15 项（手势 8 项 + 设置 7 项），覆盖：

- 手势仲裁：350ms 内原地释放开 Monitor；≤5px 小幅移动仍算短按；移动 >5px 立即拖动
  且不再触发短按；按住 350ms 后移动触发拖动；拖动中移动不再产生决策；cancel 复位；
  非 idle 时 down 忽略；
- 设置：合法设置保留、损坏/错误版本/错类型回退默认、缺失字段默认值、默认位置
  （右下留 24px）、夹取边界（越界回夹并标记、小屏贴原点）；
- 既有覆盖：状态机全部转换、4 秒收尾、工作恢复、任务名清洗/60 字符截断、
  缺失任务名/时长的兜底文案。

### 4. 前端生产构建

```text
npm run build  (tsc --noEmit && vite build --configLoader runner)
✓ 50 modules transformed
dist/index.html + dist/assets/{三张 PNG, CSS, JS} 构建成功
```

通过，三张素材正常打包。

### 5. src-tauri 编译尝试（如实报告：未能编译）

```text
cargo check --offline --manifest-path src-tauri/Cargo.toml
error: no matching package named `serde` found
location searched: crates.io index
required by package `deepseek-desktop-pet v0.1.0 (…\src-tauri)`
note: offline mode (via `--offline`) can sometimes cause surprising resolution failures
```

原因：crates.io 不可达且本机无 tauri/serde/serde_json/tauri-plugin-opener 等依赖缓存，
依赖解析阶段即失败（exit 101）；另外本机也没有 MSVC 链接器，即便依赖可得也无法完成
链接级验证。因此 `src-tauri` 代码未经真实编译验证，报告中不声称其可编译。
已完成的替代校验：rustfmt 对全部新增/修改 Rust 文件解析与格式检查通过（exit 0）。

## 三、人工验收清单（未执行，留待真实环境）

以下为 Windows 运行验收项，本环境无法启动 Tauri WebView，均未执行：

1. 真实 Worker 进程出现时进入工作态，结束后 3–5 秒切休息态；
2. 状态源失败进入断线态；
3. 短按打开默认浏览器中的 Monitor；
4. 长按/移动可拖动且不误开 Monitor；
5. 锁定后角色交互全部失效、仍可原地解锁；
6. 重启后恢复位置与锁定状态；
7. 显示器拔出/DPI 变化后窗口仍可见（夹取逻辑已单测，运行行为待验）；
8. 关闭窗口隐藏到托盘，仅托盘“退出”终止进程；
9. 与花笺同处普通窗口之下、互不修改；
10. 托盘五项菜单与状态标题正常；
11. `prefers-reduced-motion` 下动画关闭；
12. 悬停气泡内容与真实状态一致且不显示假数据。

## 四、已知限制

- Rust 单元测试只完成编译检查（`cargo check --all-targets`），未链接执行；
- 前端测试环境为 node（无 jsdom），DOM 级交互（气泡显隐、按钮渲染）未做组件测试，
  相关逻辑已由纯函数测试覆盖；
- 托盘图标为代码生成的占位圆点，未接入产品图标资源。

## 五、Codex 最终复验（2026-08-06）

DeepSeek 第二阶段结束后，Codex 在非隔离工作区重新执行：

```text
npm run typecheck  -> 通过
npm test           -> 4 个文件、36/36 通过
npm run build      -> 通过，50 个模块及三张 PNG 均成功打包
cargo check --offline --all-targets --manifest-path core/Cargo.toml -> 通过
cargo fmt --all --manifest-path src-tauri/Cargo.toml -- --check     -> 通过
```

测试用例已随最终交互语义调整：只有按住达到 350ms 且移动超过 5px 才开始拖动；350ms 内移动超过阈值会永久取消本次短按资格，但可继续按住并在达到阈值时间后拖动。

在正常网络环境下，`src-tauri` 的 460 个依赖包已成功解析并下载。随后编译在 Rust 构建脚本链接阶段统一失败：

```text
error: linker `link.exe` not found
```

因此原报告中的“crates.io 不可达、依赖未缓存”已不再成立；当前唯一确认的原生构建阻塞是本机缺少 Visual C++ Build Tools/MSVC 链接器。由于项目约束禁止擅自安装系统软件，本轮没有安装它，也没有运行或替换任何现有程序。

Codex 还对本地已下载的 Tauri 2.11 与 tauri-plugin-opener 2.5 源码进行了 API 签名核对，并修正了 Rust 侧 `open_url` 调用。原生窗口、托盘、底层层级、DPI 与多显示器行为仍须在具备 `link.exe` 后进行人工验收。
