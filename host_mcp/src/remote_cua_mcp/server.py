"""Remote CUA MCP Server: background remote ops via VMware nogui VM + host OCR/CDP/serial tools."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent

from .fast_brain import FastBrainConfig, run_gui_goal
from .frame_stream import (
    list_frame_hooks,
    register_frame_hook,
    unregister_frame_hook,
    wait_for_filtered_frame_change,
)
from .live_monitor import LiveFrameMonitor
from .ocr_engine import (
    configure_ocr,
    get_ocr_runtime_info,
    locate_text_target,
    match_wait_condition,
    recognize_screenshot_data,
)
from .safety import check_command_safety, check_vm_file_path
from .serial_tools import list_serial_ports, send_serial_command
from .site_connect import (
    PlaybookStore,
    build_template_steps,
    execute_site_playbook,
    list_builtin_templates,
)
from .vm_manager import VMManager

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config.json"
LOCAL_WORKER_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "vm_worker" / "worker.ps1"

FILE_TRANSFER_CHUNK_SIZE = 1024 * 1024  # 1 MiB
FILE_TRANSFER_TIMEOUT = httpx.Timeout(connect=15.0, read=600.0, write=600.0, pool=15.0)
HEALTH_PROBE_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=5.0)

WORKER_BATCH_ACTIONS = {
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
    "fill_file_dialog",
}

HOST_VISION_BATCH_ACTIONS = {
    "wait_text",
    "click_text",
}

SUPPORTED_BATCH_ACTIONS = WORKER_BATCH_ACTIONS | HOST_VISION_BATCH_ACTIONS

SUPPORTED_CDP_TAB_ACTIONS = {
    "list",
    "new",
    "activate",
    "navigate",
    "close",
}

SUPPORTED_CDP_ACTIONS = {
    "fill",
    "click",
    "select",
    "type",
    "key",
    "wait",
    "eval",
}

SUPPORTED_CDP_DOWNLOAD_ACTIONS = {
    "configure",
    "wait",
    "latest",
}

SUPPORTED_SESSION_STATE_ACTIONS = {
    "get",
    "merge",
    "set",
    "clear",
}

SUPPORTED_CONNECT_SITE_ACTIONS = {
    "connect",
    "record",
    "inspect",
    "list_templates",
    "clear_cache",
}

SUPPORTED_LIVE_OCR_LOG_ACTIONS = {
    "start",
    "read",
    "stop",
    "status",
}

SUPPORTED_SENTINEL_ACTIONS = {
    "start",
    "status",
    "stop",
    "ack",
}

_HTTP_CLIENT_LOCK = threading.Lock()
_HTTP_CLIENT: httpx.Client | None = None
_WORKER_CAPABILITIES: set[str] = set()
_PLAYBOOK_STORE = PlaybookStore()
_LIVE_MONITOR: LiveFrameMonitor | None = None


def _validate_cdp_port(cdp_port: int) -> int:
    port = int(cdp_port)
    if port < 1 or port > 65535:
        raise ValueError(f"cdp_port must be between 1 and 65535, got {cdp_port}")
    return port


def _load_config() -> dict[str, Any]:
    cfg_path = Path(os.environ.get("REMOTE_CUA_CONFIG", str(DEFAULT_CONFIG_PATH)))
    if not cfg_path.exists():
        raise FileNotFoundError(f"Config file not found: {cfg_path}")
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def _apply_ocr_config(cfg: dict[str, Any]) -> None:
    configure_ocr(
        device=str(cfg.get("ocr_device", "auto")),
        device_id=int(cfg.get("ocr_device_id", 0)),
        model_size=str(cfg.get("ocr_model_size", "small")),
    )


try:
    CONFIG: dict[str, Any] = _load_config()
    VM: VMManager | None = VMManager(vmrun_path=CONFIG["vmrun_path"], vmx_path=CONFIG["vmx_path"])
    _apply_ocr_config(CONFIG)
except FileNotFoundError:
    CONFIG = {}
    VM = None

mcp = MCPServer("remote-cua-ops")


def _require_vm() -> VMManager:
    global CONFIG, VM
    if VM is None:
        CONFIG = _load_config()
        VM = VMManager(vmrun_path=CONFIG["vmrun_path"], vmx_path=CONFIG["vmx_path"])
        _apply_ocr_config(CONFIG)
    return VM


def _worker_base_url() -> str:
    ip = CONFIG.get("vm_ip") or (_require_vm().get_ip())
    if not ip:
        raise RuntimeError("Cannot determine VM IP. Ensure the VM is running with VMware Tools active.")
    return f"http://{ip}:{CONFIG['worker_port']}"


def _headers() -> dict[str, str]:
    token = CONFIG.get("worker_token", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _get_http_client() -> httpx.Client:
    """Return a shared persistent HTTP/1.1 keep-alive client bypassing host proxies."""
    global _HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
            _HTTP_CLIENT = httpx.Client(
                trust_env=False,
                limits=httpx.Limits(
                    max_connections=16,
                    max_keepalive_connections=8,
                    keepalive_expiry=10.0,
                ),
            )
        return _HTTP_CLIENT


def _reset_http_client() -> None:
    """Close and reset the persistent HTTP client pool."""
    global _HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _HTTP_CLIENT is not None and not _HTTP_CLIENT.is_closed:
            try:
                _HTTP_CLIENT.close()
            except Exception:
                pass
        _HTTP_CLIENT = None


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
    upper_method = method.upper()
    client = _get_http_client()
    try:
        resp = client.request(upper_method, url, headers=_headers(), params=params, json=json_body, timeout=req_timeout)
        resp.raise_for_status()
        return resp.json()
    except (httpx.RemoteProtocolError, httpx.ReadError):
        # Stale keep-alive socket after Worker restart: rebuild pool and retry idempotent GET once.
        _reset_http_client()
        if upper_method == "GET":
            client = _get_http_client()
            resp = client.request(upper_method, url, headers=_headers(), params=params, json=json_body, timeout=req_timeout)
            resp.raise_for_status()
            return resp.json()
        raise


def _blocked_response(reason: str | None, command: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "blocked": True,
        "reason": f"Dangerous command detected: {reason}",
        "command": command,
        "instruction": "Ask the user for explicit approval, then call again with confirm_dangerous=True.",
    }
    payload.update(extra)
    return payload


def _blocked_path_response(reason: str | None, target_path: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "blocked": True,
        "reason": f"Protected VM path blocked: {reason}",
        "path": target_path,
        "instruction": "Use staging directories (e.g. C:\\cua_tmp\\) or ask the user for explicit approval with confirm_dangerous=True.",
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


def _compute_local_worker_sha256() -> str | None:
    if not LOCAL_WORKER_SCRIPT_PATH.is_file():
        return None
    return hashlib.sha256(LOCAL_WORKER_SCRIPT_PATH.read_bytes()).hexdigest().lower()


def _format_screenshot_output(
    data: dict[str, Any],
    *,
    extra_meta: dict[str, Any] | None = None,
    ocr: bool = False,
    ocr_boxes: bool = False,
    include_image: bool = True,
) -> list[ImageContent | TextContent] | dict[str, Any]:
    if data.get("unchanged") is True:
        unchanged_meta: dict[str, Any] = {
            "unchanged": True,
            "diff_ratio": data.get("diff_ratio", 0.0),
            "screen_width": data["screen_width"],
            "screen_height": data["screen_height"],
            "image_width": data.get("image_width"),
            "image_height": data.get("image_height"),
            "grid": bool(data.get("grid", False)),
        }
        if data.get("region") is not None:
            unchanged_meta["region"] = list(data["region"])
        if extra_meta:
            unchanged_meta.update(extra_meta)
        return unchanged_meta

    meta: dict[str, Any] = {
        "screen_width": data["screen_width"],
        "screen_height": data["screen_height"],
        "image_width": data["image_width"],
        "image_height": data["image_height"],
        "grid": bool(data.get("grid", False)),
    }
    if data.get("grayscale"):
        meta["grayscale"] = True
    if data.get("region") is not None:
        rx, ry, rw, rh = data["region"]
        meta["region"] = [rx, ry, rw, rh]
        meta["note"] = (
            f"Cropped to real screen region [x={rx}, y={ry}, w={rw}, h={rh}] within "
            f"{data['screen_width']}x{data['screen_height']}. Grid labels and click coordinates use real screen coordinates."
        )
    else:
        meta["note"] = "Use screen_width x screen_height coordinates when calling vm_click / vm_move / vm_drag."

    if ocr and "image_base64" in data:
        ocr_res = recognize_screenshot_data(data)
        meta["ocr_text"] = ocr_res["ocr_text"]
        if ocr_res.get("ocr_provider"):
            meta["ocr_provider"] = ocr_res["ocr_provider"]
        if ocr_boxes:
            meta["ocr_lines"] = ocr_res["ocr_lines"]

    if extra_meta:
        meta.update(extra_meta)

    if not include_image or "image_base64" not in data:
        return meta

    return [
        ImageContent(type="image", data=data["image_base64"], mimeType=data["mime_type"]),
        TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)),
    ]


def _screenshot_to_content(data: dict[str, Any], extra_meta: dict[str, Any] | None = None) -> list[ImageContent | TextContent]:
    res = _format_screenshot_output(data, extra_meta=extra_meta, ocr=False, ocr_boxes=False, include_image=True)
    assert isinstance(res, list)
    return res


def _fetch_for_live_monitor(
    *,
    since_seq: int = 0,
    region: list[int] | None = None,
    full_region: bool = False,
) -> dict[str, Any]:
    norm_region = _normalize_region(region)
    if full_region:
        return _fetch_worker_screenshot(
            max_width=0,
            quality=88,
            grid=False,
            norm_region=norm_region,
            grayscale=False,
            skip_if_unchanged=False,
        )
    params: dict[str, Any] = {
        "since_seq": max(0, int(since_seq)),
        "quality": 85,
        "max_width": 0,
    }
    if norm_region is not None:
        params["region"] = ",".join(str(v) for v in norm_region)
    return _request("GET", "/frame/dirty", params=params)


def _get_live_monitor() -> LiveFrameMonitor:
    global _LIVE_MONITOR
    if _LIVE_MONITOR is None:
        _LIVE_MONITOR = LiveFrameMonitor(
            base_url_fn=_worker_base_url,
            headers_fn=_headers,
            fetch_dirty_fn=_fetch_for_live_monitor,
            ocr_fn=recognize_screenshot_data,
        )
    return _LIVE_MONITOR


def _reset_live_monitor() -> None:
    global _LIVE_MONITOR
    if _LIVE_MONITOR is not None:
        try:
            _LIVE_MONITOR.stop_all()
        except Exception:
            pass
    _LIVE_MONITOR = None


# ---------------------------------------------------------------------------
# 1. VM Lifecycle, Drift Check, Keepalive & Session State Tools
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
    """Check whether the background Windows Server VM is running, its IP, Worker daemon health, and script drift."""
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

    if isinstance(worker_health, dict):
        caps = worker_health.get("capabilities")
        if isinstance(caps, list):
            _WORKER_CAPABILITIES.clear()
            _WORKER_CAPABILITIES.update(str(c) for c in caps)
            if "frame_stream_sse" in _WORKER_CAPABILITIES:
                _get_live_monitor().ensure_stream_running()
        if "script_sha256" in worker_health:
            local_sha = _compute_local_worker_sha256()
            remote_sha = str(worker_health.get("script_sha256") or "").strip().lower()
            if local_sha and remote_sha:
                result["local_worker_sha256"] = local_sha
                result["worker_drift"] = remote_sha != local_sha
    result["ocr_runtime"] = get_ocr_runtime_info()
    result["fast_brain_enabled"] = FastBrainConfig.from_dict(CONFIG.get("fast_brain")).enabled
    result["frame_hooks"] = list_frame_hooks()
    result["live_monitor"] = _get_live_monitor().get_summary_for_status()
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
    _get_live_monitor().stop_all()
    try:
        _request("POST", "/keepalive", json_body={"enabled": False}, timeout=HEALTH_PROBE_TIMEOUT)
    except Exception:
        pass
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


@mcp.tool()
def vm_keepalive(
    enabled: bool = True,
    interval_sec: int = 90,
    ttl_minutes: int = 120,
    x: int = -1,
    y: int = -1,
) -> dict[str, Any]:
    """Enable or disable a TTL-bounded idle mouse-nudge keepalive inside the VM to prevent bastion/WebRDP session timeouts during local coding."""
    return _request(
        "POST",
        "/keepalive",
        json_body={
            "enabled": bool(enabled),
            "interval_sec": max(15, min(int(interval_sec), 1800)),
            "ttl_minutes": max(1, min(int(ttl_minutes), 720)),
            "x": int(x),
            "y": int(y),
        },
    )


@mcp.tool()
def vm_session_state(
    action: str = "get",
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read or persist lightweight VM desktop runtime notes (active site, terminal region, taskbar coords, CDP tab IDs) across subagents.

    action: get | merge | set | clear.
    """
    act = str(action).strip().lower()
    if act not in SUPPORTED_SESSION_STATE_ACTIONS:
        raise ValueError(f"Unsupported session state action: {action!r}. Expected one of {sorted(SUPPORTED_SESSION_STATE_ACTIONS)}")
    if act == "get":
        return _request("GET", "/session/state")
    if act in ("merge", "set") and (state is None or not isinstance(state, dict)):
        raise ValueError(f"state must be a dict when action={act!r}")
    return _request("POST", "/session/state", json_body={"action": act, "state": state or {}})


