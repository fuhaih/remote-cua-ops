# Remote CUA Ops (`cua`) — Workspace Guide

## 1. 项目概览与架构

本项目作为**远程运维工作区**，底层核心为 **Computer-Use MCP Server (`remote-cua-ops`)**，通过 **VMware Workstation 无头虚拟机 (`nogui`)** 在后台运行 VPN、堡垒机、`mstsc`、`Xshell`、远控软件，**完全不占用宿主机鼠标、键盘与焦点**，同时直接暴露宿主机本地串口（COM）能力，并集中维护多现场的远程接入档案。

整体分为两层：
1. **宿主机 MCP Server（`host_mcp/`）**：Python 3.11+ (`uv` + `mcp` + `httpx` + `pyserial` + `rapidocr` + `onnxruntime-directml`/`onnxruntime` + `pillow`)，通过 `vmrun.exe` 管理 VM 生命周期，内置**懒加载离线 RapidOCR ONNX 引擎**（Windows 支持 DirectML GPU 自动加速与 CPU 平滑回退、暗色终端放大反色增强 + 真实屏幕坐标映射，消除“截屏落盘 → 二次 `read_file` 读图税”），通过 HTTP 调用虚拟机内 Worker（支持批量 GUI + 宿主机 OCR 分段编排、RDP 哨兵回传、大文件流式传输与 SHA256 校验、Worker 脚本哈希防漂移检测），并直接访问宿主机串口。
2. **虚拟机 Worker Daemon（`vm_worker/`）**：零外部依赖的 PowerShell + 内嵌 C# (`NativeOps` + `CdpSession` + `CdpOps`) HTTP 服务，监听默认端口 `18765`，在交互式桌面会话中通过 `SendInput` / Win32 API 及浏览器原生 **Chrome CDP (`127.0.0.1:9222`)** 完成截屏（含坐标网格、局部裁剪、灰度压缩与未变化帧跳过）、窗口与 `#32770` 原生文件框直填、全局输入锁保护下的限时保活（`KeepAlive`）、桌面运行时状态便签（`session_state`）、零截图网页/WebSSH 控制（同源 `iframe` + `shadowRoot` 穿透、动态 `FileChooser` 拦截上传、Browser 级静默下载接管）、键鼠输入、剪贴板（文本与 FileDropList）、RDP 哨兵执行、文件流式收发、Shell 执行与日志读取。

---

## 2. 目录与核心文件地图

