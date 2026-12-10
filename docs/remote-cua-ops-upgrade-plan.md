# `remote-cua-ops` 升级方案

> **目标**：把远程操作（GUI 截屏排查、RDP 命令执行、大包/脚本中转）的交互轮次压缩 60%~80%，消除点歪/滚屏盲猜/挂 VPN 失联/临时起 HTTP 服务等高频摩擦。  
> **涉及目录**：`cua/host_mcp/`、`cua/vm_worker/`、`cua/GEMINI.md`  
> **红线约定**：
> 1. 所有新增命令/输入执行类工具必须接入 `host_mcp/src/remote_cua_mcp/safety.py` 的 `check_command_safety()`；
> 2. 宿主机请求 Worker 保持 `httpx.Client(..., trust_env=False)`；
> 3. 严禁中断 VM 内正在运行的 VPN / OSMS / 业务服务；更新 VM `worker.ps1` 前先备份 `worker.ps1.bak`。

---

## 一、P0 核心升级（优先落地，收益最大）

### 1. 修复 `vm_status()` 挂 VPN 后 `vm_ip: null` 误报
- **文件**：`host_mcp/src/remote_cua_mcp/server.py`（`vm_status`）
- **现状问题**：VM 拨通 OpenVPN/TAP 网卡后，`vmrun getGuestIPAddress` 常返回 `None`，导致 `vm_status()` 直接跳过 `/health` 检测。
- **改动**：
  - 将 `ip = VM.get_ip() if running else None` 改为优先 `VM.get_ip()`、为空时自动回退到 `CONFIG.get("vm_ip")`；
  - 返回字段补充 `ip_source`（`"vmrun"` 或 `"config_fallback"`），确保挂 VPN 时也能正常探测 Worker 健康状态。

### 2. 新增 `vm_act_batch`（批量 GUI 动作 + 自动稳定截屏）
- **文件**：`vm_worker/worker.ps1`（`POST /actions/batch`）、`host_mcp/src/remote_cua_mcp/server.py`（`vm_act_batch`）
- **解决痛点**：登录、填表、右键粘贴执行等确定性操作不再拆成 5~9 轮独立 MCP 调用，1 轮完成。
- **支持动作类型**：
  - `click`（`x, y, button, clicks`）、`move`（`x, y`）、`drag`、`scroll`
  - `focus_window`（`title_contains, pid`）
  - `hotkey`（`keys`）、`type`（`text, press_enter`）、`paste`（`text, shortcut, press_enter, x, y`）
  - `sleep`（`ms`，单步上限 15000ms）
  - `wait_settle`（`timeout_ms=6000, stable_ms=800, interval_ms=250`：通过屏幕缩略图帧像素差检测画面完成变化并重新静止）
- **结尾截屏**：支持 `screenshot_after: bool = True`、`grid: bool = False`、`region: list[int] | None = None`，一次返回动作执行结果 + 最新截图。
- **安全要求**：在 `server.py` 侧遍历所有 `type` / `paste` 步骤执行 `check_command_safety()`，任意一步命中高危规则即整批拦截（除非 `confirm_dangerous=True`）。

### 3. 增强 `vm_screenshot`：坐标标尺网格 + 局部高清裁剪
- **文件**：`vm_worker/worker.ps1`（`NativeOps.CaptureScreen` & `GET /screenshot`）、`host_mcp/src/remote_cua_mcp/server.py`（`vm_screenshot`）
- **新增可选参数（完全向后兼容）**：
  - `grid: bool = False`：在截图上用 C# `System.Drawing` 叠加半透明坐标网格（每 100px 一条细线并标注真实屏幕坐标值，如 `200, 400...`），消除点偏/误点窗口最小化按钮。
  - `region: list[int] | None = None`：`[x, y, width, height]`（真实屏幕坐标），只截取弹窗、表格状态列或 DevTools Network 区域，保持 1:1 清晰度且大幅减小图片体积；返回元数据保留 `screen_width/screen_height` 及 `region` 偏移说明。

### 4. 增强剪贴板与 RDP 命令执行（`vm_paste_text` / `vm_clipboard_set_files` / `vm_rdp_exec`）
- **`vm_paste_text` 扩展**：`shortcut` 新增 `"right_click"`（配合可选 `x, y`），原子完成「写入 VM 剪贴板 → 右键点击粘贴 → 可选回车」。
- **新增 `vm_clipboard_set_files(paths: list[str])`**（`POST /clipboard/files`）：
  - 在 `worker.ps1` 的 C# `NativeOps` 中开独立 STA 线程调用 `Clipboard.SetFileDropList`，彻底替代手写 `powershell -STA` 脚本。