# ---------------------------------------------------------------------------
# 2. Screen Capture, Offline Host OCR & Window Management
# ---------------------------------------------------------------------------


def _fetch_worker_screenshot(
    *,
    max_width: int = 1280,
    quality: int = 80,
    grid: bool = False,
    norm_region: list[int] | None = None,
    grayscale: bool = False,
    skip_if_unchanged: bool = False,
) -> dict[str, Any]:
    params: dict[str, Any] = {"max_width": max_width, "quality": quality}
    if grid:
        params["grid"] = "true"
    if norm_region is not None:
        params["region"] = ",".join(str(v) for v in norm_region)
    if grayscale:
        params["grayscale"] = "true"
    if skip_if_unchanged:
        params["skip_if_unchanged"] = "true"
    return _request("GET", "/screenshot", params=params)


@mcp.tool()
def vm_screenshot(
    max_width: int = 1280,
    quality: int = 80,
    grid: bool = False,
    region: list[int] | None = None,
    ocr: bool = False,
    ocr_boxes: bool = False,
    include_image: bool = True,
    grayscale: bool = False,
    skip_if_unchanged: bool = False,
    dirty_only: bool = False,
    since_seq: int = 0,
) -> list[ImageContent | TextContent] | dict[str, Any]:
    """Capture the VM screen in the background.

    Pass ocr=True, include_image=False to return pure OCR text JSON in 1 turn without saving/reading an image file.
    Pass dirty_only=True (optionally with since_seq) to fetch ONLY the latest 1:1 changed dirty rectangle from the VM frame monitor.
    """
    norm_region = _normalize_region(region)
    if dirty_only:
        params: dict[str, Any] = {
            "since_seq": max(0, int(since_seq)),
            "quality": max(20, min(int(quality), 100)),
            "max_width": 0 if (ocr and max_width == 1280) else max(0, int(max_width)),
        }
        if norm_region is not None:
            params["region"] = ",".join(str(v) for v in norm_region)
        if grayscale:
            params["grayscale"] = "true"
        data = _request("GET", "/frame/dirty", params=params)
        extra_dirty: dict[str, Any] = {
            "dirty_only": True,
            "frame_seq": data.get("frame_seq"),
            "dirty_rect": data.get("dirty_rect"),
        }
        return _format_screenshot_output(
            data,
            extra_meta=extra_dirty,
            ocr=ocr,
            ocr_boxes=ocr_boxes,
            include_image=include_image,
        )

    data = _fetch_worker_screenshot(
        max_width=max_width,
        quality=quality,
        grid=grid,
        norm_region=norm_region,
        grayscale=grayscale,
        skip_if_unchanged=skip_if_unchanged,
    )
    return _format_screenshot_output(
        data,
        ocr=ocr,
        ocr_boxes=ocr_boxes,
        include_image=include_image,
    )


