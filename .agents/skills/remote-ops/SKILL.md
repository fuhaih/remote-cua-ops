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
3. **File-transfer default**: Unless the site profile or user explicitly states file transfer is unavailable, transfer all scripts, configs, and long text as files (`vm_upload_file` + `vm_clipboard_set_files` / WinSCP / shared folder). Never paste long scripts or Base64 blobs into a remote console.

## Step 1: Choose Execution Mode (Isolate Screenshot-Heavy Loops)

Avoid accumulating dozens of disposable screenshots in the main conversation:

| Workload | Expected Screenshots | Execution Mode |
| :--- | :--- | :--- |
| **Lightweight** (status check, re-running an existing remote script, reading one log snippet) | `<= 2` | Execute directly in the main conversation with `vm_act_batch` and tight `region` crops. |
| **Screenshot-Heavy** (VPN/bastion login, installing tools, multi-step UI navigation, multi-site deployment, iterative remote debugging) | `>= 3` | Delegate to a dedicated **`remote-ops-worker`** subagent (see [subagent-prompt.md](./references/subagent-prompt.md)). |

**Subagent rules**:
- **Strict serial lock**: Never run more than **one** `remote-ops-worker` concurrently against the same VM desktop.
- Pass the exact site profile path, objective, safety red lines, and verification criteria in the prompt.
- Require the subagent to return **structured plain text only** (result table, exact errors, remote log paths, and current window coordinates). Keep all intermediate screenshots isolated inside the subagent.

## Step 2: Source-Side Visual-Token Discipline

1. **Local-first preparation & script hygiene**:
   - Inspect source code, DTOs, routes, and DB schemas in local workspaces first.
   - Draft multi-step checks/deployments/regressions as local `.ps1` / `.sh` / `.sql` scripts and validate locally before uploading:
     - PowerShell syntax: `[System.Management.Automation.Language.Parser]::ParseFile(...)`.
     - Linux `.sh` / `.sql`: enforce **UTF-8 without BOM + LF (`\n`, `hasCR=False`)**, pack scripts and binaries into a single `.tar.gz`, and verify `sha256sum` end-to-end before execution.
     - Remote `.NET` `appsettings*.json` parsing: field-edited configs frequently contain UTF-8 BOM, `//` or `/* */` comments, and trailing commas (`JSONC`). Never call bare `json.load()` — strip comments/trailing commas with `utf-8-sig`, and read DB credentials dynamically from remote config rather than hardcoding secrets in scripts.
     - Backup & rollback staging: every remote mutation script must first back up affected DB rows (`\copy ... WITH CSV HEADER`) and binaries into `/root/backup_<site>_<YYYYMMDD>/` alongside one-click `rollback_*.sh` / `rollback_*.sql`.
   - For domestic Linux + UXDB/Vastbase sites (Kylin V10 DevExpress/SkiaSharp font isolation, cross-VLAN SNAT device collection diagnostics, and TMon-free FDW `提取/补录` SQL templates), consult [linux-domestic-db-playbooks.md](./references/linux-domestic-db-playbooks.md).
2. **Prefer text channels & Chrome CDP over GUI / vision**:
   - **Web VPN / Web bastion / H5 WebSSH / H5 SFTP**: use `vm_cdp_launch`, `vm_cdp_tabs`, `vm_cdp_inspect`, `vm_cdp_act`, and `vm_cdp_set_files` for zero-screenshot login, Vue/ElementUI dropdown & form automation, silent `<input type="file">` upload injection (bypassing OS file dialogs), and `xterm.js` WebSSH terminal execution/output reading. Note: CDP cannot see inside WebRDP/H5-RDP `<canvas>` remote desktops once connected.
   - **Bidirectional clipboard sites**: use `vm_rdp_exec`, `vm_clipboard_get`, or `vm_read_xshell_log` to retrieve plain text directly.
   - **API / DB verification**: call test APIs or query test DBs via script instead of clicking through web UIs repetitively; reserve browser UI clicks for final smoke verification.
   - **One-way clipboard sites**: follow [one-way-clipboard-sop.md](./references/one-way-clipboard-sop.md) (file transfer + full `report.txt` on remote disk + `Clear-Host` + `<=25`-line fixed-width console summary).
3. **Minimize screenshot count and size**:
   - Combine deterministic GUI sequences into a single `vm_act_batch` call; set `screenshot_after: false` for intermediate batches that do not need visual branching.
   - Do **not** blindly chain uncertain GUI steps (first-time installers, unknown dialogs, UAC prompts) — pause to inspect at decision points.
   - When reading a terminal or dialog whose position is known, pass `region: [x, y, w, h]` to crop only that area (1:1 text clarity, smaller token footprint). Keep `quality >= 75` and full-screen `max_width >= 1024` when reading small text or GUIDs.
   - Remember: click/move/drag coordinates always use real `screen_width x screen_height`, never downscaled image pixel coordinates.

## Step 3: Milestone Distillation & Context Hygiene

At the end of every major phase (access ready, deployment complete, regression verified, or root cause confirmed):

1. **Distill visual evidence into plain text** in your reply: verified versions, IDs/receipts, exact error messages, remote backup/log paths, and remaining blockers.
2. **Persist durable site changes** to `cua/sites/<site-slug>.md` (and `cua/sites/README.md` if adding a site).
3. **Prompt context compaction**: Explicitly remind the user that this milestone is fully distilled into text/docs, so they can run `/compact` to drop old screenshots (or start a fresh session from the site profile) before the next phase.