* `.agents/skills/remote-ops/`：**远程运维低 Token 标准 Skill（唯一真源）**，包含主指令 `SKILL.md` 及 `references/subagent-prompt.md`（子代理隔离密集截屏与跨阶段便签接力）、`references/one-way-clipboard-sop.md`（单向剪贴板现场 SOP）、`references/linux-domestic-db-playbooks.md`（国产化 Linux + UXDB/Vastbase 实战手册）。
* `config.json`：全局运行时配置（`vmrun_path`、`vmx_path`、`vm_ip`、`worker_port`、`worker_token`、`xshell_log_dir`、`request_timeout_sec`）。可通过环境变量 `REMOTE_CUA_CONFIG` 覆盖路径。
* `sites/`：**多现场远程运维档案库**（`sites/README.md` 索引、`sites/_template.md` 模板及 `.gitignore` 排除的各现场 `sites/<site-slug>.md` 档案）。
* `host_mcp/pyproject.toml`：Python 包配置（v0.4.0），入口脚本 `remote-cua-mcp = remote_cua_mcp.server:main`。
* `host_mcp/src/remote_cua_mcp/`：
  * `server.py`：MCP Server 主入口，采用模块级持久 HTTP/1.1 连接池（显式 `trust_env=False` 绕过宿主机代理），注册全部 **39 个 MCP 工具**并转发请求到 Worker：
    * 生命周期、防漂移、保活与便签：`vm_status`（挂 VPN 自动回退 `CONFIG["vm_ip"]`，比对 `script_sha256` 返回 `worker_drift`、`ocr_runtime`、`fast_brain_enabled`、`live_monitor` 哨兵告警摘要；若 Worker 支持 `frame_stream_sse` 自动挂载 Level-0 静默元数据流）、`vm_start_nogui`、`vm_suspend`（自动关闭保活、哨兵与 SSE 流）、`vm_snapshot`、`request_human_takeover`、`vm_keepalive`（限时闲置鼠标微移保活）、`vm_session_state`（`get/merge/set/clear` 跨阶段桌面便签）
    * 视觉、宿主机离线 OCR、脏区增量感知与窗口：`vm_screenshot`（支持 `grid`、`region`、`grayscale`、`skip_if_unchanged`、`dirty_only`/`since_seq` 及 `ocr=True, ocr_boxes=False, include_image=False` 单回合纯文本返回）、`vm_wait_screen_change`（基于 Worker 后台 GDI+ `LockBits` 脏矩形监测 + Worker 前置时钟/光标去噪 + `max_coalesce_ms` 防抖上限 + 局部 GPU OCR）、`vm_live_ocr_log`（按需开启、带 TTL 与硬限流的局部终端增量去重 OCR 日志）、`vm_sentinel`（按需开启、带热点防抖退避与 TTL 的后台掉线/顶号/拦截哨兵）、`vm_list_windows`、`vm_focus_window`
    * 键鼠与智能批量编排：`vm_click`、`vm_move`、`vm_drag`、`vm_scroll`、`vm_type_text`、`vm_paste_text`、`vm_hotkey`、`vm_act_batch`（支持 `click/move/drag/scroll/focus_window/hotkey/type/paste/sleep`、局部 `wait_settle`、Win32 `#32770` 原生框直填 `fill_file_dialog`，以及事件驱动/脏区 GPU OCR 的 `wait_text` 与 `click_text`）
    * 剪贴板：`vm_clipboard_get`、`vm_clipboard_set`、`vm_clipboard_set_files`（STA 线程写入 `FileDropList`）
    * 命令、文件与日志：`vm_exec_shell`、`vm_rdp_exec`、`vm_upload_file`、`vm_download_file`（流式传输 + SHA256 一致性校验）、`vm_read_xshell_log`
    * 浏览器与 WebSSH 零截图控制（Chrome CDP）：`vm_cdp_launch`（隔离目录 `C:\cua_chrome_profile`）、`vm_cdp_tabs`（支持 `include_iframes=True` 枚举跨源 OOPIF）、`vm_cdp_inspect`（自动穿透同源 `iframe` 与 `shadowRoot`，提取交互元素、隐藏 `<input type="file">` 与 `xterm.js` 终端文本）、`vm_cdp_act`、`vm_cdp_set_files`（支持静态文件框及 `trigger_selector`/`trigger_text` 动态 `FileChooser` 拦截静默上传）、`vm_cdp_download`（Browser 级 `setDownloadBehavior` 静默下载与 SHA256 收敛等待）
    * 通用入口模板、自愈回放与快慢双脑：`vm_connect_site`（内置 `web_portal`/`vpn_client`/`rdp_mstsc`/`remote_desktop` 通用模板 + 脱敏回放缓存 `.cache/playbooks/` + 界面改版平滑回退主 Agent 自愈 + 2FA/顶号/高危词 Fail-Safe 硬熔断）、`vm_run_gui_goal`（默认关闭、显式配置启用，支持 OpenAI 兼容视觉端点、事件驱动 + 滑动窗口 ≤2 帧、`allowed_region` / `safety.py` / Fail-Safe 三重熔断）
    * 宿主机本地串口：`serial_list_ports`、`serial_send_command`
  * `frame_stream.py`：宿主机侧脏矩形二层语义去抖（过滤托盘时钟/闪烁光标）、事件订阅钩子注册表与事件驱动长轮询封装。
  * `live_monitor.py`：静默 SSE 元数据长连接订阅器（`GET /frame/stream`，默认 Level-0 零拉图零 OCR）、高频热点区域自退避器（`HotspotBackoffTracker`，免疫任务管理器/监控曲线）、按需局部终端行级去重 OCR 日志（`vm_live_ocr_log`）与后台掉线哨兵（`vm_sentinel`），全程宿主机本地消化、零主动大模型调用。
  * `site_connect.py`：通用入口模板编译、凭据自动脱敏回放缓存（绝不落盘明文密码）、Fail-Safe 关键词检测与回放执行引擎。
  * `fast_brain.py`：可插拔 OpenAI 兼容视觉快脑抽象（内网隐私护栏 + 滑动窗口 ≤2 帧 + 动作前安全校验）。
  * `ocr_engine.py`：宿主机懒加载离线 RapidOCR ONNX 封装（支持 `config.json` 中 `ocr_device: auto|dml|cuda|cpu`、`ocr_device_id`、`ocr_model_size: tiny|small|medium` 可配置 GPU 加速与 CPU 自动回退、暗色小字 2x 放大反色增强、屏幕绝对坐标逆映射、合并行水平字符比例插值定位、标准输出静默保护 `stdio`）。
  * `vm_manager.py`：封装 `vmrun.exe` 生命周期操作。
  * `safety.py`：高危命令拦截（`check_command_safety`）与 VM 敏感路径守卫（`check_vm_file_path`）。保护所有命令/键鼠输入工具及文件读写/注入工具（拦截未授权触碰 `C:\cua_worker`、`C:\cua_chrome_profile`、系统注册表配置单元、浏览器凭据与 `.ssh` 私钥）。
  * `serial_tools.py`：宿主机本地串口枚举与命令收发。