@mcp.tool()
def vm_wait_screen_change(
    timeout_ms: int = 10000,
    settle_ms: int = 250,
    max_coalesce_ms: int = 0,
    region: list[int] | None = None,
    since_seq: int = 0,
    ocr: bool = True,
    ocr_boxes: bool = False,
    include_image: bool = False,
    quality: int = 88,
    max_width: int = 0,
    grayscale: bool = False,
    ignore_clock: bool = True,
    ignore_cursor_noise: bool = True,
) -> list[ImageContent | TextContent] | dict[str, Any]:
    """Wait via Worker background dirty-rect monitor for the next real visual change, then run incremental host GPU OCR on ONLY the changed area."""
    norm_region = _normalize_region(region)
    res = wait_for_filtered_frame_change(
        _request,
        since_seq=since_seq,
        timeout_ms=timeout_ms,
        settle_ms=settle_ms,
        max_coalesce_ms=max_coalesce_ms,
        region=norm_region,
        include_image=bool(ocr or include_image),
        quality=quality,
        max_width=max_width,
        grayscale=grayscale,
        ignore_clock=ignore_clock,
        ignore_cursor_noise=ignore_cursor_noise,
        base_timeout_sec=float(CONFIG.get("request_timeout_sec", 30)),
    )
    extra_meta: dict[str, Any] = {
        "changed": bool(res.get("changed", False)),
        "timed_out": bool(res.get("timed_out", False)),
        "coalesce_capped": bool(res.get("coalesce_capped", False)),
        "frame_seq": res.get("frame_seq"),
        "since_seq": res.get("since_seq"),
        "dirty_rect": res.get("dirty_rect"),
        "changed_blocks": res.get("changed_blocks"),
        "diff_ratio": res.get("diff_ratio"),
        "ignored_noise_events": res.get("ignored_noise_events", 0),
        "elapsed_ms": res.get("elapsed_ms"),
    }
    if not res.get("changed"):
        return {
            "ok": True,
            "unchanged": True,
            "screen_width": res.get("screen_width"),
            "screen_height": res.get("screen_height"),
            **extra_meta,
        }
    return _format_screenshot_output(
        res,
        extra_meta=extra_meta,
        ocr=ocr,
        ocr_boxes=ocr_boxes,
        include_image=include_image,
    )


@mcp.tool()
def vm_list_windows() -> dict[str, Any]:
    """List visible top-level windows inside the VM (titles, process names, PIDs, positions)."""
    return _request("GET", "/windows")


@mcp.tool()
def vm_focus_window(title_contains: str = "", pid: int = 0) -> dict[str, Any]:
    """Bring a window inside the VM to foreground by partial title or PID (does not affect host focus)."""
    return _request("POST", "/windows/focus", json_body={"title_contains": title_contains, "pid": pid})


# ---------------------------------------------------------------------------
# 3. Mouse, Keyboard, Batch (with wait_text / click_text / fill_file_dialog) & Clipboard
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


def _estimate_worker_batch_ms(worker_actions: list[dict[str, Any]]) -> int:
    estimated_ms = 0
    for action in worker_actions:
        act_type = str(action.get("type", "")).strip().lower()
        if act_type == "sleep":
            estimated_ms += max(0, min(int(action.get("ms", 0)), 15000))
        elif act_type == "wait_settle":
            estimated_ms += max(200, min(int(action.get("timeout_ms", 6000)), 30000))
        elif act_type == "fill_file_dialog":
            estimated_ms += max(500, min(int(action.get("timeout_ms", 8000)), 30000)) + 2500
        else:
            estimated_ms += 400
    return estimated_ms


