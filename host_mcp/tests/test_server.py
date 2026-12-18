"""Unit tests for server.py P0 & P1 capabilities."""

from __future__ import annotations

import hashlib
import http.server
import json
import socketserver
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.types import ImageContent, TextContent

from remote_cua_mcp import server


class FakeVM:
    def __init__(self, running: bool = True, ip: str | None = "10.0.0.10") -> None:
        self._running = running
        self._ip = ip

    def is_running(self) -> bool:
        return self._running

    def get_ip(self, wait: bool = False) -> str | None:
        return self._ip

    def start_nogui(self) -> dict[str, Any]:
        return {"ok": True, "ip": self._ip}


@pytest.fixture(autouse=True)
def reset_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server,
        "CONFIG",
        {
            "vmrun_path": "vmrun.exe",
            "vmx_path": "vm.vmx",
            "vm_ip": "192.0.2.10",
            "worker_port": 18765,
            "worker_token": "test-token",
            "request_timeout_sec": 30,
        },
    )


# ---------------------------------------------------------------------------
# P0 #1: vm_status fallback when VPN hides vmrun IP
# ---------------------------------------------------------------------------


def test_vm_status_uses_vmrun_ip_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "VM", FakeVM(running=True, ip="192.0.2.20"))
    called: list[tuple[str, str]] = []

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        called.append((method, path))
        return {"status": "ok"}

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_status()
    assert res["vm_running"] is True
    assert res["vm_ip"] == "192.0.2.20"
    assert res["ip_source"] == "vmrun"
    assert res["worker_health"] == {"status": "ok"}
    assert res["worker_error"] is None
    assert server.CONFIG["vm_ip"] == "192.0.2.20"
    assert called == [("GET", "/health")]


def test_vm_status_falls_back_to_config_ip_under_vpn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "VM", FakeVM(running=True, ip=None))
    called: list[tuple[str, str]] = []

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        called.append((method, path))
        return {"status": "ok", "hostname": "OPS-VM"}

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_status()
    assert res["vm_running"] is True
    assert res["vm_ip"] == "192.0.2.10"
    assert res["ip_source"] == "config_fallback"
    assert res["worker_health"] == {"status": "ok", "hostname": "OPS-VM"}
    assert res["worker_error"] is None
    assert called == [("GET", "/health")]


def test_vm_status_when_vm_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "VM", FakeVM(running=False, ip="192.0.2.10"))

    def fail_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("_request should not be called when VM is stopped")

    monkeypatch.setattr(server, "_request", fail_request)

    res = server.vm_status()
    assert res["vm_running"] is False
    assert res["vm_ip"] is None
    assert res["ip_source"] is None
    assert res["worker_health"] is None


def test_vm_status_falls_back_when_vmrun_returns_unreachable_vpn_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "VM", FakeVM(running=True, ip="17.254.254.117"))
    probed_ips: list[str] = []

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        assert method == "GET" and path == "/health"
        current_ip = server.CONFIG["vm_ip"]
        probed_ips.append(current_ip)
        if current_ip == "17.254.254.117":
            raise httpx.ConnectError("VPN tunnel IP unreachable")
        return {"status": "ok", "hostname": "OPS-VM"}

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_status()
    assert probed_ips == ["17.254.254.117", "192.0.2.10"]
    assert res["vm_running"] is True
    assert res["vm_ip"] == "192.0.2.10"
    assert res["ip_source"] == "config_fallback"
    assert res["vmrun_ip"] == "17.254.254.117"
    assert res["worker_health"] == {"status": "ok", "hostname": "OPS-VM"}
    assert res["worker_error"] is None
    assert server.CONFIG["vm_ip"] == "192.0.2.10"


def test_vm_status_keeps_config_ip_when_both_vmrun_and_config_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "VM", FakeVM(running=True, ip="17.254.254.117"))
    probed_ips: list[str] = []

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        probed_ips.append(server.CONFIG["vm_ip"])
        raise httpx.ConnectError(f"failed on {server.CONFIG['vm_ip']}")

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_status()
    assert probed_ips == ["17.254.254.117", "192.0.2.10"]
    assert res["vm_ip"] == "192.0.2.10"
    assert res["ip_source"] == "config_fallback"
    assert res["vmrun_ip"] == "17.254.254.117"
    assert res["worker_health"] is None
    assert "192.0.2.10" in res["worker_error"]
    assert server.CONFIG["vm_ip"] == "192.0.2.10"


def test_vm_start_nogui_does_not_overwrite_config_ip_with_unreachable_vpn_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "VM", FakeVM(running=True, ip="17.254.254.117"))

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        raise httpx.ConnectError("VPN tunnel IP unreachable")

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_start_nogui()
    assert res["ok"] is True
    assert server.CONFIG["vm_ip"] == "192.0.2.10"


