"""Remote CUA MCP Server: background remote ops via VMware nogui VM + host serial tools."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterator

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent

from .safety import check_command_safety
from .serial_tools import list_serial_ports, send_serial_command
from .vm_manager import VMManager

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config.json"

FILE_TRANSFER_CHUNK_SIZE = 1024 * 1024  # 1 MiB
FILE_TRANSFER_TIMEOUT = httpx.Timeout(connect=15.0, read=600.0, write=600.0, pool=15.0)
HEALTH_PROBE_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=5.0)

SUPPORTED_BATCH_ACTIONS = {
    "click",
    "move",
    "drag",
    "scroll",
    "focus_window",
    "hotkey",
    "type",
    "paste",
    "sleep",
    "wait_settle",
}


def _load_config() -> dict[str, Any]:
    cfg_path = Path(os.environ.get("REMOTE_CUA_CONFIG", str(DEFAULT_CONFIG_PATH)))
    if not cfg_path.exists():
        raise FileNotFoundError(f"Config file not found: {cfg_path}")
    return json.loads(cfg_path.read_text(encoding="utf-8"))


try:
    CONFIG: dict[str, Any] = _load_config()
    VM: VMManager | None = VMManager(vmrun_path=CONFIG["vmrun_path"], vmx_path=CONFIG["vmx_path"])
except FileNotFoundError:
    CONFIG = {}
    VM = None

mcp = MCPServer("remote-cua-ops")


def _require_vm() -> VMManager:
    global CONFIG, VM
    if VM is None:
        CONFIG = _load_config()
        VM = VMManager(vmrun_path=CONFIG["vmrun_path"], vmx_path=CONFIG["vmx_path"])
    return VM


def _worker_base_url() -> str:
    ip = CONFIG.get("vm_ip") or (_require_vm().get_ip())
    if not ip:
        raise RuntimeError("Cannot determine VM IP. Ensure the VM is running with VMware Tools active.")
    return f"http://{ip}:{CONFIG['worker_port']}"


def _headers() -> dict[str, str]:
    token = CONFIG.get("worker_token", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float | httpx.Timeout | None = None,
) -> dict[str, Any]:
    req_timeout = timeout if timeout is not None else CONFIG.get("request_timeout_sec", 30)
    url = _worker_base_url() + path
    with httpx.Client(timeout=req_timeout, trust_env=False) as client:
        resp = client.request(method, url, headers=_headers(), params=params, json=json_body)
        resp.raise_for_status()
        return resp.json()


def _blocked_response(reason: str | None, command: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "blocked": True,
        "reason": f"Dangerous command detected: {reason}",
        "command": command,
        "instruction": "Ask the user for explicit approval, then call again with confirm_dangerous=True.",
    }
    payload.update(extra)
    return payload


def _normalize_region(region: list[int] | None) -> list[int] | None:
    if region is None:
        return None
    if len(region) != 4:
        raise ValueError("region must be a 4-element list: [x, y, width, height]")
    x, y, w, h = (int(v) for v in region)
    if w <= 0 or h <= 0:
        raise ValueError("region width and height must be positive integers")
    return [x, y, w, h]


def _screenshot_to_content(data: dict[str, Any], extra_meta: dict[str, Any] | None = None) -> list[ImageContent | TextContent]:
    meta: dict[str, Any] = {
        "screen_width": data["screen_width"],
        "screen_height": data["screen_height"],
        "image_width": data["image_width"],
        "image_height": data["image_height"],
        "grid": bool(data.get("grid", False)),
    }
    if data.get("region") is not None:
        rx, ry, rw, rh = data["region"]
        meta["region"] = [rx, ry, rw, rh]
        meta["note"] = (
            f"Cropped to real screen region [x={rx}, y={ry}, w={rw}, h={rh}] within "
            f"{data['screen_width']}x{data['screen_height']}. Grid labels and click coordinates use real screen coordinates."
        )
    else:
        meta["note"] = "Use screen_width x screen_height coordinates when calling vm_click / vm_move / vm_drag."
    if extra_meta:
        meta.update(extra_meta)
    return [
        ImageContent(type="image", data=data["image_base64"], mimeType=data["mime_type"]),
        TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)),
    ]


# ---------------------------------------------------------------------------
# 1. VM Lifecycle & Human-in-the-Loop Tools
# ---------------------------------------------------------------------------


def _probe_worker_health(ip: str) -> tuple[dict[str, Any] | None, str | None]:
    """Probe /health on a candidate VM IP without permanently mutating CONFIG['vm_ip']."""
    prev_ip = CONFIG.get("vm_ip")
    CONFIG["vm_ip"] = ip
    try:
        return _request("GET", "/health", timeout=HEALTH_PROBE_TIMEOUT), None
    except Exception as exc:
        return None, str(exc)
    finally:
        if prev_ip is None:
            CONFIG.pop("vm_ip", None)
        else:
            CONFIG["vm_ip"] = prev_ip


@mcp.tool()
def vm_status() -> dict[str, Any]:
    """Check whether the background Windows Server VM is running, its IP, and Worker daemon health."""
    vm = _require_vm()
    running = vm.is_running()
    ip: str | None = None
    ip_source: str | None = None
    vmrun_ip: str | None = None
    worker_health: dict[str, Any] | None = None
    worker_error: str | None = None

    if running:
        configured_ip = str(CONFIG["vm_ip"]) if CONFIG.get("vm_ip") else None
        vmrun_ip = vm.get_ip()

        if vmrun_ip and vmrun_ip != configured_ip:
            health, err = _probe_worker_health(vmrun_ip)
            if health is not None:
                ip = vmrun_ip
                ip_source = "vmrun"
                CONFIG["vm_ip"] = vmrun_ip
                worker_health = health
            elif configured_ip:
                # vmrun may report an unreachable VPN tunnel IP (e.g. EasyConnect);
                # keep CONFIG["vm_ip"] on the configured NAT IP and probe it instead.
                ip = configured_ip
                ip_source = "config_fallback"
                worker_health, worker_error = _probe_worker_health(configured_ip)
            else:
                ip = vmrun_ip
                ip_source = "vmrun"
                worker_error = err
        elif vmrun_ip:
            ip = vmrun_ip
            ip_source = "vmrun"
            worker_health, worker_error = _probe_worker_health(vmrun_ip)
        elif configured_ip:
            ip = configured_ip
            ip_source = "config_fallback"
            worker_health, worker_error = _probe_worker_health(configured_ip)

    result: dict[str, Any] = {
        "vm_running": running,
        "vm_ip": ip,
        "ip_source": ip_source,
        "worker_health": worker_health,
        "worker_error": worker_error,
    }
    if vmrun_ip and vmrun_ip != ip:
        result["vmrun_ip"] = vmrun_ip
    return result


@mcp.tool()
def vm_start_nogui() -> dict[str, Any]:
    """Start the VM silently in nogui background mode (never steals host focus/mouse/keyboard)."""
    res = _require_vm().start_nogui()
    vmrun_ip = res.get("ip")
    if vmrun_ip:
        configured_ip = str(CONFIG["vm_ip"]) if CONFIG.get("vm_ip") else None
        if not configured_ip or vmrun_ip == configured_ip:
            CONFIG["vm_ip"] = vmrun_ip
        else:
            health, _ = _probe_worker_health(vmrun_ip)
            if health is not None:
                CONFIG["vm_ip"] = vmrun_ip
    return res


@mcp.tool()
def vm_suspend() -> dict[str, Any]:
    """Suspend the VM to free host RAM while preserving all open VPN/mstsc/Xshell sessions."""
    return _require_vm().suspend()


@mcp.tool()
def vm_snapshot(name: str) -> dict[str, Any]:
    """Create a VMware snapshot of the ops VM for safe rollback."""
    return _require_vm().snapshot(name)


@mcp.tool()
def request_human_takeover(reason: str, open_vm_window: bool = True) -> dict[str, Any]:
    """Pause and notify the user to manually handle 2FA / VPN QR scan / CAPTCHA inside the VM."""
    gui_result = _require_vm().open_gui() if open_vm_window else None
    return {
        "status": "HUMAN_TAKEOVER_REQUIRED",
        "reason": reason,
        "gui_opened": bool(gui_result and gui_result.get("ok")),
        "instruction": "Please complete the manual step inside the VM window, then tell the agent to resume.",
    }


# ---------------------------------------------------------------------------
# 2. Screen Capture & Window Management (Zero Host Mouse/Keyboard Usage)
# ---------------------------------------------------------------------------


@mcp.tool()
def vm_screenshot(
    max_width: int = 1280,
    quality: int = 80,
    grid: bool = False,
    region: list[int] | None = None,
) -> list[ImageContent | TextContent]:
    """Capture the VM screen in the background. Supports optional coordinate grid overlay and [x, y, w, h] HD region crop."""
    norm_region = _normalize_region(region)
    params: dict[str, Any] = {"max_width": max_width, "quality": quality}
    if grid:
        params["grid"] = "true"
    if norm_region is not None:
        params["region"] = ",".join(str(v) for v in norm_region)
    data = _request("GET", "/screenshot", params=params)
    return _screenshot_to_content(data)


@mcp.tool()
def vm_list_windows() -> dict[str, Any]:
    """List visible top-level windows inside the VM (titles, process names, PIDs, positions)."""
    return _request("GET", "/windows")


@mcp.tool()
def vm_focus_window(title_contains: str = "", pid: int = 0) -> dict[str, Any]:
    """Bring a window inside the VM to foreground by partial title or PID (does not affect host focus)."""
    return _request("POST", "/windows/focus", json_body={"title_contains": title_contains, "pid": pid})


# ---------------------------------------------------------------------------
# 3. Mouse, Keyboard, Batch & Clipboard Tools (Executed Inside VM via SendInput)
# ---------------------------------------------------------------------------


@mcp.tool()
def vm_click(x: int, y: int, button: str = "left", clicks: int = 1) -> dict[str, Any]:
    """Click at (x, y) in VM screen coordinates. button: left | right | middle; clicks: 1 | 2."""
    return _request("POST", "/mouse/click", json_body={"x": x, "y": y, "button": button, "clicks": clicks})


@mcp.tool()
def vm_move(x: int, y: int) -> dict[str, Any]:
    """Move VM cursor to (x, y)."""
    return _request("POST", "/mouse/move", json_body={"x": x, "y": y})


@mcp.tool()
def vm_drag(x1: int, y1: int, x2: int, y2: int, steps: int = 20) -> dict[str, Any]:
    """Drag left mouse button from (x1, y1) to (x2, y2) inside the VM."""
    return _request("POST", "/mouse/drag", json_body={"x1": x1, "y1": y1, "x2": x2, "y2": y2, "steps": steps})


@mcp.tool()
def vm_scroll(delta: int, x: int = -1, y: int = -1) -> dict[str, Any]:
    """Scroll mouse wheel inside the VM. Positive delta scrolls up (+120), negative scrolls down (-120)."""
    return _request("POST", "/mouse/scroll", json_body={"x": x, "y": y, "delta": delta})


@mcp.tool()
def vm_type_text(text: str, press_enter: bool = False) -> dict[str, Any]:
    """Type Unicode text into the currently focused VM window (bypasses IME)."""
    return _request("POST", "/keyboard/type", json_body={"text": text, "press_enter": press_enter})


@mcp.tool()
def vm_paste_text(
    text: str,
    press_enter: bool = False,
    shortcut: str = "ctrl+v",
    x: int = -1,
    y: int = -1,
    confirm_dangerous: bool = False,
) -> dict[str, Any]:
    """Paste text into the VM via clipboard (ideal for Xshell/mstsc). shortcut: ctrl+v | shift+insert | right_click (optional x, y)."""
    is_safe, reason = check_command_safety(text)
    if not is_safe and not confirm_dangerous:
        return _blocked_response(reason, text)
    return _request(
        "POST",
        "/keyboard/paste",
        json_body={"text": text, "press_enter": press_enter, "shortcut": shortcut, "x": x, "y": y},
    )


@mcp.tool()
def vm_hotkey(keys: list[str]) -> dict[str, Any]:
    """Press a key combination inside the VM, e.g. ['ctrl', 'c'], ['alt', 'tab'], ['win', 'r'], ['enter']."""
    return _request("POST", "/keyboard/hotkey", json_body={"keys": keys})


@mcp.tool()
def vm_act_batch(
    actions: list[dict[str, Any]],
    screenshot_after: bool = True,
    grid: bool = False,
    region: list[int] | None = None,
    max_width: int = 1280,
    quality: int = 80,
    confirm_dangerous: bool = False,
) -> list[ImageContent | TextContent] | dict[str, Any]:
    """Execute a sequence of GUI actions in one round-trip, optionally capturing a final screenshot.

    Supported action types: click, move, drag, scroll, focus_window, hotkey, type, paste, sleep (max 15000ms), wait_settle.
    All 'type' and 'paste' actions are validated by safety.py before execution; any unsafe step blocks the whole batch.
    """
    norm_region = _normalize_region(region)
    estimated_ms = 0

    for idx, action in enumerate(actions):
        if not isinstance(action, dict):
            raise ValueError(f"Action at index {idx} must be an object/dict")
        act_type = str(action.get("type", "")).strip().lower()
        if act_type not in SUPPORTED_BATCH_ACTIONS:
            raise ValueError(f"Unsupported batch action type at index {idx}: {act_type!r}")

        if act_type in ("type", "paste"):
            text = str(action.get("text", ""))
            is_safe, reason = check_command_safety(text)
            if not is_safe and not confirm_dangerous:
                return _blocked_response(reason, text, step_index=idx, action_type=act_type)

        if act_type == "sleep":
            ms = max(0, min(int(action.get("ms", 0)), 15000))
            estimated_ms += ms
        elif act_type == "wait_settle":
            t_ms = max(200, min(int(action.get("timeout_ms", 6000)), 30000))
            estimated_ms += t_ms
        else:
            estimated_ms += 400

    req_timeout = max(float(CONFIG.get("request_timeout_sec", 30)), estimated_ms / 1000.0 + 20.0)
    payload: dict[str, Any] = {
        "actions": actions,
        "screenshot_after": screenshot_after,
        "grid": grid,
        "max_width": max_width,
        "quality": quality,
    }
    if norm_region is not None:
        payload["region"] = norm_region

    data = _request("POST", "/actions/batch", json_body=payload, timeout=req_timeout)
    shot = data.get("screenshot")
    if isinstance(shot, dict) and "image_base64" in shot:
        extra = {
            "ok": data.get("ok", True),
            "executed": data.get("executed", len(actions)),
            "results": data.get("results", []),
        }
        return _screenshot_to_content(shot, extra_meta=extra)
    return data


@mcp.tool()
def vm_clipboard_get() -> dict[str, Any]:
    """Read current text from the VM clipboard."""
    return _request("GET", "/clipboard")


@mcp.tool()
def vm_clipboard_set(text: str) -> dict[str, Any]:
    """Write text to the VM clipboard."""
    return _request("POST", "/clipboard", json_body={"text": text})


@mcp.tool()
def vm_clipboard_set_files(paths: list[str]) -> dict[str, Any]:
    """Write a FileDropList (file paths inside the VM) into the VM clipboard via STA thread for RDP/Explorer paste."""
    cleaned = [str(p).strip() for p in paths if str(p).strip()]
    if not cleaned:
        raise ValueError("paths must be a non-empty list of VM file paths")
    return _request("POST", "/clipboard/files", json_body={"paths": cleaned})


# ---------------------------------------------------------------------------
# 4. Ops Shell, RDP Exec, File Transfer & Xshell Log Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def vm_exec_shell(
    command: str,
    shell: str = "powershell",
    timeout: int = 20,
    confirm_dangerous: bool = False,
) -> dict[str, Any]:
    """Execute a shell command directly inside the VM (powershell or cmd) with safety guardrails."""
    is_safe, reason = check_command_safety(command)
    if not is_safe and not confirm_dangerous:
        return _blocked_response(reason, command)
    req_timeout = max(float(CONFIG.get("request_timeout_sec", 30)), float(timeout) + 15.0)
    return _request(
        "POST",
        "/shell/exec",
        json_body={"command": command, "shell": shell, "timeout": timeout},
        timeout=req_timeout,
    )


@mcp.tool()
def vm_rdp_exec(
    command: str,
    click_x: int,
    click_y: int,
    timeout_sec: int = 20,
    expect_clipboard_back: bool = True,
    fallback_screenshot: bool = True,
    confirm_dangerous: bool = False,
) -> list[ImageContent | TextContent] | dict[str, Any]:
    """Execute a PowerShell command inside an open RDP terminal via right-click paste + sentinel clipboard capture.

    Falls back smoothly with clipboard_return_timed_out=True and an optional screenshot when reverse clipboard is blocked.
    """
    is_safe, reason = check_command_safety(command)
    if not is_safe and not confirm_dangerous:
        return _blocked_response(reason, command)

    clamped_timeout = max(2, min(int(timeout_sec), 180))
    req_timeout = max(float(CONFIG.get("request_timeout_sec", 30)), clamped_timeout + 15.0)
    data = _request(
        "POST",
        "/rdp/exec",
        json_body={
            "command": command,
            "click_x": click_x,
            "click_y": click_y,
            "timeout_sec": clamped_timeout,
            "expect_clipboard_back": expect_clipboard_back,
            "fallback_screenshot": fallback_screenshot,
        },
        timeout=req_timeout,
    )
    shot = data.pop("screenshot", None)
    if isinstance(shot, dict) and "image_base64" in shot:
        return _screenshot_to_content(shot, extra_meta=data)
    return data


@mcp.tool()
def vm_upload_file(local_path: str, vm_dest_path: str) -> dict[str, Any]:
    """Stream-upload a local host file directly to the VM and verify SHA256 integrity."""
    src = Path(local_path)
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Local file not found: {local_path}")
    if not vm_dest_path or not vm_dest_path.strip():
        raise ValueError("vm_dest_path must not be empty")

    local_size = src.stat().st_size
    hasher = hashlib.sha256()

    def _iter_file() -> Iterator[bytes]:
        with src.open("rb") as fh:
            while True:
                chunk = fh.read(FILE_TRANSFER_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                yield chunk

    url = _worker_base_url() + "/file/upload"
    headers = {
        **_headers(),
        "Content-Type": "application/octet-stream",
        "Content-Length": str(local_size),
    }
    with httpx.Client(timeout=FILE_TRANSFER_TIMEOUT, trust_env=False) as client:
        resp = client.post(url, headers=headers, params={"path": vm_dest_path}, content=_iter_file())
        resp.raise_for_status()
        remote = resp.json()

    local_sha256 = hasher.hexdigest()
    remote_sha256 = str(remote.get("sha256", "")).lower()
    remote_size = int(remote.get("size", -1))
    sha256_match = (remote_sha256 == local_sha256) and (remote_size == local_size)

    return {
        "ok": bool(remote.get("ok", False)) and sha256_match,
        "local_path": str(src),
        "vm_dest_path": remote.get("path", vm_dest_path),
        "size": local_size,
        "remote_size": remote_size,
        "local_sha256": local_sha256,
        "remote_sha256": remote_sha256,
        "sha256_match": sha256_match,
    }


@mcp.tool()
def vm_download_file(vm_path: str, local_dest_path: str) -> dict[str, Any]:
    """Stream-download a file from the VM to the local host and verify SHA256 if provided."""
    if not vm_path or not vm_path.strip():
        raise ValueError("vm_path must not be empty")
    dest = Path(local_dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    url = _worker_base_url() + "/file/download"
    hasher = hashlib.sha256()
    total_bytes = 0
    tmp_dest = dest.with_name(dest.name + ".cua_part")

    try:
        with httpx.Client(timeout=FILE_TRANSFER_TIMEOUT, trust_env=False) as client:
            with client.stream("GET", url, headers=_headers(), params={"path": vm_path}) as resp:
                resp.raise_for_status()
                remote_sha256 = resp.headers.get("X-File-SHA256", "").strip().lower()
                with tmp_dest.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=FILE_TRANSFER_CHUNK_SIZE):
                        if not chunk:
                            continue
                        hasher.update(chunk)
                        fh.write(chunk)
                        total_bytes += len(chunk)
        os.replace(tmp_dest, dest)
    except Exception:
        if tmp_dest.exists():
            try:
                tmp_dest.unlink()
            except OSError:
                pass
        raise

    local_sha256 = hasher.hexdigest()
    sha256_match = (remote_sha256 == local_sha256) if remote_sha256 else True
    return {
        "ok": sha256_match,
        "vm_path": vm_path,
        "local_dest_path": str(dest),
        "size": total_bytes,
        "local_sha256": local_sha256,
        "remote_sha256": remote_sha256 or None,
        "sha256_match": sha256_match,
    }


@mcp.tool()
def vm_read_xshell_log(path: str = "", lines: int = 100) -> dict[str, Any]:
    """Read the last N lines of an Xshell session log file (or the newest log in xshell_log_dir) as pure text."""
    target = path or CONFIG.get("xshell_log_dir", r"C:\xshell_logs")
    return _request("GET", "/log/tail", params={"path": target, "lines": lines})


# ---------------------------------------------------------------------------
# 5. Host Local Serial Port Tools (Direct COM Access Without VM Overhead)
# ---------------------------------------------------------------------------


@mcp.tool()
def serial_list_ports() -> list[dict]:
    """List serial (COM) ports attached directly to the host PC."""
    return list_serial_ports()


@mcp.tool()
def serial_send_command(
    port: str,
    command: str,
    baudrate: int = 115200,
    read_wait_sec: float = 1.5,
    confirm_dangerous: bool = False,
) -> dict[str, Any]:
    """Send a command directly to a host COM serial port and read the response."""
    is_safe, reason = check_command_safety(command)
    if not is_safe and not confirm_dangerous:
        return _blocked_response(reason, command)
    return send_serial_command(port=port, command=command, baudrate=baudrate, read_wait_sec=read_wait_sec)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