def _run_host_wait_text(action: dict[str, Any], default_region: list[int] | None, step_index: int) -> tuple[dict[str, Any], dict[str, Any] | None]:
    contains = str(action.get("contains", "") or "")
    regex = str(action.get("regex", "") or "")
    case_sensitive = bool(action.get("case_sensitive", False))
    step_region = _normalize_region(action.get("region")) if action.get("region") is not None else default_region
    timeout_ms = max(500, min(int(action.get("timeout_ms", 30000)), 90000))
    interval_ms = max(250, min(int(action.get("interval_ms", 1500)), 10000))
    raw_min_interval = action.get("min_interval_ms")
    min_interval_ms = (
        max(100, min(int(raw_min_interval), 10000))
        if raw_min_interval is not None
        else min(interval_ms, 500)
    )
    raw_max_coalesce = action.get("max_coalesce_ms")
    max_coalesce_ms = (
        max(150, min(int(raw_max_coalesce), timeout_ms))
        if raw_max_coalesce is not None
        else min(timeout_ms, max(min_interval_ms * 2, 1500))
    )
    required = bool(action.get("required", True))
    explicit_event_driven = action.get("event_driven")
    use_event_driven = (
        bool(explicit_event_driven)
        if explicit_event_driven is not None
        else ("dirty_rect_wait" in _WORKER_CAPABILITIES)
    )

    started = time.monotonic()
    deadline = started + timeout_ms / 1000.0
    polls = 0
    last_shot: dict[str, Any] | None = None
    last_ocr_text = ""
    cursor_seq = 0
    last_ocr_ts: float | None = None

    while True:
        shot: dict[str, Any]
        if polls > 0 and use_event_driven:
            # Allow the first visual change immediately; throttle subsequent rapid-fire changes
            if polls >= 2 and last_ocr_ts is not None:
                cooldown_sec = (min_interval_ms / 1000.0) - (time.monotonic() - last_ocr_ts)
                if cooldown_sec > 0:
                    remaining_sec = deadline - time.monotonic()
                    if remaining_sec > 0:
                        time.sleep(min(cooldown_sec, remaining_sec))

            rem_ms = int(round((deadline - time.monotonic()) * 1000))
            if rem_ms <= 0:
                shot = {"unchanged": True}
            else:
                try:
                    ev = wait_for_filtered_frame_change(
                        _request,
                        since_seq=cursor_seq,
                        timeout_ms=rem_ms,
                        settle_ms=150,
                        max_coalesce_ms=min(rem_ms, max_coalesce_ms),
                        region=step_region,
                        include_image=True,
                        quality=88,
                        max_width=0,
                        base_timeout_sec=float(CONFIG.get("request_timeout_sec", 30)),
                    )
                    if ev.get("frame_seq"):
                        cursor_seq = int(ev["frame_seq"])
                    shot = ev if (ev.get("changed") and ev.get("image_base64")) else {"unchanged": True}
                except Exception:
                    use_event_driven = False
                    shot = _fetch_worker_screenshot(
                        max_width=0,
                        quality=85,
                        grid=False,
                        norm_region=step_region,
                        grayscale=False,
                        skip_if_unchanged=True,
                    )
        else:
            shot = _fetch_worker_screenshot(
                max_width=0,
                quality=85,
                grid=False,
                norm_region=step_region,
                grayscale=False,
                skip_if_unchanged=(polls > 0),
            )
            if polls == 0 and use_event_driven:
                sse_seq = _get_live_monitor().get_latest_frame_seq()
                if sse_seq > 0:
                    cursor_seq = sse_seq
                else:
                    try:
                        fstate = _request("GET", "/frame/state", timeout=HEALTH_PROBE_TIMEOUT)
                        cursor_seq = int(fstate.get("frame_seq", 0) or 0)
                    except Exception:
                        use_event_driven = False

        polls += 1
        if not shot.get("unchanged"):
            last_shot = shot
            ocr_data = recognize_screenshot_data(shot)
            last_ocr_ts = time.monotonic()
            last_ocr_text = str(ocr_data.get("ocr_text", ""))
            matched, matched_text = match_wait_condition(
                ocr_data,
                contains=contains,
                regex=regex,
                case_sensitive=case_sensitive,
            )
            if matched:
                elapsed_ms = int(round((time.monotonic() - started) * 1000))
                return (
                    {
                        "index": step_index,
                        "type": "wait_text",
                        "ok": True,
                        "matched": True,
                        "matched_text": matched_text,
                        "ocr_text": last_ocr_text,
                        "polls": polls,
                        "event_driven": use_event_driven,
                        "elapsed_ms": elapsed_ms,
                    },
                    last_shot,
                )

        now = time.monotonic()
        if now >= deadline:
            elapsed_ms = int(round((now - started) * 1000))
            step_res: dict[str, Any] = {
                "index": step_index,
                "type": "wait_text",
                "ok": not required,
                "matched": False,
                "timed_out": True,
                "ocr_text": last_ocr_text,
                "polls": polls,
                "event_driven": use_event_driven,
                "elapsed_ms": elapsed_ms,
            }
            if required:
                step_res["error"] = f"wait_text timed out after {timeout_ms}ms waiting for {contains or regex!r}"
            return step_res, last_shot

        if not use_event_driven:
            remaining = deadline - now
            time.sleep(min(interval_ms / 1000.0, max(0.05, remaining)))


def _run_host_click_text(action: dict[str, Any], default_region: list[int] | None, step_index: int) -> tuple[dict[str, Any], dict[str, Any]]:
    text = str(action.get("text", "") or "")
    contains = str(action.get("contains", "") or "")
    regex = str(action.get("regex", "") or "")
    target_idx = max(0, int(action.get("index", 0)))
    case_sensitive = bool(action.get("case_sensitive", False))
    button = str(action.get("button", "left") or "left")
    clicks = max(1, min(int(action.get("clicks", 1)), 3))
    offset_x = int(action.get("offset_x", 0))
    offset_y = int(action.get("offset_y", 0))
    required = bool(action.get("required", True))
    step_region = _normalize_region(action.get("region")) if action.get("region") is not None else default_region

    shot = _fetch_worker_screenshot(
        max_width=0,
        quality=88,
        grid=False,
        norm_region=step_region,
    )
    ocr_data = recognize_screenshot_data(shot)
    hit = locate_text_target(
        ocr_data,
        text=text,
        contains=contains,
        regex=regex,
        index=target_idx,
        case_sensitive=case_sensitive,
    )
    if hit is None:
        step_res: dict[str, Any] = {
            "index": step_index,
            "type": "click_text",
            "ok": not required,
            "matched": False,
            "ocr_text": ocr_data.get("ocr_text", ""),
        }
        if required:
            step_res["error"] = f"click_text target not found on screen: {text or contains or regex!r}"
        return step_res, shot

    click_x = int(hit["x"]) + offset_x
    click_y = int(hit["y"]) + offset_y
    _request("POST", "/mouse/click", json_body={"x": click_x, "y": click_y, "button": button, "clicks": clicks})
    return (
        {
            "index": step_index,
            "type": "click_text",
            "ok": True,
            "matched": True,
            "matched_text": hit["matched_text"],
            "x": click_x,
            "y": click_y,
            "rect": hit["rect"],
        },
        shot,
    )


