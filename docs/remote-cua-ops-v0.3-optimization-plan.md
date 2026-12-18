# `remote-cua-ops` v0.3 远程运维体验优化方案（架构修订定稿版）

> **背景**：基于国产化现场（Web 堡垒机 WebRDP → Windows 跳板机 → PuTTY / WinSCP → Linux + 国产数据库）排障与发布实录复盘。该会话在 `remote-ops-worker` 子代理内累计执行 **814 步**（含 `vm_act_batch` 154 次、`vm_screenshot` 10 次、`read_file` 读图 201 次，子代理缓存上下文增长至 7.8 万 Token）。  
> **目标**：在严守「零宿主机焦点抢占、`safety.py` 高危命令与敏感路径拦截、不中断在连 VPN/堡垒机会话」三大红线的前提下，将复杂跨跳现场的单次排障/部署步数从 **800+ 步压降到 80~120 步以内**，端到端耗时缩短 **65%~80%**。  
> **涉及目录**：`cua/host_mcp/`、`cua/vm_worker/`、`cua/.agents/skills/remote-ops/`、`cua/GEMINI.md`

---

## 一、现状核查与三端收敛

1. **v0.2 升级方案已全部落地**：[remote-cua-ops-upgrade-plan.md](./remote-cua-ops-upgrade-plan.md) 中的 `vm_status` VPN IP 回退、`vm_act_batch`、`grid/region` 截屏、`vm_clipboard_set_files`、`vm_rdp_exec`、流式文件上传/下载及 `safety.py` 暂存白名单均已在 `main` 稳定运行。
2. **Chrome CDP 分支收敛**：`feat/chrome-cdp` 已实现 5 个零截图 CDP 工具（`vm_cdp_launch` / `vm_cdp_tabs` / `vm_cdp_inspect` / `vm_cdp_act` / `vm_cdp_set_files`），此前处于“已部署至 VM Worker 但未合入 `main` 暴露给宿主机 MCP”的半上线状态。
3. **实战暴露的真实堡垒机缺口与五大耗时根因**：
   - **痛点 1 —— 双回合读图税（占总步数 40%+）**：懒加载 MCP 工具返回 `ImageContent` 时客户端会落盘为本地图片，模型每截 1 张图都必须额外花 1 个推理回合调 `read_file` 才能看见画面。
   - **痛点 2 —— CDP 在复杂堡垒机下的三处盲区**：① 未递归穿透 `<iframe>` 及跨源 OOPIF；② 未拦截点击时动态创建的 `<input type="file">`（`FileChooser`）；③ 未接管浏览器静默下载目录。此外 `CdpSession.Call` 原实现会丢弃无 `id` 的 CDP Event 帧。
   - **痛点 3 —— `<canvas>` 终端长脚本盲等与坐标测算**：WebRDP `<canvas>` / PuTTY / ToDesk 无法被 DOM 穿透，单步 `sleep` 上限 15s，且缺少文本等待与按文字直接点击能力。
   - **痛点 4 —— 原生 `#32770` 文件框脆弱与闲置断连**：厚客户端打开/保存框依赖焦点粘贴易受干扰；本地编码 60~90 分钟期间无保活导致 WebRDP 超时注销。
   - **痛点 5 —— 全屏 `WaitSettle` 误判、Worker 版本漂移与单子代理上下文膨胀**：全屏缩略图易受静默期假阳性欺骗；缺少桌面运行时状态便签支撑跨阶段换新子代理；`/health` 缺少脚本哈希防漂移校验。

---

## 二、分阶段技术架构设计（含源码级修正）

### Phase 0：合入并激活 `feat/chrome-cdp`

1. 将 `feat/chrome-cdp` 无损合入开发分支，保留 `main` 新增的国产化 Linux/UXDB 实战手册与 JSONC/LF 脚本规范，融合 `remote-ops/SKILL.md`。
2. 激活 5 个基础 CDP 工具并通过全部既有 67 项单元测试。

---

### Phase 1A：宿主机 `host_mcp` 离线 OCR + `wait_text` + `click_text`（最高 ROI，零 VM 风险）