# ---------------------------------------------------------------------------
# P0 #2: vm_act_batch safety interception & execution
# ---------------------------------------------------------------------------


def test_vm_act_batch_blocks_dangerous_paste_step(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Worker must not be called when any batch step is dangerous")

    monkeypatch.setattr(server, "_request", fail_request)

    res = server.vm_act_batch(
        actions=[
            {"type": "click", "x": 100, "y": 200},
            {"type": "paste", "text": "rm -rf /var/log/app", "press_enter": True},
        ]
    )
    assert isinstance(res, dict)
    assert res["blocked"] is True
    assert res["step_index"] == 1
    assert res["action_type"] == "paste"


def test_vm_act_batch_blocks_dangerous_type_step(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Worker must not be called when any batch step is dangerous")

    monkeypatch.setattr(server, "_request", fail_request)

    res = server.vm_act_batch(
        actions=[
            {"type": "type", "text": "DROP TABLE patients;", "press_enter": True},
        ]
    )
    assert isinstance(res, dict)
    assert res["blocked"] is True
    assert res["step_index"] == 0
    assert res["action_type"] == "type"


def test_vm_act_batch_allows_confirm_dangerous_and_returns_screenshot(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["method"] = method
        captured["path"] = path
        captured["json_body"] = kwargs["json_body"]
        return {
            "ok": True,
            "executed": 2,
            "results": [{"index": 0, "type": "paste", "ok": True}, {"index": 1, "type": "wait_settle", "ok": True}],
            "screenshot": {
                "image_base64": "AAAA",
                "mime_type": "image/jpeg",
                "screen_width": 1620,
                "screen_height": 918,
                "image_width": 1280,
                "image_height": 725,
                "grid": True,
            },
        }

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_act_batch(
        actions=[
            {"type": "paste", "text": "Stop-Process -Force -Name foo", "press_enter": True},
            {"type": "wait_settle", "timeout_ms": 3000},
        ],
        screenshot_after=True,
        grid=True,
        confirm_dangerous=True,
    )
    assert captured["method"] == "POST"
    assert captured["path"] == "/actions/batch"
    assert isinstance(res, list)
    assert isinstance(res[0], ImageContent)
    assert isinstance(res[1], TextContent)
    meta = json.loads(res[1].text)
    assert meta["ok"] is True
    assert meta["executed"] == 2
    assert meta["grid"] is True


def test_vm_act_batch_rejects_unknown_action_type() -> None:
    with pytest.raises(ValueError, match="Unsupported batch action type"):
        server.vm_act_batch(actions=[{"type": "teleport", "x": 1, "y": 2}])


# ---------------------------------------------------------------------------
# P0 #3: vm_screenshot grid & region
# ---------------------------------------------------------------------------


def test_vm_screenshot_passes_grid_and_region(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_params: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured_params.update(kwargs.get("params") or {})
        return {
            "image_base64": "BBBB",
            "mime_type": "image/jpeg",
            "screen_width": 1620,
            "screen_height": 918,
            "image_width": 400,
            "image_height": 300,
            "grid": True,
            "region": [100, 200, 400, 300],
        }

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_screenshot(grid=True, region=[100, 200, 400, 300])
    assert captured_params == {
        "max_width": 1280,
        "quality": 80,
        "grid": "true",
        "region": "100,200,400,300",
    }
    meta = json.loads(res[1].text)
    assert meta["grid"] is True
    assert meta["region"] == [100, 200, 400, 300]
    assert meta["screen_width"] == 1620


def test_vm_screenshot_invalid_region() -> None:
    with pytest.raises(ValueError):
        server.vm_screenshot(region=[10, 20, 0, 100])
    with pytest.raises(ValueError):
        server.vm_screenshot(region=[10, 20, 100])


# ---------------------------------------------------------------------------
# P0 #4: vm_paste_text right_click, vm_clipboard_set_files, vm_rdp_exec
# ---------------------------------------------------------------------------


def test_vm_paste_text_right_click_and_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs["json_body"])
        return {"ok": True}

    monkeypatch.setattr(server, "_request", fake_request)

    # Staging cleanup is allowed
    res = server.vm_paste_text(
        r"Remove-Item -Force C:\deploy_23033\ws_v2.dat",
        press_enter=True,
        shortcut="right_click",
        x=500,
        y=350,
    )
    assert res["ok"] is True
    assert captured["shortcut"] == "right_click"
    assert captured["x"] == 500
    assert captured["y"] == 350

    # Dangerous paste blocked
    blocked = server.vm_paste_text("rm -rf /", shortcut="right_click", x=500, y=350)
    assert blocked["blocked"] is True


def test_vm_clipboard_set_files(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        assert method == "POST"
        assert path == "/clipboard/files"
        return {"ok": True, "count": len(kwargs["json_body"]["paths"]), "paths": kwargs["json_body"]["paths"]}

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_clipboard_set_files([r"C:\cua_tmp\pkg.zip"])
    assert res["ok"] is True
    assert res["count"] == 1

    with pytest.raises(ValueError):
        server.vm_clipboard_set_files([])


def test_vm_rdp_exec_safety_and_fallback_screenshot(monkeypatch: pytest.MonkeyPatch) -> None:
    blocked = server.vm_rdp_exec("shutdown -r -t 0", click_x=400, click_y=300)
    assert isinstance(blocked, dict)
    assert blocked["blocked"] is True

    def fake_timeout_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        assert path == "/rdp/exec"
        return {
            "ok": False,
            "sentinel": "__CUA_DONE_abc__",
            "output": "",
            "clipboard_return_timed_out": True,
            "screenshot": {
                "image_base64": "CCCC",
                "mime_type": "image/jpeg",
                "screen_width": 1620,
                "screen_height": 918,
                "image_width": 1280,
                "image_height": 725,
                "grid": False,
            },
        }

    monkeypatch.setattr(server, "_request", fake_timeout_request)
    res = server.vm_rdp_exec("hostname", click_x=400, click_y=300, timeout_sec=5)
    assert isinstance(res, list)
    assert isinstance(res[0], ImageContent)
    meta = json.loads(res[1].text)
    assert meta["clipboard_return_timed_out"] is True


# ---------------------------------------------------------------------------
# P1 #5: Streaming file upload & download with SHA256 verification + trust_env=False
# ---------------------------------------------------------------------------


def test_vm_upload_and_download_file_streaming(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage_dir = tmp_path / "vm_store"
    storage_dir.mkdir()

    class MockWorkerHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            assert parsed.path == "/file/upload"
            assert self.headers.get("Authorization") == "Bearer test-token"
            qs = urllib.parse.parse_qs(parsed.query)
            dest = Path(qs["path"][0])
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
            sha = hashlib.sha256(body).hexdigest()
            payload = json.dumps({"ok": True, "path": str(dest), "size": len(body), "sha256": sha}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            assert parsed.path == "/file/download"
            assert self.headers.get("Authorization") == "Bearer test-token"
            qs = urllib.parse.parse_qs(parsed.query)
            src = Path(qs["path"][0])
            data = src.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("X-File-SHA256", sha)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    httpd = ThreadedServer(("127.0.0.1", 0), MockWorkerHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    try:
        server.CONFIG["vm_ip"] = "127.0.0.1"
        server.CONFIG["worker_port"] = port

        # Ensure host proxy env vars are ignored (trust_env=False)
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")

        local_src = tmp_path / "payload.bin"
        raw_bytes = b"remote-cua-ops-stream-test-" * 100_000  # ~2.7 MB (> 1 MiB chunk size)
        local_src.write_bytes(raw_bytes)
        expected_sha = hashlib.sha256(raw_bytes).hexdigest()

        vm_dest = storage_dir / "uploaded.bin"
        up_res = server.vm_upload_file(str(local_src), str(vm_dest))
        assert up_res["ok"] is True
        assert up_res["sha256_match"] is True
        assert up_res["local_sha256"] == expected_sha
        assert up_res["remote_sha256"] == expected_sha
        assert up_res["size"] == len(raw_bytes)

        local_dl = tmp_path / "downloaded.bin"
        dl_res = server.vm_download_file(str(vm_dest), str(local_dl))
        assert dl_res["ok"] is True
        assert dl_res["sha256_match"] is True
        assert dl_res["local_sha256"] == expected_sha
        assert local_dl.read_bytes() == raw_bytes
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_mcp_tools_registered_cleanly() -> None:
    tools = server.mcp._tool_manager.list_tools()
    names = {t.name for t in tools}
    for expected in (
        "vm_status",
        "vm_screenshot",
        "vm_act_batch",
        "vm_paste_text",
        "vm_clipboard_set_files",
        "vm_rdp_exec",
        "vm_upload_file",
        "vm_download_file",
        "vm_cdp_launch",
        "vm_cdp_tabs",
        "vm_cdp_inspect",
        "vm_cdp_act",
        "vm_cdp_set_files",
    ):
        assert expected in names, f"Missing registered MCP tool: {expected}"


# ---------------------------------------------------------------------------
# P2: Chrome CDP Zero-Screenshot Tools & Safety Guardrails
# ---------------------------------------------------------------------------


def test_vm_cdp_launch_and_port_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["method"] = method
        captured["path"] = path
        captured["json_body"] = kwargs["json_body"]
        return {"ok": True, "already_running": False, "cdp_port": 9222}

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_cdp_launch(url="https://192.168.63.236:2443/login", new_tab=True)
    assert res["ok"] is True
    assert captured["method"] == "POST"
    assert captured["path"] == "/cdp/launch"
    assert captured["json_body"]["url"] == "https://192.168.63.236:2443/login"
    assert captured["json_body"]["new_tab"] is True
    assert captured["json_body"]["user_data_dir"] == r"C:\cua_chrome_profile"

    with pytest.raises(ValueError, match="cdp_port"):
        server.vm_cdp_launch(cdp_port=70000)


def test_vm_cdp_tabs_validation_and_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["path"] = path
        captured["json_body"] = kwargs["json_body"]
        return {"ok": True, "action": kwargs["json_body"]["action"], "tabs": []}

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_cdp_tabs(action="navigate", url="https://example.local", title_contains="OSMS")
    assert res["ok"] is True
    assert captured["path"] == "/cdp/tabs"
    assert captured["json_body"]["action"] == "navigate"
    assert captured["json_body"]["title_contains"] == "OSMS"

    with pytest.raises(ValueError, match="Unsupported CDP tab action"):
        server.vm_cdp_tabs(action="reload_all")
    with pytest.raises(ValueError, match="url is required"):
        server.vm_cdp_tabs(action="navigate", url="   ")


def test_vm_cdp_inspect_clamping_and_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["path"] = path
        captured["json_body"] = kwargs["json_body"]
        return {"ok": True, "elements": [], "text": "hello"}

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_cdp_inspect(url_contains="2443", max_elements=999, max_text_len=10)
    assert res["ok"] is True
    assert captured["path"] == "/cdp/inspect"
    assert captured["json_body"]["max_elements"] == 300
    assert captured["json_body"]["max_text_len"] == 100


def test_vm_cdp_act_safety_interception_and_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Worker must not be called when any CDP action is dangerous")

    monkeypatch.setattr(server, "_request", fail_request)

    # 1. Dangerous WebSSH 'type' blocked
    blocked_type = server.vm_cdp_act(
        actions=[
            {"type": "click", "selector": ".xterm"},
            {"type": "type", "text": "rm -rf /home/app/publish", "press_enter": True},
        ]
    )
    assert blocked_type["blocked"] is True
    assert blocked_type["step_index"] == 1
    assert blocked_type["action_type"] == "type"

    # 2. Dangerous 'fill' blocked
    blocked_fill = server.vm_cdp_act(
        actions=[{"type": "fill", "selector": "#sql", "text": "DROP TABLE hd_patient;"}]
    )
    assert blocked_fill["blocked"] is True
    assert blocked_fill["step_index"] == 0
    assert blocked_fill["action_type"] == "fill"

    # 3. Dangerous 'eval' blocked
    blocked_eval = server.vm_cdp_act(
        actions=[{"type": "eval", "expression": "ws.send('systemctl stop hdis.service\\n')"}]
    )
    assert blocked_eval["blocked"] is True
    assert blocked_eval["step_index"] == 0
    assert blocked_eval["action_type"] == "eval"

    with pytest.raises(ValueError, match="non-empty"):
        server.vm_cdp_act(actions=[])
    with pytest.raises(ValueError, match="Unsupported CDP action type"):
        server.vm_cdp_act(actions=[{"type": "hover", "selector": "a"}])

    # 4. Safe execution & confirm_dangerous=True pass through
    captured: dict[str, Any] = {}

    def ok_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["path"] = path
        captured["json_body"] = kwargs["json_body"]
        return {"ok": True, "executed": len(kwargs["json_body"]["actions"])}

    monkeypatch.setattr(server, "_request", ok_request)

    ok_res = server.vm_cdp_act(
        actions=[
            {"type": "fill", "placeholder": "用户名", "text": "ops_user"},
            {"type": "click", "text": "登录"},
            {"type": "type", "text": "systemctl stop workschedule.service", "press_enter": True},
        ],
        inspect_after=True,
        confirm_dangerous=True,
    )
    assert ok_res["ok"] is True
    assert ok_res["executed"] == 3
    assert captured["path"] == "/cdp/act"
    assert captured["json_body"]["inspect_after"] is True


def test_vm_cdp_set_files_validation_and_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["path"] = path
        captured["json_body"] = kwargs["json_body"]
        return {"ok": True, "count": len(kwargs["json_body"]["paths"])}

    monkeypatch.setattr(server, "_request", fake_request)

    res = server.vm_cdp_set_files(
        paths=[r"C:\cua_tmp\part.00", r"C:\cua_tmp\part.01"],
        selector="input.el-upload__input",
    )
    assert res["ok"] is True
    assert res["count"] == 2
    assert captured["path"] == "/cdp/files"
    assert captured["json_body"]["selector"] == "input.el-upload__input"

    with pytest.raises(ValueError, match="non-empty"):
        server.vm_cdp_set_files(paths=["   "])