@mcp.tool()
def vm_act_batch(
    actions: list[dict[str, Any]],
    screenshot_after: bool = True,
    grid: bool = False,
    region: list[int] | None = None,
    max_width: int = 1280,
    quality: int = 80,
    ocr: bool = False,
    ocr_boxes: bool = False,
    include_image: bool = True,
    grayscale: bool = False,
    skip_if_unchanged: bool = False,
    confirm_dangerous: bool = False,
) -> list[ImageContent | TextContent] | dict[str, Any]:
    """Execute a sequence of GUI and host-OCR actions in one round-trip, optionally returning a screenshot or pure OCR text.

    Supported action types:
    - GUI primitives: click, move, drag, scroll, focus_window, hotkey, type, paste, sleep (max 15000ms), wait_settle (supports region & require_change_first)
    - Win32 file dialog: fill_file_dialog ({type: 'fill_file_dialog', path: 'C:\\\\cua_tmp\\\\pkg.tar.gz', timeout_ms?: 8000})
    - Host offline OCR: wait_text ({type: 'wait_text', contains?|regex?, region?, timeout_ms?: 30000, interval_ms?: 1500}),
      click_text ({type: 'click_text', text?|contains?|regex?, region?, index?: 0, button?: 'left', clicks?: 1})
    All 'type'/'paste' payloads and 'fill_file_dialog' paths are validated by safety.py before execution.
    """
    norm_region = _normalize_region(region)
    has_host_vision_step = False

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
        elif act_type == "fill_file_dialog":
            fd_path = str(action.get("path", "")).strip()
            if not fd_path:
                raise ValueError(f"fill_file_dialog at index {idx} requires a non-empty 'path'")
            path_ok, path_reason = check_vm_file_path(fd_path)
            if not path_ok and not confirm_dangerous:
                return _blocked_path_response(path_reason, fd_path, step_index=idx, action_type=act_type)
        elif act_type == "wait_settle":
            if action.get("region") is not None:
                _normalize_region(action.get("region"))
        elif act_type == "wait_text":
            has_host_vision_step = True
            if not str(action.get("contains", "")).strip() and not str(action.get("regex", "")).strip():
                raise ValueError(f"wait_text at index {idx} requires 'contains' or 'regex'")
            if action.get("region") is not None:
                _normalize_region(action.get("region"))
        elif act_type == "click_text":
            has_host_vision_step = True
            if (
                not str(action.get("text", "")).strip()
                and not str(action.get("contains", "")).strip()
                and not str(action.get("regex", "")).strip()
            ):
                raise ValueError(f"click_text at index {idx} requires 'text', 'contains', or 'regex'")
            if action.get("region") is not None:
                _normalize_region(action.get("region"))

    # Fast path: single round-trip directly to VM Worker
    if not has_host_vision_step:
        estimated_ms = _estimate_worker_batch_ms(actions)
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
        if grayscale:
            payload["grayscale"] = True
        if skip_if_unchanged:
            payload["skip_if_unchanged"] = True

        data = _request("POST", "/actions/batch", json_body=payload, timeout=req_timeout)
        shot = data.get("screenshot")
        if isinstance(shot, dict) and ("image_base64" in shot or shot.get("unchanged") is True):
            extra = {
                "ok": data.get("ok", True),
                "executed": data.get("executed", len(actions)),
                "results": data.get("results", []),
            }
            return _format_screenshot_output(
                shot,
                extra_meta=extra,
                ocr=ocr,
                ocr_boxes=ocr_boxes,
                include_image=include_image,
            )
        return data

    # Host-orchestrated segmented path for wait_text / click_text
    all_results: list[dict[str, Any]] = []
    pending_worker: list[tuple[int, dict[str, Any]]] = []
    batch_ok = True
    batch_error: str | None = None

    def _flush_worker_segment() -> None:
        nonlocal pending_worker
        if not pending_worker:
            return
        seg_actions = [a for _, a in pending_worker]
        seg_indices = [orig_i for orig_i, _ in pending_worker]
        pending_worker = []
        seg_timeout = max(float(CONFIG.get("request_timeout_sec", 30)), _estimate_worker_batch_ms(seg_actions) / 1000.0 + 20.0)
        seg_res = _request(
            "POST",
            "/actions/batch",
            json_body={"actions": seg_actions, "screenshot_after": False},
            timeout=seg_timeout,
        )
        raw_step_list = list(seg_res.get("results") or [])
        for local_i, orig_idx in enumerate(seg_indices):
            item = dict(raw_step_list[local_i]) if local_i < len(raw_step_list) else {"type": seg_actions[local_i]["type"], "ok": True}
            item["index"] = orig_idx
            all_results.append(item)

    for idx, action in enumerate(actions):
        act_type = str(action.get("type", "")).strip().lower()
        if act_type in WORKER_BATCH_ACTIONS:
            pending_worker.append((idx, action))
            continue

        _flush_worker_segment()
        if act_type == "wait_text":
            step_res, _ = _run_host_wait_text(action, norm_region, idx)
        else:
            step_res, _ = _run_host_click_text(action, norm_region, idx)
        all_results.append(step_res)
        if not step_res.get("ok", True):
            batch_ok = False
            batch_error = str(step_res.get("error") or f"{act_type} failed at step {idx}")
            break

    if batch_ok and pending_worker:
        _flush_worker_segment()

    summary_meta: dict[str, Any] = {
        "ok": batch_ok,
        "executed": len(all_results),
        "results": all_results,
    }
    if batch_error:
        summary_meta["error"] = batch_error

    if screenshot_after:
        final_shot = _fetch_worker_screenshot(
            max_width=max_width,
            quality=quality,
            grid=grid,
            norm_region=norm_region,
            grayscale=grayscale,
            skip_if_unchanged=skip_if_unchanged,
        )
        return _format_screenshot_output(
            final_shot,
            extra_meta=summary_meta,
            ocr=ocr,
            ocr_boxes=ocr_boxes,
            include_image=include_image,
        )

    return summary_meta


@mcp.tool()
def vm_clipboard_get() -> dict[str, Any]:
    """Read current text from the VM clipboard."""
    return _request("GET", "/clipboard")


@mcp.tool()
def vm_clipboard_set(text: str) -> dict[str, Any]:
    """Write text to the VM clipboard."""
    return _request("POST", "/clipboard", json_body={"text": text})


@mcp.tool()
def vm_clipboard_set_files(paths: list[str], confirm_dangerous: bool = False) -> dict[str, Any]:
    """Write a FileDropList (file paths inside the VM) into the VM clipboard via STA thread for RDP/Explorer paste."""
    cleaned = [str(p).strip() for p in paths if str(p).strip()]
    if not cleaned:
        raise ValueError("paths must be a non-empty list of VM file paths")
    for p in cleaned:
        ok, reason = check_vm_file_path(p)
        if not ok and not confirm_dangerous:
            return _blocked_path_response(reason, p)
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
def vm_upload_file(local_path: str, vm_dest_path: str, confirm_dangerous: bool = False) -> dict[str, Any]:
    """Stream-upload a local host file directly to the VM and verify SHA256 integrity."""
    src = Path(local_path)
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Local file not found: {local_path}")
    if not vm_dest_path or not vm_dest_path.strip():
        raise ValueError("vm_dest_path must not be empty")
    path_ok, path_reason = check_vm_file_path(vm_dest_path)
    if not path_ok and not confirm_dangerous:
        return _blocked_path_response(path_reason, vm_dest_path)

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
def vm_download_file(vm_path: str, local_dest_path: str, confirm_dangerous: bool = False) -> dict[str, Any]:
    """Stream-download a file from the VM to the local host and verify SHA256 if provided."""
    if not vm_path or not vm_path.strip():
        raise ValueError("vm_path must not be empty")
    path_ok, path_reason = check_vm_file_path(vm_path)
    if not path_ok and not confirm_dangerous:
        return _blocked_path_response(path_reason, vm_path)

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
# 5. Chrome DevTools Protocol (CDP) Zero-Screenshot Browser & WebSSH Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def vm_cdp_launch(
    url: str = "",
    cdp_port: int = 9222,
    new_tab: bool = False,
    user_data_dir: str = r"C:\cua_chrome_profile",
    browser_path: str = "",
    wait_ms: int = 2500,
) -> dict[str, Any]:
    """Launch or attach to a CDP-enabled Chrome/Edge browser inside the VM (127.0.0.1:<cdp_port>).

    Uses an isolated profile directory (C:\\cua_chrome_profile by default) required by Chrome 136+,
    ignores self-signed HTTPS certificate errors, disables popup blocking, and leaves other Chrome windows intact.
    """
    port = _validate_cdp_port(cdp_port)
    req_timeout = max(float(CONFIG.get("request_timeout_sec", 30)), max(0, int(wait_ms)) / 1000.0 + 25.0)
    return _request(
        "POST",
        "/cdp/launch",
        json_body={
            "cdp_port": port,
            "url": url,
            "new_tab": bool(new_tab),
            "user_data_dir": user_data_dir,
            "browser_path": browser_path,
            "wait_ms": max(0, min(int(wait_ms), 20000)),
        },
        timeout=req_timeout,
    )


