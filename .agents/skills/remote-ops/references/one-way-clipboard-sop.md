# One-Way Clipboard Site SOP (Paste-In Allowed, Copy-Out Blocked)

Use this pattern on bastion/RDP sites where text and files can be pasted **into**
the remote server, but `Set-Clipboard` / `Ctrl+C` inside the remote server cannot
sync back to `vm_clipboard_get()`.

## 1. Script Preparation (Host Side)

1. Include explicit **environment hard locks** at the top of every script (verify test URLs, ports, DB name contains `bak`/`TEST`, and reject production IPs/DBs).
2. Log full request/response payloads and SQL details to a timestamped remote file (e.g. `D:\BAK\test_logs\<yyyyMMdd_HHmmss>\report.txt`).
3. At the end of the script (`finally` block), clean up temporary test records, then print a single-screen summary:
   - Call `Clear-Host`
   - Print **2 blank lines** (prevents top-edge clipping)
   - Print **<= 25 lines**, each **<= 105 characters** wide (fixed-width table + brief error snippets + report file path).
4. Syntax-check locally before upload:
   ```powershell
   $e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile('<local-script>',[ref]$null,[ref]$e); if($e){$e; exit 1} else {'SYNTAX_OK'}
   ```

## 2. Fast File-Transfer & Execution Loop

1. `vm_upload_file(local_path, 'C:\cua_tmp\scripts\<unique_name>.ps1')` — verify `sha256_match: true`. Use a versioned filename (`_v2.ps1`, `_v3.ps1`) to avoid Explorer "Replace existing file?" dialogs.
2. `vm_clipboard_set_files(['C:\cua_tmp\scripts\<unique_name>.ps1'])`.
3. Single `vm_act_batch`:
   - Click target Explorer folder twice → `hotkey: ["ctrl", "v"]` → `sleep: 4000` (critical: wait `>= 3500ms` before overwriting clipboard with text, or RDP `cliprdr` async file transfer gets aborted!).
   - Focus PowerShell by clicking its **title bar** (avoids triggering QuickEdit selection mode inside console body).
   - `paste` (`shortcut: "right_click"`, `press_enter: true`) short execution command:
     `powershell -NoProfile -ExecutionPolicy Bypass -File <remote-dir>\<unique_name>.ps1`
   - `sleep` (or `wait_settle`) for expected runtime, with `screenshot_after: true` (crop `region` to PowerShell window when position is known).

## 3. Zero-Upload Re-Run Shortcut

When re-running the exact same script already present on the remote server in a focused PowerShell window:
- Send `hotkey: ["up"]` → `sleep: 300` → `hotkey: ["enter"]` → wait → 1 cropped screenshot.
- Avoids redundant clipboard sync (note: setting the identical clipboard string twice may not trigger an RDP clipboard update notification).

## 4. Large Binary / Zip Deployment Verification

- RDP clipboard transfer of large `.zip` archives can occasionally introduce silent byte corruption, and Windows PowerShell 5.1 `Expand-Archive` does not strictly verify CRC32.
- Always generate a local SHA256 (or per-file manifest SHA256 for multi-file deployments) and verify hashes on the remote server before restarting services or IIS app pools.