> **关键架构决策（废弃原草案“VM PowerShell 5.1 + WinRT `OcrEngine`”路线）**：  
> - “双回合读图税”产生在 **`host_mcp` → MCP 客户端** 这一跳（返回 `ImageContent` 触发落盘），而非 `VM Worker` → `host_mcp`（本地虚拟网卡传输 30KB 局部截图仅需 `3~5ms`）。  
> - 若在 VM 的 PowerShell 5.1 中强调 WinRT `OcrEngine`，面临 **Windows Server 精简镜像缺失中文 OCR FOD 语言包、C# 5 `Add-Type` WinRT 异步编译脆弱、老旧 UWP 引擎对黑底 10pt 终端小字识别率低、以及 `wait_text` 阻塞单线程 `HttpListener` 长达数分钟** 四大硬伤。  
> - **重构方案**：将离线 OCR 上移至宿主机 `host_mcp`（Python 侧懒加载纯 CPU 离线 ONNX OCR 引擎），安装后 100% 本地离线运行，彻底解耦 VM 系统版本与语言包依赖，且支持 `pytest` 完整离线单测。

1. **宿主机离线 OCR 模块（`host_mcp/src/remote_cua_mcp/ocr_engine.py`）**：
   - 单例懒加载（首次调用 OCR 时初始化，MCP 启动零额外延迟）；
   - **终端暗色小字增强**：自动检测暗色背景与小尺寸局部图，必要时在内存执行 2x 双三次放大与对比度增强，并将识别出的四点文本框精确换算回 **真实屏幕绝对坐标 `rect: [x, y, w, h]` 与中心点 `center: [cx, cy]`**（自动兼容 `region` 偏移与 `max_width` 缩放比例）。
2. **`vm_screenshot` 与 `vm_act_batch` 参数扩展**：
   - `ocr: bool = False`：对截图执行宿主机离线 OCR，在元数据中返回 `ocr_text`；
   - `ocr_boxes: bool = False`：额外返回每行识别文本的屏幕坐标框 `ocr_lines`（含 `text`, `score`, `rect`, `center`）；
   - `include_image: bool = True`：当 `ocr=True` 且 `include_image=False` 时，**仅返回 `TextContent` JSON（不返回 `ImageContent`）**，彻底消除客户端图片落盘与 `read_file` 第二回合！
3. **`vm_act_batch` 宿主机分段编排新增两类高级视觉动作**：
   - **`wait_text`**：
     ```json
     {
       "type": "wait_text",
       "contains": "[CUA_DONE]",
       "regex": "",
       "region": [0, 95, 1600, 700],
       "timeout_ms": 90000,
       "interval_ms": 1500
     }
     ```
     由 `server.py` 轮询调用 VM `/screenshot?region=...&skip_if_unchanged=true`（画面未变时跳过重复 OCR，VM 单次请求 `< 10ms` 即释放，绝不阻塞 `/health` 与保活），命中目标文本或正则后立即返回 `matched_text` 与耗时。
   - **`click_text`**：
     ```json
     {
       "type": "click_text",
       "text": "上传",
       "contains": "",
       "index": 0,
       "button": "left",
       "clicks": 1,
       "region": [400, 0, 800, 120]
     }
     ```
     一步完成局部截屏 → 宿主机 OCR 词框定位 → 换算真实屏幕中心坐标 `(cx, cy)` → 调用 `/mouse/click`，彻底省去 `<canvas>` WebRDP 悬浮栏与厚客户端中“开网格截屏 → `read_file` 测坐标 → 点击”的多轮循环。

---

### Phase 1B：Chrome CDP 堡垒机闭环补强 + Win32 `#32770` 原生文件框直填

1. **修复 `CdpSession` 事件队列（`vm_worker/worker.ps1`）**：
   - 在 `CdpSession` 中新增 `_eventQueue` 缓存 `Call()` 期间收到的所有无 `id` CDP Event 消息，提供 `WaitForEvent(string method, int timeoutMs)` 与 `ClearEvents()`，根除事件竞态丢失。
2. **同源 `<iframe>` 自动穿透 + 跨源 OOPIF Target 枚举**：
   - 在 `InspectJsBody`、`DomActionJsBody`、`SetFileInputFiles` 中统一递归穿透同源 `iframe.contentDocument` 与 `shadowRoot`，计算元素 `rect` 及点击坐标时自动累加外层 `iframe.getBoundingClientRect()` 偏移；
   - `vm_cdp_tabs` / `ListPageTargets` 新增 `include_iframes: bool = False`，支持枚举并按 `target_id` / `url_contains` 直接附着跨源 OOPIF 子帧（`type == "iframe"`）。