@mcp.tool()
def vm_cdp_tabs(
    action: str = "list",
    target_id: str = "",
    url_contains: str = "",
    title_contains: str = "",
    url: str = "",
    wait_ms: int = 2000,
    include_iframes: bool = False,
    cdp_port: int = 9222,
) -> dict[str, Any]:
    """Manage browser tabs (and optional cross-origin OOPIF iframe targets) via CDP without screenshots.

    action: list | new | activate | navigate | close.
    """
    port = _validate_cdp_port(cdp_port)
    act = str(action).strip().lower()
    if act not in SUPPORTED_CDP_TAB_ACTIONS:
        raise ValueError(f"Unsupported CDP tab action: {action!r}. Expected one of {sorted(SUPPORTED_CDP_TAB_ACTIONS)}")
    if act == "navigate" and not str(url).strip():
        raise ValueError("url is required when action='navigate'")
    req_timeout = max(float(CONFIG.get("request_timeout_sec", 30)), max(0, int(wait_ms)) / 1000.0 + 15.0)
    body: dict[str, Any] = {
        "cdp_port": port,
        "action": act,
        "target_id": target_id,
        "url_contains": url_contains,
        "title_contains": title_contains,
        "url": url,
        "wait_ms": max(0, min(int(wait_ms), 20000)),
    }
    if include_iframes:
        body["include_iframes"] = True
    return _request("POST", "/cdp/tabs", json_body=body, timeout=req_timeout)


@mcp.tool()
def vm_cdp_inspect(
    target_id: str = "",
    url_contains: str = "",
    title_contains: str = "",
    selector: str = "",
    include_elements: bool = True,
    include_text: bool = True,
    max_elements: int = 80,
    max_text_len: int = 4000,
    cdp_port: int = 9222,
) -> dict[str, Any]:
    """Inspect a browser tab's interactive DOM controls (piercing same-origin iframes & shadowRoot), visible text, and xterm.js/WebSSH buffer via CDP."""
    port = _validate_cdp_port(cdp_port)
    return _request(
        "POST",
        "/cdp/inspect",
        json_body={
            "cdp_port": port,
            "target_id": target_id,
            "url_contains": url_contains,
            "title_contains": title_contains,
            "selector": selector,
            "include_elements": bool(include_elements),
            "include_text": bool(include_text),
            "max_elements": max(1, min(int(max_elements), 300)),
            "max_text_len": max(100, min(int(max_text_len), 50000)),
        },
    )


@mcp.tool()
def vm_cdp_act(
    actions: list[dict[str, Any]],
    target_id: str = "",
    url_contains: str = "",
    title_contains: str = "",
    inspect_after: bool = False,
    max_elements: int = 80,
    max_text_len: int = 4000,
    cdp_port: int = 9222,
    confirm_dangerous: bool = False,
) -> dict[str, Any]:
    """Execute zero-screenshot browser & WebSSH actions via CDP (auto-piercing same-origin iframes) in one round-trip.

    Supported action types:
    - fill: {type: 'fill', selector?|placeholder?|name?, text: str, press_enter?: bool} (Vue/ElementUI v-model compatible)
    - click: {type: 'click', selector?, text?, text_contains?, tag?, index?: int, native_mouse?: bool}
    - select: {type: 'select', selector: str, value?|text?|text_contains?}
    - type: {type: 'type', text: str, selector?, click_focus?: bool, press_enter?: bool, delay_ms?: int} (ideal for WebSSH/Canvas)
    - key: {type: 'key', key: 'Enter'|'Tab'|'Escape'|'Ctrl+C'|'Ctrl+D'|'Ctrl+L'|...}
    - wait: {type: 'wait', ms?: int} or {type: 'wait', selector?|text_contains?, timeout_ms?: int, required?: bool}
    - eval: {type: 'eval', expression: str, await_promise?: bool}
    All 'fill', 'type', and 'eval' payloads are checked by safety.py; any dangerous command blocks the whole batch.
    """
    port = _validate_cdp_port(cdp_port)
    if not actions:
        raise ValueError("actions must be a non-empty list")

    estimated_ms = 0
    for idx, action in enumerate(actions):
        if not isinstance(action, dict):
            raise ValueError(f"CDP action at index {idx} must be an object/dict")
        act_type = str(action.get("type", "")).strip().lower()
        if act_type not in SUPPORTED_CDP_ACTIONS:
            raise ValueError(f"Unsupported CDP action type at index {idx}: {act_type!r}")

        if act_type in ("fill", "type"):
            text = str(action.get("text", ""))
            is_safe, reason = check_command_safety(text)
            if not is_safe and not confirm_dangerous:
                return _blocked_response(reason, text, step_index=idx, action_type=act_type)
        elif act_type == "eval":
            expr = str(action.get("expression", ""))
            is_safe, reason = check_command_safety(expr)
            if not is_safe and not confirm_dangerous:
                return _blocked_response(reason, expr, step_index=idx, action_type=act_type)

        if act_type == "wait":
            if action.get("selector") or action.get("text_contains"):
                estimated_ms += max(200, min(int(action.get("timeout_ms", 5000)), 30000))
            else:
                estimated_ms += max(0, min(int(action.get("ms", 500)), 30000))
        elif act_type == "type":
            chars = len(str(action.get("text", "")))
            delay = max(0, min(int(action.get("delay_ms", 6)), 200))
            estimated_ms += chars * (delay + 12) + 500
        elif act_type == "eval":
            estimated_ms += 5000
        else:
            estimated_ms += 600

    req_timeout = max(float(CONFIG.get("request_timeout_sec", 30)), estimated_ms / 1000.0 + 20.0)
    return _request(
        "POST",
        "/cdp/act",
        json_body={
            "cdp_port": port,
            "target_id": target_id,
            "url_contains": url_contains,
            "title_contains": title_contains,
            "actions": actions,
            "inspect_after": bool(inspect_after),
            "max_elements": max(1, min(int(max_elements), 300)),
            "max_text_len": max(100, min(int(max_text_len), 50000)),
        },
        timeout=req_timeout,
    )


@mcp.tool()
def vm_cdp_set_files(
    paths: list[str],
    selector: str = "",
    index: int = 0,
    trigger_selector: str = "",
    trigger_text: str = "",
    target_id: str = "",
    url_contains: str = "",
    title_contains: str = "",
    cdp_port: int = 9222,
    confirm_dangerous: bool = False,
) -> dict[str, Any]:
    """Silently inject VM file paths into a browser upload control via CDP (zero OS file dialogs, zero screenshots).

    Supports both static/hidden <input type='file'> (piercing shadowRoot & same-origin iframes) and dynamically created
    file choosers by passing trigger_selector or trigger_text (uses Page.setInterceptFileChooserDialog + trusted click).
    """
    port = _validate_cdp_port(cdp_port)
    cleaned = [str(p).strip() for p in paths if str(p).strip()]
    if not cleaned:
        raise ValueError("paths must be a non-empty list of VM file paths")
    for p in cleaned:
        ok, reason = check_vm_file_path(p)
        if not ok and not confirm_dangerous:
            return _blocked_path_response(reason, p)

    body: dict[str, Any] = {
        "cdp_port": port,
        "target_id": target_id,
        "url_contains": url_contains,
        "title_contains": title_contains,
        "selector": selector,
        "index": max(0, int(index)),
        "paths": cleaned,
    }
    if trigger_selector:
        body["trigger_selector"] = trigger_selector
    if trigger_text:
        body["trigger_text"] = trigger_text
    return _request("POST", "/cdp/files", json_body=body)


