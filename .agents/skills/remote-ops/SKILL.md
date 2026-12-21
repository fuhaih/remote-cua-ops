---
name: remote-ops
description: >-
  Low-token, high-reliability remote operations SOP for the `remote-cua-ops` MCP
  server (VMware nogui VM, VPN, bastion host, RDP/mstsc, Xshell, and remote
  Windows/Linux servers). Use whenever the user asks to connect to a remote
  site, deploy/verify services, inspect remote logs, run remote regression
  scripts, or troubleshoot issues via `remote-cua-ops` tools.
---

# Remote Operations SOP (`remote-ops`)

Execute remote operations through `remote-cua-ops` with minimal visual-token
growth, strict production safety, and reusable site knowledge.

## Step 0: Site Archive & Safety Check (Mandatory)

1. Read the site index and target site profile before any remote action:
   - `cua/sites/README.md`
   - `cua/sites/<site-slug>.md` (if it exists)
2. Extract and lock down:
   - **Access chain**: VPN, bastion client/version, target host, credentials.
   - **Clipboard policy**: Bidirectional vs **one-way (paste-in only, copy-out blocked)**.
   - **Environment red lines**: Distinguish test vs production services, ports, DBs, and external endpoints. Never touch production unless explicitly authorized.
3. **File-transfer default**: Unless the site profile or user explicitly states file transfer is unavailable, transfer all scripts, configs, and long text as files (`vm_upload_file` + `vm_cdp_set_files` / `vm_clipboard_set_files` / CLI `scp` / shared folder). Never paste long scripts or Base64 blobs into a remote console.

## Step 1: Choose Execution Mode & Session Keepalive

Avoid accumulating dozens of disposable screenshots in the main conversation:

| Workload | Expected Screenshots | Execution Mode |
| :--- | :--- | :--- |
| **Lightweight** (status check, re-running an existing remote script, reading one log/OCR snippet) | `<= 2` | Execute directly in the main conversation with CDP, `ocr=True, include_image=False`, or tight `region` crops. |
| **Multi-step / GUI-Heavy** (VPN/bastion login, installing tools, multi-hop deployment, iterative remote debugging) | `>= 3` | Delegate to a dedicated **`remote-ops-worker`** subagent (see [subagent-prompt.md](./references/subagent-prompt.md)). |

**Subagent & multi-phase relay rules**:
- **Strict serial lock**: Never run more than **one** `remote-ops-worker` concurrently against the same VM desktop.
- **Cross-phase hot relay (`vm_session_state`)**: At the end of each major phase (e.g. discovery complete → local coding → deployment → regression), persist active window coordinates, `terminal_region`, and CDP `target_id` via `vm_session_state(action="merge", state={...})`, then launch a **fresh** `remote-ops-worker` for the next phase instead of growing one subagent past 30k+ tokens.
- **Idle bastion keepalive (`vm_keepalive`)**: Before switching to lengthy local coding/builds (`>15 min`), call `vm_keepalive(enabled=True, interval_sec=90, ttl_minutes=120)` so WebRDP/OSMS sessions do not disconnect; disable or let TTL expire when finished.

## Step 2: Source-Side Visual-Token Discipline

1. **Local-first preparation & script hygiene**:
   - Inspect source code, DTOs, routes, and DB schemas in local workspaces first.
   - Draft multi-step checks/deployments/regressions as local `.ps1` / `.sh` / `.sql` scripts and validate locally before uploading:
     - PowerShell syntax: `[System.Management.Automation.Language.Parser]::ParseFile(...)`.
     - Linux `.sh` / `.sql`: enforce **UTF-8 without BOM + LF (`\n`, `hasCR=False`)**, pack scripts and binaries into a single `.tar.gz`, and verify `sha256sum` end-to-end before execution.
     - Remote `.NET` `appsettings*.json` parsing: field-edited configs frequently contain UTF-8 BOM, `//` or `/* */` comments, and trailing commas (`JSONC`). Never call bare `json.load()` — strip comments/trailing commas with `utf-8-sig`, and read DB credentials dynamically from remote config rather than hardcoding secrets in scripts.
     - Backup & rollback staging: every remote mutation script must first back up affected DB rows (`\copy ... WITH CSV HEADER`) and binaries into `/root/backup_<site>_<YYYYMMDD>/` alongside one-click `rollback_*.sh` / `rollback_*.sql`.
   - For domestic Linux + UXDB/Vastbase sites (Kylin V10 DevExpress/SkiaSharp font isolation, cross-VLAN SNAT device collection diagnostics, and TMon-free FDW `提取/补录` SQL templates), consult [linux-domestic-db-playbooks.md](./references/linux-domestic-db-playbooks.md).
