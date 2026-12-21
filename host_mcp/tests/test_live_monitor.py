"""Unit & integration tests for silent SSE metadata stream, hotspot backoff, live OCR log, and background sentinel."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from remote_cua_mcp import live_monitor, server


@pytest.fixture(autouse=True)
def _reset_monitor_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    server._reset_live_monitor()
    server._WORKER_CAPABILITIES.clear()
    monkeypatch.setenv("REMOTE_CUA_LIVE_LOG_DIR", str(tmp_path / "live_logs"))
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
    yield
    server._reset_live_monitor()


def test_deduplicate_terminal_lines_handles_scroll_exact_dup_and_tail_update() -> None:
    # 1. Exact duplicate -> 0 new lines
    f1 = ["step 1 ok", "step 2 ok", "step 3 running..."]
    assert live_monitor.deduplicate_terminal_lines(f1, list(f1)) == []

    # 2. Scrolling terminal: top line scrolled out, 2 new lines appended at bottom
    f2 = ["step 2 ok", "step 3 running...", "step 4 ok", "[CUA_DONE]"]
    assert live_monitor.deduplicate_terminal_lines(f1, f2) == ["step 4 ok", "[CUA_DONE]"]

    # 3. In-place progress update on last line
    p1 = ["Downloading package...", "Progress: 40%"]
    p2 = ["Downloading package...", "Progress: 80%"]
    assert live_monitor.deduplicate_terminal_lines(p1, p2) == ["Progress: 80%"]


def test_level0_silent_default_fetches_zero_images_even_under_rapid_task_manager_events(tmp_path: Path) -> None:
    fetch_calls = 0
    ocr_calls = 0

    def fake_fetch(**kw: Any) -> dict[str, Any]:
        nonlocal fetch_calls
        fetch_calls += 1
        return {"image_base64": "SHOULD_NOT_BE_CALLED"}

    def fake_ocr(shot: dict[str, Any]) -> dict[str, Any]:
        nonlocal ocr_calls
        ocr_calls += 1
        return {"ocr_text": ""}

    mon = live_monitor.LiveFrameMonitor(
        base_url_fn=lambda: "http://127.0.0.1:18765",
        headers_fn=lambda: {},
        fetch_dirty_fn=fake_fetch,
        ocr_fn=fake_ocr,
        log_dir=tmp_path / "logs",
    )

    # Simulate 20 rapid Task Manager updates while neither live_ocr_log nor sentinel is enabled
    for i in range(1, 21):
        res = mon.process_frame_event(
            {
                "frame_seq": i,
                "dirty_rect": [100, 100, 640, 480],
                "changed_blocks": 60,
                "screen_width": 1920,
                "screen_height": 1080,
            },
            now=100.0 + i * 0.5,
        )
        assert res["log_ocr_ran"] is False
        assert res["sentinel_ocr_ran"] is False

    assert fetch_calls == 0
    assert ocr_calls == 0
    summary = mon.get_summary_for_status()
    assert summary["sse_events_received"] == 20
    assert summary["latest_frame_seq"] == 20


def test_live_ocr_log_enforces_region_isolation_rate_limit_dedup_and_auto_stop(tmp_path: Path) -> None:
    fetch_calls = 0
    ocr_outputs = [
        "Starting backup...\nTable A exported",
        "Table A exported\nTable B exported\n[CUA_DONE] exit=0",
        "Should never be read after auto-stop",
    ]

    def fake_fetch(**kw: Any) -> dict[str, Any]:
        nonlocal fetch_calls
        fetch_calls += 1
        assert kw["full_region"] is True
        return {"image_base64": f"IMG_{fetch_calls}", "screen_width": 1920, "screen_height": 1080}

    def fake_ocr(shot: dict[str, Any]) -> dict[str, Any]:
        idx = int(shot["image_base64"].split("_")[1]) - 1
        return {"ocr_text": ocr_outputs[idx]}

    mon = live_monitor.LiveFrameMonitor(
        base_url_fn=lambda: "http://127.0.0.1:18765",
        headers_fn=lambda: {},
        fetch_dirty_fn=fake_fetch,
        ocr_fn=fake_ocr,
        log_dir=tmp_path / "logs",
    )

    st = mon.start_live_ocr_log(
        region=[0, 100, 800, 600],
        ttl_minutes=15,
        min_interval_ms=1000,
        stop_on_contains="[CUA_DONE]",
        auto_stop_on_match=True,
        session_name="deploy_test",
        start_stream=False,
    )
    assert st["active"] is True

    # 1. Task Manager outside terminal_region -> completely ignored (0 fetches)
    r_out = mon.process_frame_event(
        {"frame_seq": 1, "dirty_rect": [1000, 100, 500, 400], "screen_width": 1920, "screen_height": 1080},
        now=10.0,
    )
    assert r_out["log_ocr_ran"] is False
    assert fetch_calls == 0

    # 2. First terminal change -> OCR runs immediately
    r1 = mon.process_frame_event(
        {"frame_seq": 2, "dirty_rect": [40, 180, 400, 90], "screen_width": 1920, "screen_height": 1080},
        now=10.5,
    )
    assert r1["log_ocr_ran"] is True
    assert r1["log_new_lines"] == 2

    # 3. Change 300ms later (< 1000ms min_interval) -> throttled (0 fetches)
    r_throttled = mon.process_frame_event(
        {"frame_seq": 3, "dirty_rect": [40, 210, 400, 90], "screen_width": 1920, "screen_height": 1080},
        now=10.8,
    )
    assert r_throttled["log_ocr_ran"] is False
    assert fetch_calls == 1

    # 4. Change 1.1s later -> OCR runs, deduplicates "Table A exported", matches [CUA_DONE] and auto-stops!
    r2 = mon.process_frame_event(
        {"frame_seq": 4, "dirty_rect": [40, 240, 400, 90], "screen_width": 1920, "screen_height": 1080},
        now=11.6,
    )
    assert r2["log_ocr_ran"] is True
    assert r2["log_new_lines"] == 2

    # 5. Further change after auto-stop -> ignored
    r_after = mon.process_frame_event(
        {"frame_seq": 5, "dirty_rect": [40, 260, 400, 90], "screen_width": 1920, "screen_height": 1080},
        now=15.0,
    )
    assert r_after["log_ocr_ran"] is False
    assert fetch_calls == 2

    read_res = mon.read_live_ocr_log(tail_lines=50)
    assert read_res["active"] is False
    assert read_res["stop_matched"] is True
    assert read_res["matched_text"] == "[CUA_DONE]"
    assert read_res["ocr_runs"] == 2
    assert read_res["content"] == "Starting backup...\nTable A exported\nTable B exported\n[CUA_DONE] exit=0"
    assert Path(read_res["log_path"]).is_file()


def test_sentinel_hotspot_backoff_suppresses_task_manager_but_catches_kick_popup_in_other_region(
    tmp_path: Path,
) -> None:
    fetch_calls = 0
    next_ocr_text = "CPU 12% Memory 44% Ethernet 0 Kbps"

    def fake_fetch(**kw: Any) -> dict[str, Any]:
        nonlocal fetch_calls
        fetch_calls += 1
        assert kw["full_region"] is False
        return {"image_base64": f"DIRTY_{fetch_calls}", "screen_width": 1920, "screen_height": 1080}

    mon = live_monitor.LiveFrameMonitor(
        base_url_fn=lambda: "http://127.0.0.1:18765",
        headers_fn=lambda: {},
        fetch_dirty_fn=fake_fetch,
        ocr_fn=lambda shot: {"ocr_text": next_ocr_text},
        log_dir=tmp_path / "logs",
    )
    mon.start_sentinel(
        ttl_minutes=60,
        min_interval_ms=3000,
        min_changed_blocks=4,
        auto_pause_on_alert=True,
        start_stream=False,
    )

    task_mgr_rect = [1200, 120, 500, 380]
    # 4 benign Task Manager updates spaced 4s apart -> reaches flap_threshold=4, activates 10s backoff
    for i in range(4):
        res = mon.process_frame_event(
            {"frame_seq": i + 1, "dirty_rect": task_mgr_rect, "changed_blocks": 20, "screen_width": 1920, "screen_height": 1080},
            now=100.0 + i * 4.0,
        )
        assert res["sentinel_ocr_ran"] is True
        assert res["sentinel_alerted"] is False

    assert fetch_calls == 4

    # 5th & 6th Task Manager updates within the 10s backoff window (t=116, t=120) -> suppressed!
    for idx, t in enumerate((116.0, 120.0), start=5):
        res = mon.process_frame_event(
            {"frame_seq": idx, "dirty_rect": task_mgr_rect, "changed_blocks": 20, "screen_width": 1920, "screen_height": 1080},
            now=t,
        )
        assert res["sentinel_ocr_ran"] is False
    assert fetch_calls == 4
    assert mon.get_sentinel_status()["suppressed_hotspot_events"] == 2

    # Meanwhile a genuine kick-out modal appears in screen center (different bucket) -> caught immediately!
    next_ocr_text = "提示：您的账号已在其他设备登录，已被强制下线"
    res_kick = mon.process_frame_event(
        {"frame_seq": 7, "dirty_rect": [600, 380, 420, 180], "changed_blocks": 32, "screen_width": 1920, "screen_height": 1080},
        now=121.0,
    )
    assert res_kick["sentinel_ocr_ran"] is True
    assert res_kick["sentinel_alerted"] is True

    sen_st = mon.get_sentinel_status()
    assert sen_st["paused_on_alert"] is True
    assert sen_st["alert_count"] == 1
    assert any("强制下线" in kw for kw in sen_st["alerts"][0]["matched_keywords"])

    # While paused on alert, further events do NOT run OCR
    res_paused = mon.process_frame_event(
        {"frame_seq": 8, "dirty_rect": [100, 100, 400, 200], "changed_blocks": 25, "screen_width": 1920, "screen_height": 1080},
        now=140.0,
    )
    assert res_paused["sentinel_ocr_ran"] is False

    # Ack + resume clears alert and re-arms sentinel
    acked = mon.ack_sentinel_alerts(resume=True)
    assert acked["cleared_alerts"] == 1
    assert acked["alert_count"] == 0
    assert acked["paused_on_alert"] is False


def test_real_sse_stream_subscriber_end_to_end(tmp_path: Path) -> None:
    """Spin up a real local HTTP SSE endpoint mimicking Worker /frame/stream and verify live consumption + clean shutdown."""
    received_auth: list[str] = []

    class FakeSseHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received_auth.append(self.headers.get("Authorization", ""))
            if not self.path.startswith("/frame/stream"):
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            ready = {"ok": True, "frame_seq": 10, "screen_width": 1920, "screen_height": 1080}
            ev1 = {
                "ok": True,
                "changed": True,
                "frame_seq": 11,
                "dirty_rect": [500, 300, 400, 160],
                "changed_blocks": 18,
                "screen_width": 1920,
                "screen_height": 1080,
            }
            try:
                self.wfile.write(f"event: ready\ndata: {json.dumps(ready)}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(0.05)
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                self.wfile.write(f"id: 11\nevent: frame_change\ndata: {json.dumps(ev1)}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(0.5)
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeSseHandler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    mon = live_monitor.LiveFrameMonitor(
        base_url_fn=lambda: f"http://127.0.0.1:{port}",
        headers_fn=lambda: {"Authorization": "Bearer secret-tok"},
        fetch_dirty_fn=lambda **kw: {"image_base64": "DISCONNECT_IMG", "screen_width": 1920, "screen_height": 1080},
        ocr_fn=lambda shot: {"ocr_text": "VPN 连接已断开，请重新连接"},
        log_dir=tmp_path / "logs",
    )

    try:
        mon.start_sentinel(ttl_minutes=10, min_interval_ms=3000, start_stream=True)
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if mon.get_sentinel_status()["alert_count"] >= 1:
                break
            time.sleep(0.05)

        st = mon.get_sentinel_status()
        assert st["alert_count"] == 1
        assert "连接已断开" in st["alerts"][0]["matched_keywords"]
        assert mon.get_latest_frame_seq() == 11 or mon.get_summary_for_status()["latest_frame_seq"] == 11
        assert received_auth and received_auth[0] == "Bearer secret-tok"
    finally:
        mon.stop_all()
        httpd.shutdown()
        httpd.server_close()


def test_wait_text_reuses_sse_seq_skipping_frame_state_probe_and_mcp_tools_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server._WORKER_CAPABILITIES.add("dirty_rect_wait")
    mon = server._get_live_monitor()
    with mon._lock:
        mon._sse_connected = True
        mon._latest_frame_seq = 88

    paths_called: list[str] = []

    def fake_request(method: str, path: str, **kw: Any) -> dict[str, Any]:
        paths_called.append(path)
        if path == "/screenshot":
            return {"image_base64": "INIT", "mime_type": "image/jpeg", "screen_width": 1920, "screen_height": 1080, "image_width": 1920, "image_height": 1080}
        if path == "/frame/wait":
            assert kw["params"]["since_seq"] == 88
            return {
                "ok": True,
                "changed": True,
                "frame_seq": 89,
                "screen_width": 1920,
                "screen_height": 1080,
                "dirty_rect": [100, 100, 300, 80],
                "region": [90, 90, 320, 100],
                "image_base64": "HIT",
                "mime_type": "image/jpeg",
                "image_width": 320,
                "image_height": 100,
            }
        raise AssertionError(f"Unexpected call: {method} {path}")

    monkeypatch.setattr(server, "_request", fake_request)
    monkeypatch.setattr(
        server,
        "recognize_screenshot_data",
        lambda shot: {"ocr_available": True, "ocr_text": "ALL_OK" if shot["image_base64"] == "HIT" else "busy", "ocr_lines": []},
    )

    res = server.vm_act_batch(actions=[{"type": "wait_text", "contains": "ALL_OK", "timeout_ms": 5000}], screenshot_after=False)
    assert isinstance(res, dict)
    assert res["ok"] is True
    assert "/frame/state" not in paths_called
    assert "/frame/wait" in paths_called

    # Validate MCP tool wrappers validation
    with pytest.raises(ValueError, match="Unsupported vm_live_ocr_log action"):
        server.vm_live_ocr_log(action="invalid")
    with pytest.raises(ValueError, match="Unsupported vm_sentinel action"):
        server.vm_sentinel(action="invalid")
    assert server.vm_live_ocr_log(action="status")["active"] is False
    assert server.vm_sentinel(action="status")["active"] is False


def test_live_ocr_log_prunes_expired_and_excess_files_and_enforces_size_cap(tmp_path: Path) -> None:
    import os

    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()

    # 1. Create 1 expired log (10 days old) + 4 recent logs + 1 unrelated non-.log file
    expired_log = log_dir / "old_expired.log"
    expired_log.write_text("expired\n", encoding="utf-8")
    os.utime(expired_log, (now_ts - 10 * 86400, now_ts - 10 * 86400))

    recent_logs: list[Path] = []
    for idx in range(4):
        p = log_dir / f"recent_{idx}.log"
        p.write_text(f"recent {idx}\n", encoding="utf-8")
        t = now_ts - (400 - idx * 60)  # recent_0 is oldest, recent_3 is newest
        os.utime(p, (t, t))
        recent_logs.append(p)

    unrelated = log_dir / "keep_me.txt"
    unrelated.write_text("not a log", encoding="utf-8")

    # Configure max_age_days=7, max_files=3, max_bytes=300
    step_texts = [
        "line_1_" + ("A" * 120),
        "line_2_" + ("B" * 240),
        "line_3_after_cap_still_in_memory",
    ]
    call_idx = 0

    def fake_ocr(shot: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_idx
        txt = step_texts[call_idx]
        call_idx += 1
        return {"ocr_text": txt}

    mon = live_monitor.LiveFrameMonitor(
        base_url_fn=lambda: "http://127.0.0.1:18765",
        headers_fn=lambda: {},
        fetch_dirty_fn=lambda **kw: {"image_base64": "IMG", "screen_width": 1920, "screen_height": 1080},
        ocr_fn=fake_ocr,
        log_dir=log_dir,
        log_max_age_days=7.0,
        log_max_files=3,
        log_max_bytes=300,
    )

    st = mon.start_live_ocr_log(region=[0, 0, 800, 600], min_interval_ms=500, session_name="cap_test", start_stream=False)
    # Expired (1) + oldest 2 recent logs (4 recent + 1 new = 5 > max 3 -> prune 2) = 3 pruned total
    assert st["pruned_old_logs"] == 3
    assert not expired_log.exists()
    assert not recent_logs[0].exists()
    assert not recent_logs[1].exists()
    assert recent_logs[2].exists()
    assert recent_logs[3].exists()
    assert unrelated.exists()
    assert len(list(log_dir.glob("*.log"))) == 3

    # 2. Write lines exceeding 300-byte disk cap -> file caps cleanly while in-memory buffer keeps all lines
    for i in range(3):
        mon.process_frame_event(
            {"frame_seq": i + 1, "dirty_rect": [10, 10, 300, 100], "screen_width": 1920, "screen_height": 1080},
            now=100.0 + i * 2.0,
        )

    read_res = mon.read_live_ocr_log(tail_lines=50)
    assert read_res["file_capped"] is True
    assert "line_1_" in read_res["content"]
    assert "line_2_" in read_res["content"]
    assert "line_3_after_cap_still_in_memory" in read_res["content"]

    disk_text = Path(read_res["log_path"]).read_text(encoding="utf-8")
    assert "line_1_" in disk_text
    assert "Log file size cap reached" in disk_text
    assert "line_3_after_cap_still_in_memory" not in disk_text