@mcp.tool()
def vm_cdp_download(
    action: str = "configure",
    download_dir: str = r"C:\cua_tmp\downloads",
    filename_contains: str = "",
    timeout_ms: int = 30000,
    since_utc_ticks: int = 0,
    cdp_port: int = 9222,
    confirm_dangerous: bool = False,
) -> dict[str, Any]:
    """Configure silent browser downloads via CDP Browser.setDownloadBehavior and await/inspect completed files with SHA256.

    action:
    - configure: point browser silent downloads to download_dir and return baseline_utc_ticks
    - wait: wait up to timeout_ms for a finished file (after .crdownload disappears) and return path, size, sha256
    - latest: inspect the newest completed file in download_dir
    """
    port = _validate_cdp_port(cdp_port)
    act = str(action).strip().lower()
    if act not in SUPPORTED_CDP_DOWNLOAD_ACTIONS:
        raise ValueError(f"Unsupported CDP download action: {action!r}. Expected one of {sorted(SUPPORTED_CDP_DOWNLOAD_ACTIONS)}")
    if not download_dir or not download_dir.strip():
        raise ValueError("download_dir must not be empty")
    ok, reason = check_vm_file_path(download_dir)
    if not ok and not confirm_dangerous:
        return _blocked_path_response(reason, download_dir)

    clamped_timeout = max(1000, min(int(timeout_ms), 180000))
    req_timeout = max(float(CONFIG.get("request_timeout_sec", 30)), clamped_timeout / 1000.0 + 15.0)
    return _request(
        "POST",
        "/cdp/download",
        json_body={
            "cdp_port": port,
            "action": act,
            "download_dir": download_dir.strip(),
            "filename_contains": filename_contains,
            "timeout_ms": clamped_timeout,
            "since_utc_ticks": int(since_utc_ticks),
        },
        timeout=req_timeout,
    )


# ---------------------------------------------------------------------------
# 6. Generic Site Entrance Templates, Replay Cache Self-Healing & Fast-Brain GUI Goal
# ---------------------------------------------------------------------------


@mcp.tool()
def vm_connect_site(
    site_slug: str = "",
    action: str = "connect",
    template: str = "",
    steps: list[dict[str, Any]] | None = None,
    params: dict[str, Any] | None = None,
    secrets: dict[str, str] | None = None,
    channel: str = "",
    notes: str = "",
    dry_run: bool = False,
    stop_on_keywords: list[str] | None = None,
    confirm_dangerous: bool = False,
) -> dict[str, Any]:
    """Connect to a remote site via built-in generic entrance templates or sanitized replay cache with Fail-Safe & self-healing fallback.

    action:
    - list_templates: list built-in parameterized entrance templates (web_portal, vpn_client, rdp_mstsc, remote_desktop)
    - inspect: inspect cached sanitized replay playbook for site_slug
    - record: sanitize (strip plaintext secrets to {{secret:*}}) and save verified connection steps for 2-5s 0-Token replay
    - clear_cache: delete cached replay playbook for site_slug
    - connect: replay cached playbook (if present) or execute built-in template/steps; halts on 2FA/kick/lock prompts or falls back cleanly to main Agent if UI changed
    """
    act = str(action or "connect").strip().lower()
    if act not in SUPPORTED_CONNECT_SITE_ACTIONS:
        raise ValueError(
            f"Unsupported vm_connect_site action: {action!r}. Expected one of {sorted(SUPPORTED_CONNECT_SITE_ACTIONS)}"
        )

    if act == "list_templates":
        return {"ok": True, "templates": list_builtin_templates()}

    if act == "inspect":
        cached = _PLAYBOOK_STORE.load(site_slug)
        return {"ok": True, "found": cached is not None, "playbook": cached}

    if act == "clear_cache":
        removed = _PLAYBOOK_STORE.clear(site_slug)
        return {"ok": True, "site_slug": site_slug, "removed": removed}

    if act == "record":
        steps_to_save = list(steps or [])
        if not steps_to_save and template:
            steps_to_save = build_template_steps(template, params=params)
        if not steps_to_save:
            raise ValueError("action='record' requires either 'steps' or 'template'")
        saved = _PLAYBOOK_STORE.save(
            site_slug,
            steps=steps_to_save,
            template=template,
            channel=channel,
            default_params=params,
            secrets=secrets,
            notes=notes,
        )
        return {"ok": True, "action": "record", "playbook": saved}

    # action == "connect"
    cached = _PLAYBOOK_STORE.load(site_slug) if not steps else None
    merged_params: dict[str, Any] = {}
    source = "inline_steps"
    resolved_template = template
    resolved_channel = channel
    exec_steps: list[dict[str, Any]]

    if steps:
        exec_steps = list(steps)
        merged_params.update(params or {})
    elif cached is not None and not template:
        exec_steps = list(cached.get("steps") or [])
        merged_params.update(cached.get("default_params") or {})
        merged_params.update(params or {})
        resolved_template = str(cached.get("template", "") or "")
        resolved_channel = channel or str(cached.get("channel", "") or "")
        source = "replay_cache"
    elif template:
        exec_steps = build_template_steps(template, params=params)
        merged_params.update(params or {})
        source = f"template:{template.strip().lower()}"
    else:
        return {
            "ok": False,
            "status": "no_playbook_found",
            "site_slug": site_slug,
            "available_templates": sorted(list_builtin_templates().keys()),
            "instruction": "No cached replay found for this site_slug. Pass template='web_portal'|'vpn_client'|'rdp_mstsc'|'remote_desktop' with params, or connect once with CDP/OCR and call vm_connect_site(action='record', ...).",
        }

    def _ocr_shot(region: list[int] | None = None) -> dict[str, Any]:
        res_shot = vm_screenshot(
            max_width=0,
            quality=85,
            region=region,
            ocr=True,
            ocr_boxes=False,
            include_image=False,
        )
        return res_shot if isinstance(res_shot, dict) else {}

    result = execute_site_playbook(
        site_slug=site_slug,
        steps=exec_steps,
        source=source,
        template=resolved_template,
        channel=resolved_channel,
        params=merged_params,
        secrets=secrets,
        dry_run=dry_run,
        stop_on_keywords=stop_on_keywords,
        confirm_dangerous=confirm_dangerous,
        cdp_launch_fn=vm_cdp_launch,
        cdp_act_fn=vm_cdp_act,
        cdp_inspect_fn=vm_cdp_inspect,
        act_batch_fn=vm_act_batch,
        focus_window_fn=vm_focus_window,
        screenshot_ocr_fn=_ocr_shot,
        session_state_fn=vm_session_state,
        exec_shell_fn=vm_exec_shell,
    )
    if result.get("ok") and not dry_run and source == "replay_cache":
        try:
            _PLAYBOOK_STORE.mark_success(site_slug)
        except Exception:
            pass
    return result


