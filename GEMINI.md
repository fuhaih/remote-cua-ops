# Remote CUA Ops (`cua`) — Workspace Guide

## 1. 项目概览与架构

本项目作为**远程运维工作区**，底层核心为 **Computer-Use MCP Server (`remote-cua-ops`)**，通过 **VMware Workstation 无头虚拟机 (`nogui`)** 在后台运行 VPN、堡垒机、`mstsc`、`Xshell`、远控软件，**完全不占用宿主机鼠标、键盘与焦点**，同时直接暴露宿主机本地串口（COM）能力，并集中维护多现场的远程接入档案。

整体分为两层：
1. **宿主机 MCP Server（`host_mcp/`）**：Python 3.11+ (`uv` + `mcp` + `httpx` + `pyserial`)，通过 `vmrun.exe` 管理 VM 生命周期，通过 HTTP 调用虚拟机内 Worker（支持批量 GUI 动作、RDP 哨兵回传、大文件流式传输与 SHA256 校验），并直接访问宿主机串口。
2. **虚拟机 Worker Daemon（`vm_worker/`）**：零外部依赖的 PowerShell + 内嵌 C# (`NativeOps` + `CdpOps`) HTTP 服务，监听默认端口 `18765`，在交互式桌面会话中通过 `SendInput` / Win32 API 及浏览器原生 **Chrome CDP (`127.0.0.1:9222`)** 完成截屏（含坐标网格与局部裁剪）、窗口管理、批量动作与画面稳定检测、零截图网页/WebSSH 控制与静默文件上传、键鼠输入、剪贴板（文本与 FileDropList）、RDP 哨兵执行、文件流式收发、Shell 执行与日志读取。

---

## 2. 目录与核心文件地图

* `.agents/skills/remote-ops/`：**远程运维低 Token 标准 Skill（唯一真源）**，包含主指令 `SKILL.md` 及 `references/subagent-prompt.md`（子代理隔离密集截屏）、`references/one-way-clipboard-sop.md`（单向剪贴板现场 SOP）；本机可通过 Junction 挂载至 `~/.gemini/config/skills/remote-ops`（或 `~/.agents/skills/remote-ops`、`~/.claude/skills/remote-ops`）实现跨工作区全局生效与其他 Agent 共用。
* `config.json`：全局运行时配置（`vmrun_path`、`vmx_path`、`vm_ip`、`worker_port`、`worker_token`、`xshell_log_dir`、`request_timeout_sec`）。可通过环境变量 `REMOTE_CUA_CONFIG` 覆盖路径。
* `sites/`：**多现场远程运维档案库**（按客户/现场记录不同远程工具链路、登录入口、跳板机、业务服务器、数据库与实操 SOP）：
  * `sites/README.md`：全部现场总览索引表、维护规范与宿主机 ↔ 无头 VM 文件中转技巧。
  * `sites/_template.md`：新增现场的标准档案模板。
  * `sites/<site-slug>.md`：各现场具体运维档案（仅本地维护，默认由 `.gitignore` 排除，避免提交敏感信息）。