3. **动态 `FileChooser` 拦截（`vm_cdp_set_files` 扩展）**：
   - 新增可选参数 `trigger_selector: str = ""`、`trigger_text: str = ""`；
   - 当提供触发条件时：开启 `Page.setInterceptFileChooserDialog({ enabled: true })` → 定位触发按钮坐标并通过 CDP `Input.dispatchMouseEvent` 发送**真实 Trusted 用户手势点击** → `WaitForEvent("Page.fileChooserOpened")` 获取 `backendNodeId` → `DOM.setFileInputFiles` 静默注入文件 → `finally` 关闭拦截，100% 不弹系统 `#32770` 窗口。
4. **受控静默下载工具 `vm_cdp_download`（`/cdp/download`）**：
   - 连接 `/json/version` 返回的 **Browser 级** `webSocketDebuggerUrl` 调用 `Browser.setDownloadBehavior({ behavior: "allow", downloadPath: ... })`（默认 `C:\cua_tmp\downloads`）；
   - 支持 `action="configure" | "wait" | "latest"`：等待目标目录新文件下载收敛（无 `.crdownload`/`.tmp` 且文件大小稳定），直接返回落盘路径、`size` 与 `sha256`。
5. **Win32 原生 `#32770` 文件对话框直填（`vm_act_batch` 新增 `fill_file_dialog`）**：
   - 动作格式：`{"type": "fill_file_dialog", "path": "C:\\cua_tmp\\pkg.tar.gz", "timeout_ms": 8000}`；
   - 轮询顶层可见 `#32770` 对话框，同时兼容 **`ComboBoxEx32` 打开框（控件 ID `1148`）** 与 **`DUIViewWndClassName` 另存为框（控件 ID `1001`）**；
   - 执行 `WM_SETTEXT` 后向父窗口补发 `WM_COMMAND(EN_CHANGE)` 通知以刷新 `IFileOpenDialog` 内部状态，再触发确认按钮/回车；若弹出子 `#32770` 告警框（如文件不存在/覆盖确认）立即捕获文本并明确返回。

---

### Phase 2：限时会话保活、局部 `WaitSettle`、桌面便签与防漂移

1. **线程安全限时保活 `vm_keepalive`（`/keepalive`）**：
   - 在 C# `NativeOps` 内引入全局 `InputLock` 与 `_lastInputUtcTicks`，所有键鼠操作均持锁并刷新活动时间戳；
   - 后台 `System.Threading.Timer` 仅在 `Monitor.TryEnter(InputLock, 0)` 成功、距上次真实输入 `>= interval_sec` 且未超过 `ttl_minutes` 硬截止时间时，发送 `+1px → 30ms → -1px` 的 `SendInput(MOUSEEVENTF_MOVE)` 相对微移（零点击、零按键、不抢占正在执行的 Batch）；到期自动停用。
2. **`WaitSettle` 与 `CaptureScreen` 升级**：
   - `wait_settle` 新增 `region: [x, y, w, h]`、`require_change_first: bool = False`、`change_start_timeout_ms: int = 5000`、`noise_threshold: float = 0.002`，过滤任务栏时钟与单光标闪烁，杜绝静默命令假阳性提前返回；
   - `vm_screenshot` / `vm_act_batch` 新增 `grayscale: bool = False`（黑白终端体积再降 35%~50%）与 `skip_if_unchanged: bool = False`（同 `region` 帧差 `< 0.001` 时仅返回 `{"unchanged": true}`）。
3. **桌面运行时状态便签 `vm_session_state`（`/session/state`）**：
   - 支持 `action="get" | "merge" | "set" | "clear"`，内存缓存 + 持久化至 `C:\cua_tmp\session_state.json`，保存当前现场代号、已知窗口坐标、终端 `region`、活动 CDP Tab ID 等轻量元数据，支撑每个里程碑后启动**全新子代理**零探索接管热桌面。
4. **安全路径守卫与 Worker 版本漂移检测**：
   - `safety.py` 新增 `check_vm_file_path()`，拦截通过 `vm_cdp_set_files` / `fill_file_dialog` / `vm_clipboard_set_files` / `vm_upload_file` 触碰 `C:\cua_worker\`、`C:\cua_chrome_profile\`、系统注册表配置单元、浏览器用户凭据目录及 `.ssh` 私钥目录；
   - `/health` 新增 `script_sha256`、`capabilities` 与 `keepalive` 状态，`vm_status()` 自动比对宿主机 `vm_worker/worker.ps1` 的 SHA256 并返回 `worker_drift: bool`。