@mcp.tool()
def vm_run_gui_goal(
    goal: str,
    max_steps: int = 12,
    timeout_sec: int = 60,
    allowed_region: list[int] | None = None,
    stop_on_keywords: list[str] | None = None,
    settle_ms: int = 300,
    confirm_dangerous: bool = False,
) -> dict[str, Any]:
    """Delegate a bounded, icon-heavy or unfamiliar native GUI subtask to a pluggable event-driven sliding-window fast-brain executor.

    Opt-in via config.json `fast_brain` section (disabled by default; refuses non-local endpoints unless `allow_external_hosts=true`).
    Never leaks raw images into the main Agent context; enforces allowed_region, safety.py, and Fail-Safe keyword circuit breakers.
    """
    norm_region = _normalize_region(allowed_region)
    fb_cfg = FastBrainConfig.from_dict(CONFIG.get("fast_brain"))

    def _capture_frame(region: list[int] | None = None) -> dict[str, Any]:
        return _fetch_worker_screenshot(
            max_width=1280,
            quality=80,
            grid=False,
            norm_region=region,
            grayscale=False,
            skip_if_unchanged=False,
        )

    def _wait_change(
        since_seq: int = 0,
        timeout_ms: int = 4000,
        settle_ms: int = 300,
        region: list[int] | None = None,
    ) -> dict[str, Any]:
        try:
            return wait_for_filtered_frame_change(
                _request,
                since_seq=since_seq,
                timeout_ms=timeout_ms,
                settle_ms=settle_ms,
                max_coalesce_ms=min(timeout_ms, max(settle_ms * 4, 1500)),
                region=region,
                include_image=True,
                quality=80,
                max_width=1280,
                base_timeout_sec=float(CONFIG.get("request_timeout_sec", 30)),
            )
        except Exception:
            time.sleep(min(0.6, settle_ms / 1000.0))
            return {"changed": False, "unchanged": True}

    def _exec_primitive(action: dict[str, Any]) -> dict[str, Any]:
        act = action["action"]
        if act == "click":
            return vm_click(int(action["x"]), int(action["y"]), button="left", clicks=1)
        if act == "double_click":
            return vm_click(int(action["x"]), int(action["y"]), button="left", clicks=2)
        if act == "right_click":
            return vm_click(int(action["x"]), int(action["y"]), button="right", clicks=1)
        if act == "move":
            return vm_move(int(action["x"]), int(action["y"]))
        if act == "scroll":
            return vm_scroll(int(action.get("delta", -120)), int(action.get("x", -1)), int(action.get("y", -1)))
        if act == "type":
            return vm_type_text(str(action.get("text", "")), press_enter=bool(action.get("press_enter", False)))
        if act == "paste":
            return vm_paste_text(
                str(action.get("text", "")),
                press_enter=bool(action.get("press_enter", False)),
                confirm_dangerous=confirm_dangerous,
            )
        if act == "hotkey":
            return vm_hotkey([str(k) for k in (action.get("keys") or [])])
        if act == "wait":
            ms = max(50, min(int(action.get("ms", 500)), 5000))
            time.sleep(ms / 1000.0)
            return {"ok": True, "slept_ms": ms}
        raise ValueError(f"Unsupported primitive action: {act!r}")

    return run_gui_goal(
        goal=goal,
        cfg=fb_cfg,
        max_steps=max_steps,
        timeout_sec=timeout_sec,
        allowed_region=norm_region,
        stop_on_keywords=stop_on_keywords,
        settle_ms=settle_ms,
        confirm_dangerous=confirm_dangerous,
        capture_frame_fn=_capture_frame,
        wait_change_fn=_wait_change,
        ocr_fn=recognize_screenshot_data,
        execute_primitive_fn=_exec_primitive,
    )


# ---------------------------------------------------------------------------
# 6b. Silent SSE Frame Stream Consumers: Live Terminal OCR Log & Sentinel
# ---------------------------------------------------------------------------


@mcp.tool()
def vm_live_ocr_log(
    action: str = "status",
    region: list[int] | None = None,
    ttl_minutes: int = 15,
    min_interval_ms: int = 1000,
    stop_on_contains: str = "",
    stop_on_regex: str = "",
    auto_stop_on_match: bool = True,
    session_name: str = "",
    tail_lines: int = 120,
) -> dict[str, Any]:
    """Opt-in incremental local GPU OCR logger for <canvas>/one-way-clipboard terminals over passive SSE metadata stream.

    action:
    - start: start region-bound rate-limited (<= 1/s default) deduplicated OCR logging with auto-expiring TTL
    - read: read the last tail_lines of deduplicated plain-text terminal output (0 screenshots, 0 LLM calls during capture)
    - stop: stop logging and return final summary + tail_lines
    - status: inspect active state, remaining TTL, OCR runs, and stop_matched flag
    """
    act = str(action or "status").strip().lower()
    if act not in SUPPORTED_LIVE_OCR_LOG_ACTIONS:
        raise ValueError(
            f"Unsupported vm_live_ocr_log action: {action!r}. Expected one of {sorted(SUPPORTED_LIVE_OCR_LOG_ACTIONS)}"
        )
    mon = _get_live_monitor()
    if act == "status":
        return mon.get_live_ocr_log_status()
    if act == "read":
        return mon.read_live_ocr_log(tail_lines=tail_lines)
    if act == "stop":
        return mon.stop_live_ocr_log(tail_lines=tail_lines)
    norm_region = _normalize_region(region)
    return mon.start_live_ocr_log(
        region=norm_region,
        ttl_minutes=ttl_minutes,
        min_interval_ms=min_interval_ms,
        stop_on_contains=stop_on_contains,
        stop_on_regex=stop_on_regex,
        auto_stop_on_match=auto_stop_on_match,
        session_name=session_name,
    )


@mcp.tool()
def vm_sentinel(
    action: str = "status",
    ttl_minutes: int = 60,
    min_interval_ms: int = 5000,
    min_changed_blocks: int = 4,
    region: list[int] | None = None,
    extra_keywords: list[str] | None = None,
    auto_pause_on_alert: bool = True,
    resume: bool = False,
) -> dict[str, Any]:
    """Opt-in background disconnect/kick/security-popup sentinel over passive SSE metadata stream with hotspot backoff.

    action:
    - start: enable low-frequency (<= 1 per 5s default) local GPU OCR sentinel with Task-Manager anti-flap backoff & TTL
    - status: inspect sentinel status, suppressed hotspot counts, and recorded alerts
    - ack: acknowledge/clear recorded alerts (optionally resume=True if paused on alert)
    - stop: disable sentinel
    """
    act = str(action or "status").strip().lower()
    if act not in SUPPORTED_SENTINEL_ACTIONS:
        raise ValueError(
            f"Unsupported vm_sentinel action: {action!r}. Expected one of {sorted(SUPPORTED_SENTINEL_ACTIONS)}"
        )
    mon = _get_live_monitor()
    if act == "status":
        return mon.get_sentinel_status()
    if act == "stop":
        return mon.stop_sentinel()
    if act == "ack":
        return mon.ack_sentinel_alerts(resume=resume)
    norm_region = _normalize_region(region)
    return mon.start_sentinel(
        ttl_minutes=ttl_minutes,
        min_interval_ms=min_interval_ms,
        min_changed_blocks=min_changed_blocks,
        region=norm_region,
        extra_keywords=extra_keywords,
        auto_pause_on_alert=auto_pause_on_alert,
    )


# ---------------------------------------------------------------------------
# 7. Host Local Serial Port Tools (Direct COM Access Without VM Overhead)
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
