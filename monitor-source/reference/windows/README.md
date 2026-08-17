# DeepSeek Worker Monitor（Windows 版）

本机（仅 `127.0.0.1`）的 DeepSeek Worker 监视器：提供浅灰白 + 紫色 Codex 风格网页，
左侧显示真实 Worker 空状态，右侧为账户余额小卡（打开页面读取一次，之后仅手动刷新，
不做轮询）。任务历史与当前任务均为真实空状态，不包含任何假任务、重放按钮或演示模式。

## 文件

- `index.html` / `styles.css` / `app.js` — 前端外壳
- `monitor_server.py` — 本机 HTTP 服务：静态文件 + `GET /api/balance`
- `install-monitor.ps1` — 安装脚本（复制运行副本、注册当前用户计划任务、创建桌面快捷方式）
- `launch-monitor.vbs` — 无窗口启动入口（唤醒任务 → 轮询端口 → 打开默认浏览器）

## 安装（无需管理员）

1. 安装 Python 3.8+ 并加入 PATH。
2. 保存 DeepSeek API Key 到 Windows 凭据管理器（仅由你本人在本机执行，不要把 Key 发给任何 Agent）：

   ```powershell
   cmdkey /generic:codex-deepseek-api /user:deepseek /pass:<你的Key>
   ```

3. 运行安装脚本（不会需要管理员）：

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install-monitor.ps1
   ```

   脚本会把运行副本复制到 `%LOCALAPPDATA%\DeepSeekWorkerMonitor\runtime`，
   注册当前用户级计划任务 `DeepSeekWorkerMonitor`（登录时启动、失败自动重启，
   程序为 `pythonw.exe` / `pyw.exe` / `python.exe` 中可用的第一个），
   并在桌面创建“DeepSeek Worker Monitor”快捷方式。

## 使用

双击桌面快捷方式即可：无终端窗口，默认浏览器打开 `http://127.0.0.1:4174/`。
关闭浏览器后服务继续运行，再次双击快捷方式直接打开网页。

## 安全边界

- 服务端只允许 `--host 127.0.0.1`，其余 host 直接报错退出。
- 只提供静态文件与 `GET /api/balance`，其他 `/api/*` 返回 404。
- 校验 Origin（无 Origin 或与当前 Host 一致），不提供任何 CORS 头。
- 防 `..` 路径穿越，静态文件只允许白名单扩展名；所有响应带 `Cache-Control: no-store`。
- API Key 只通过 ctypes `CredReadW`/`CredFree` 从凭据管理器读取，
  不写入网页、配置、日志或任务参数；日志只记录通用事件。
- 上游超时、401、402、429、网络错误一律返回泛化错误，
  网页只显示“余额读取失败，请稍后点击刷新重试”。

## Worker 接入（后续）

本次交付保留“等待 Worker 连接”的真实空状态。后续由 Worker 写入本机事件源
（例如 `%LOCALAPPDATA%\DeepSeekWorkerMonitor\events.jsonl`）后，监视器再读取
真实事件并渲染当前任务与历史；在真实事件源接入前，前端不伪造任何进度。

## 卸载

```powershell
schtasks /Delete /TN DeepSeekWorkerMonitor /F
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\DeepSeekWorkerMonitor"
Remove-Item -Force "$env:USERPROFILE\Desktop\DeepSeek Worker Monitor.lnk"
```