- **新增 `vm_rdp_exec(command, click_x, click_y, timeout_sec=20, expect_clipboard_back=True, fallback_screenshot=True, confirm_dangerous=False)`**（`POST /rdp/exec`）：
  - 先经 `check_command_safety(command)` 校验；
  - 自动生成唯一哨兵标记（如 `__CUA_DONE_<guid>__`），将命令包裹为「捕获 stdout/stderr 写入远端临时日志并尝试 `Set-Clipboard` 回传带哨兵的结果」→ 写入 VM 剪贴板 → 右键 `(click_x, click_y)` → 回车；
  - 轮询 VM 剪贴板直到捕获哨兵文本，直接返回纯文本输出；
  - **单向剪贴板兜底**：若因堡垒机策略禁止“远端 → VM”反向剪贴板导致超时，自动标注 `clipboard_return_timed_out: true` 并附带一张截图，平滑退化，不卡死流程。

---

## 二、P1 文件直传与安全规则优化

### 5. 宿主机 ↔ VM 原生文件上传/下载（告别临时 HTTP 服务）
- **文件**：`vm_worker/worker.ps1`（`POST /file/upload`、`GET /file/download`）、`host_mcp/src/remote_cua_mcp/server.py`（`vm_upload_file`、`vm_download_file`）
- **能力**：
  - `vm_upload_file(local_path, vm_dest_path)`：宿主机流式/分块发送文件至 VM，Worker 落盘后计算并返回远端 `sha256` 和 `size`，宿主机自动比对本地 `sha256` 校验一致性；
  - `vm_download_file(vm_path, local_dest_path)`：把 VM 侧日志/抓包/截图拉回宿主机。
- **注意**：`httpx.Client` 上传大包（100~300MB）时使用独立长超时与流式传输，避免一次读爆内存。

### 6. 优化 `safety.py` 误拦截粒度
- **文件**：`host_mcp/src/remote_cua_mcp/safety.py`
- **现状问题**：在 VM 自己临时目录（如 `C:\deploy_23033\ws_v2.dat`）里执行 `Remove-Item -Force` 也会被 `Remove-Item.*(-Recurse|-Force)` 拦住。
- **改动**：
  - 对 `Remove-Item` 规则做路径判定：仅当命令行中删除目标全部显式落在允许的 VM 本地暂存前缀（如 `C:\deploy_`、`C:\cua_tmp\`）且不含 `..`、通配根目录或系统盘路径时放行；
  - 其余所有高危规则（`rm -rf`、系统路径、生产路径、SQL 破坏性语句、服务停用、防火墙、`Stop-Process -Force`）保持严格拦截不变。

---

## 三、实施步骤与验证清单

1. **代码实现（宿主机工作区 `cua`）**：
   - 先改 `host_mcp/src/remote_cua_mcp/safety.py`、`server.py` 与 `vm_worker/worker.ps1`；
   - 为 `safety.py` 和 `server.py`（`vm_status` 回退、批量动作安全拦截）补充单元测试并用 `uv --directory host_mcp run pytest` 验证。
2. **部署新版 `worker.ps1` 到 VM（不中断现有会话）**：
   - 先在 VM 备份 `C:\cua_worker\worker.ps1` → `C:\cua_worker\worker.ps1.bak`；
   - 将新版 `worker.ps1` 传至 VM 覆盖，并用延迟 2 秒的计划任务/后台进程重启 `RemoteCUA-Worker`（避免在当前请求内杀自己导致断链）。
3. **重载 MCP Server 并逐项实测验收**：
   - 验收 `vm_status()` 在挂 VPN 状态下返回 `worker_health.status == "ok"`；
   - 验收 `vm_screenshot(grid=True)` 与 `vm_screenshot(region=[...])`；
   - 验收 `vm_act_batch` 顺序执行与高危拦截生效；
   - 验收 `vm_clipboard_set_files` 与 `vm_upload_file`（核对 SHA256 一致）；
   - 验收 `vm_rdp_exec`（含单向剪贴板超时兜底截图）。
4. **同步文档**：
   - 按约定更新 `cua/GEMINI.md` 中的工具地图、路由说明与安全约定（总大小控制在 24 KB 以内）。