* `host_mcp/pyproject.toml`：Python 包配置（含 `dev` 组 `pytest`），入口脚本 `remote-cua-mcp = remote_cua_mcp.server:main`。
* `host_mcp/src/remote_cua_mcp/`：
  * `server.py`：MCP Server 主入口，注册全部 **31 个 MCP 工具**并转发请求到 Worker（全部 `httpx.Client(..., trust_env=False)` 显式绕过宿主机代理）：
    * 生命周期与人工接管：`vm_status`（挂 VPN 时 `vmrun` 无 IP 自动回退 `CONFIG["vm_ip"]` 并返回 `ip_source`）、`vm_start_nogui`、`vm_suspend`、`vm_snapshot`、`request_human_takeover`
    * 视觉与窗口：`vm_screenshot`（支持 `grid=True` 坐标网格与 `region=[x,y,w,h]` 局部 1:1 裁剪）、`vm_list_windows`、`vm_focus_window`
    * 键鼠与批量编排：`vm_click`、`vm_move`、`vm_drag`、`vm_scroll`、`vm_type_text`、`vm_paste_text`（支持 `ctrl+v` / `shift+insert` / `right_click` + 可选 `x, y`）、`vm_hotkey`、`vm_act_batch`（支持 `click/move/drag/scroll/focus_window/hotkey/type/paste/sleep/wait_settle` + 结尾自动截屏）
    * 剪贴板：`vm_clipboard_get`、`vm_clipboard_set`、`vm_clipboard_set_files`（STA 线程写入 `FileDropList`）
    * 命令、文件与日志：`vm_exec_shell`、`vm_rdp_exec`（自动包裹哨兵 + 右键粘贴执行 + 剪贴板轮询回传 + 单向剪贴板超时兜底截图）、`vm_upload_file`、`vm_download_file`（流式传输 + SHA256 一致性校验）、`vm_read_xshell_log`
    * 浏览器与 WebSSH 零截图控制（Chrome CDP）：`vm_cdp_launch`（默认隔离目录 `C:\cua_chrome_profile` 兼容 Chrome 136+，自动忽略自签名证书错误并放行弹窗，不干扰既有普通浏览器窗口）、`vm_cdp_tabs`（`list/new/activate/navigate/close`）、`vm_cdp_inspect`（提取可交互 DOM 元素、隐藏 `<input type="file">`、可见文本及 `xterm.js` WebSSH 终端缓冲区）、`vm_cdp_act`（批量支持 Vue/ElementUI 兼容 `fill`、`click`、`select`、WebSSH/Canvas 原生按键 `type`/`key`、`wait`、`eval`）、`vm_cdp_set_files`（`DOM.setFileInputFiles` 免系统文件对话框静默注入上传文件）
    * 宿主机本地串口：`serial_list_ports`、`serial_send_command`
  * `vm_manager.py`：封装 `vmrun.exe`（`is_running`、`start_nogui`、`open_gui`、`suspend`、`snapshot`、`get_ip`）。
  * `safety.py`：高危命令拦截（`check_command_safety`），保护 `vm_paste_text`、`vm_act_batch`（遍历所有 `type`/`paste` 步骤，任一步命中即整批拦截）、`vm_cdp_act`（遍历所有 `fill`/`type`/`eval` 步骤，任一步命中即整批拦截）、`vm_exec_shell`、`vm_rdp_exec`、`serial_send_command`。对 `Remove-Item -Recurse/-Force` 实行细粒度路径校验：仅当所有显式删除目标均落在 VM 暂存白名单前缀（`C:\cua_tmp\`、`C:\deploy_<id>`）且无 `..` / 变量展开 / 根通配时放行，其余全部高危规则维持严格拦截。
  * `serial_tools.py`：宿主机本地串口枚举（`list_serial_ports`）与命令收发（`send_serial_command`）。
* `host_mcp/tests/`：`pytest` 单元测试（`test_safety.py`、`test_server.py`）。
* `vm_worker/`（部署到虚拟机 `C:\cua_worker\`）：
  * `worker.ps1`：HTTP 控制服务与内嵌 C# `NativeOps` / `CdpOps`，处理 `/health`、`/screenshot`（支持 `grid` / `region`）、`/windows`、`/windows/focus`、`/mouse/*`、`/keyboard/*`、`/actions/batch`、`/clipboard`、`/clipboard/files`、`/rdp/exec`、`/file/upload`、`/file/download`、`/shell/exec`、`/log/tail`、`/cdp/launch`、`/cdp/tabs`、`/cdp/inspect`、`/cdp/act`、`/cdp/files`。
  * `setup_guest.ps1`：虚拟机初始化脚本（配置 `AutoAdminLogon`、禁用休眠/锁屏、放行防火墙端口、注册交互式自启计划任务）。
  * `register_autostart.ps1`：单独注册 `RemoteCUA-Worker` 计划任务并创建 `C:\xshell_logs`。
  * `start_worker.bat`：手动启动 Worker 脚本。

---

## 3. 关键约束与避坑指南

* **多现场运维先查档案**：接到具体现场的远程运维/排查/部署任务时，**先查阅 `sites/README.md` 及对应 `sites/<site-slug>.md`**，直接按已验证的远程链路与 SOP 操作；如涉及新现场或环境变更，完成后及时补录/更新档案。
* **长文本/脚本默认走文件传输**：正常情况下各现场为满足系统更新均支持拷入文件，**除非现场档案或用户明确说明“无法拷贝文件”，否则任何脚本、配置或长文本一律以文件传输方式拷入远端**（如宿主机经 `vm_upload_file` 传至 VM，再经 `vm_clipboard_set_files` (`SetFileDropList`) / WinSCP / 共享目录拷贝），禁止向远端控制台命令行直接粘贴长文本或 Base64 串；远端控制台仅粘贴简短的启动/执行命令。
* **坐标系统**：`vm_screenshot` 会按 `max_width` 缩放图片，但返回元数据中的 `screen_width` / `screen_height` 才是真实屏幕分辨率；开启 `grid=True` 或 `region=[x,y,w,h]` 时，标尺数值同样对应真实屏幕坐标。调用 `vm_click` / `vm_move` / `vm_drag` 时**必须使用真实屏幕坐标**，不要直接用缩放后图像像素坐标。
* **网络与代理**：宿主机请求 VM Worker（含流式上传/下载）必须保持 `httpx.Client(..., trust_env=False)`，防止宿主机全局 HTTP 代理劫持内网 VM IP 流量。
* **认证一致性**：`config.json` 中的 `worker_token` 与 `worker_port` 必须与虚拟机内 `worker.ps1` / 计划任务参数保持一致（HTTP 头 `Authorization: Bearer <token>`）。
* **高危命令二次确认**：新增任何执行命令或输入类工具，必须接入 `safety.py` 的 `check_command_safety()`，命中高危规则时默认拦截并返回 `blocked: True`，仅在用户明确批准后传入 `confirm_dangerous=True` 放行。
* **交互式桌面会话**：`worker.ps1` 必须在交互式用户会话（`LogonType Interactive`）下运行，否则截屏黑屏且 `SendInput` 无法作用于桌面窗口；`nogui` 模式下依赖 `AutoAdminLogon` 自动进入桌面。
* **平滑更新 Worker**：更新 VM 内 `C:\cua_worker\worker.ps1` 前必须先备份 `worker.ps1.bak`，在 VM 内通过语法与 C# `Add-Type` 校验后再替换，并通过延迟后台进程调用 `Stop-ScheduledTask` / `Start-ScheduledTask` 重启 `RemoteCUA-Worker`，严禁影响 VM 内运行中的 VPN / OSMS / `mstsc` 会话。
* **敏感信息**：`sites/` 档案与 `config.json` 仅用于本地运维工作区；向外分享文档或提交代码到公共/远程 Git 仓库前，务必脱敏或排除真实密码、Token 与生产 IP。

---

## 4. 常用开发与验证命令

* **启动宿主机 MCP Server**：
  ```powershell
  uv --directory host_mcp run remote-cua-mcp
  ```
* **运行单元测试**：
  ```powershell
  uv --directory host_mcp run pytest -v
  ```
* **同步/安装 Python 依赖**：
  ```powershell
  uv --directory host_mcp sync
  ```
* **虚拟机侧注册自启动**（在 Guest Windows 内以管理员运行）：
  ```powershell
  powershell -ExecutionPolicy Bypass -File C:\cua_worker\register_autostart.ps1
  ```

---

## 5. 演进维护约定

* 新增现场或变更现场远程信息时，同步更新 `sites/<site-slug>.md` 与 `sites/README.md` 索引表。
* 新增 MCP 工具、Worker 路由或高危拦截规则时，同步更新本文件的对应章节，保持总长度精简（控制在 24 KB 以内），使其持续作为项目的第一入口地图。