2. **Prefer Chrome CDP, Host Offline OCR & CLI over raw screenshots**:
   - **Web VPN / Web bastion / H5 WebSSH / WebRDP drawer**: always launch via `vm_cdp_launch` (`C:\cua_chrome_profile`). Use `vm_cdp_inspect` & `vm_cdp_act` (auto-pierces same-origin `<iframe>` & `shadowRoot`; pass `include_iframes=True` to `vm_cdp_tabs` for cross-origin OOPIFs). Use `vm_cdp_set_files` (with `trigger_selector`/`trigger_text` when the upload button dynamically opens a file chooser) and `vm_cdp_download` for zero-dialog silent transfers.
   - **Native `#32770` Open/Save dialogs** (thick bastion clients, WinSCP): use `{"type": "fill_file_dialog", "path": "C:\\cua_tmp\\..."}` inside `vm_act_batch` instead of fragile focus + `Ctrl+V`.
   - **Jump-host file distribution**: when a Windows jump host mounts `\\tsclient\G` (or shared drive) and has `scp` / `WinSCP.com`, run a one-line CLI copy/upload command rather than dragging files in WinSCP's dual-pane GUI.
   - **High-frequency site login (`vm_connect_site`)**: prefer built-in generic entrance templates (`web_portal`, `vpn_client`, `rdp_mstsc`, `remote_desktop`) or sanitized replay cache (`action="connect"`). After connecting a new site manually via CDP/OCR, call `vm_connect_site(action="record", ...)` (secrets are stripped to `{{secret:*}}`) for 2–5s 0-Token replay next time; if UI changes (`fallback_to_agent`), take over and re-record to self-heal; if Fail-Safe triggers (`human_takeover_required` for 2FA/kick/lock), call `request_human_takeover` immediately.
   - **Incremental dirty-rect perception (`vm_wait_screen_change` / `dirty_only=True`)**: wait for real desktop updates via Worker background GDI+ frame monitor (filters taskbar clock & cursor noise on Worker with `max_coalesce_ms` cap) and OCR ONLY the 1:1 changed dirty rect in `< 150ms` instead of polling full-screen screenshots.
   - **Live terminal OCR log & background sentinel (`vm_live_ocr_log` / `vm_sentinel`, opt-in)**: before running a long script in a `<canvas>` / one-way-clipboard terminal, call `vm_live_ocr_log(action="start", region=[...], stop_on_contains="[CUA_DONE]")` to record deduplicated plain-text lines at `<= 1/s` on host GPU and read the complete log in 1 text turn (`action="read"`). Before leaving the VM for lengthy local coding alongside `vm_keepalive`, call `vm_sentinel(action="start", ttl_minutes=60)` so disconnect/kick popups are caught locally (with Task-Manager hotspot backoff and 0 LLM calls) and surfaced in `vm_status`.
   - **Eliminate the 2-turn image-reading tax (`ocr=True, include_image=False`)**: for `<canvas>` WebRDP terminals, PuTTY, ToDesk, or one-way clipboard consoles, read text with `vm_screenshot(region=..., ocr=True, include_image=False)` or await script completion with `{"type": "wait_text", "contains": "[CUA_DONE]", "region": [...]}` and click visible labels with `{"type": "click_text", "text": "..."}` in `vm_act_batch` — returning pure JSON text in 1 turn with zero image file reads.
   - **Unfamiliar icon-heavy native GUIs (`vm_run_gui_goal`, opt-in)**: only when CDP cannot reach the window and OCR lacks text anchors (and `fast_brain.enabled=true` in `config.json`), delegate bounded native GUI subtasks with `allowed_region` and `stop_on_keywords` so raw images never pollute the main conversation.
   - **Bidirectional clipboard sites**: use `vm_rdp_exec`, `vm_clipboard_get`, or `vm_read_xshell_log`.
   - **One-way clipboard sites**: follow [one-way-clipboard-sop.md](./references/one-way-clipboard-sop.md) (or pull result files back via `\\tsclient\G` + `vm_cdp_download` + `vm_download_file`).
3. **Minimize remaining screenshots**:
   - Combine deterministic GUI sequences in `vm_act_batch` (`screenshot_after: false` for intermediate steps; `wait_settle` with `region` and `require_change_first: true`; `grayscale: true` or `skip_if_unchanged: true` when polling).
   - Click/move/drag coordinates always use real `screen_width x screen_height`, never downscaled image pixel coordinates.

## Step 3: Milestone Distillation & Context Hygiene

At the end of every major phase (access ready, deployment complete, regression verified, or root cause confirmed):

1. **Distill visual evidence into plain text** in your reply and save reusable window coords to `vm_session_state`.
2. **Persist durable site changes** to `cua/sites/<site-slug>.md` (and `cua/sites/README.md` if adding a site).
3. **Prompt context compaction**: Remind the user that the milestone is distilled into text/docs so they can run `/compact` before the next phase.