* `host_mcp/tests/`：`pytest` 单元测试（`test_safety.py`、`test_ocr_engine.py`、`test_server.py`、`test_v04_features.py`）。
* `vm_worker/`（部署到虚拟机 `C:\cua_worker\`）：
  * `worker.ps1`：HTTP 控制服务与内嵌 C# `NativeOps`（含后台 GDI+ `LockBits` 脏区帧监控 `FrameMonitor`）/ `CdpSession` / `CdpOps` / `WorkerHttpHost`（ThreadPool 并发只读路由，确保 `/health`、`/frame/*`、`/session/state`、`/windows`、`/screenshot` 不被耗时动作阻塞），处理全部 REST 路由。

---

## 3. 关键约束与避坑指南

* **多现场运维先查档案**：操作前先读 `sites/README.md` 与 `sites/<site-slug>.md`；环境变更及时回写档案。
* **长文本/脚本默认走文件传输**：除非现场明确无法传文件，否则所有脚本/配置一律经 `vm_upload_file` + `vm_cdp_set_files` / `vm_clipboard_set_files` / `scp` 传输，严禁往远端控制台粘贴大段文本或 Base64。
* **消灭双回合读图税**：读取 `<canvas>` 终端或单向剪贴板输出时，优先使用 `vm_screenshot(region=..., ocr=True, include_image=False)` 或 `vm_act_batch` 的 `wait_text` / `click_text`，1 回合直接拿纯文本，避免落盘图片再调 `read_file`。
* **坐标系统**：所有点击/拖拽及 OCR 词框坐标均对应真实屏幕分辨率 `screen_width x screen_height`，切勿使用缩放后图片像素坐标。
* **网络、代理与安全红线**：`httpx.Client(..., trust_env=False)` 必须保持；Chrome CDP 仅绑定 `127.0.0.1`；所有输入/执行/文件注入类新能力必须接入 `safety.py`。
* **平滑更新 Worker**：先将新版上传至 `C:\cua_tmp\`，在 VM 内备份 `C:\cua_worker\worker.ps1.bak` 并通过独立 `powershell -NoProfile` 完成 AST + C# `Add-Type` 预编译校验后再覆盖，通过延迟后台进程重启 `RemoteCUA-Worker` 计划任务，严禁中断在连 VPN / 堡垒机会话。

---

## 4. 常用开发与验证命令

* **启动宿主机 MCP Server**：`uv --directory host_mcp run remote-cua-mcp`
* **运行单元测试**：`uv --directory host_mcp run pytest -v`
* **同步 Python 依赖**：`uv --directory host_mcp sync`
* **虚拟机侧注册自启动**：`powershell -ExecutionPolicy Bypass -File C:\cua_worker\register_autostart.ps1`
