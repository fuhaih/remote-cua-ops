"""Unit tests for v0.4 features: persistent pool, dirty-rect stream/hooks, site_connect templates/replay/Fail-Safe, and fast_brain."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from remote_cua_mcp import fast_brain, frame_stream, server, site_connect


@pytest.fixture(autouse=True)
def _clean_v04_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    server._WORKER_CAPABILITIES.clear()
    server._reset_http_client()
    frame_stream.clear_frame_hooks()
    monkeypatch.setattr(server, "_PLAYBOOK_STORE", site_connect.PlaybookStore(base_dir=tmp_path / "playbooks"))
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
# Module 1: Persistent HTTP pool, dirty-rect filtering, event hooks & event-driven wait_text
# ---------------------------------------------------------------------------


def test_persistent_http_client_reused_and_trust_env_disabled() -> None:
    c1 = server._get_http_client()
    c2 = server._get_http_client()
    assert c1 is c2
    assert c1._trust_env is False
    server._reset_http_client()
    c3 = server._get_http_client()
    assert c3 is not c1


def test_request_retries_idempotent_get_once_on_stale_keepalive(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    class FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"status": "ok", "reused": True}

    class FlakyClient:
        is_closed = False

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResp:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return FakeResp()

        def close(self) -> None:
            self.is_closed = True

    monkeypatch.setattr(server, "_get_http_client", lambda: FlakyClient())
    res = server._request("GET", "/health")
    assert attempts == 2
    assert res["status"] == "ok"


def test_dirty_rect_noise_filter_ignores_clock_and_cursor_but_passes_real_popup() -> None:
    # Bottom-right taskbar clock tick on 1920x1080 -> ignored
    assert frame_stream.is_ignorable_dirty_rect([1820, 1044, 80, 30], 1920, 1080) is True
    # Unless caller explicitly watches the clock region
    assert frame_stream.is_ignorable_dirty_rect([1820, 1044, 80, 30], 1920, 1080, watch_region=[1780, 1030, 140, 50]) is False
    # Tiny blinking cursor -> ignored
    assert frame_stream.is_ignorable_dirty_rect([300, 400, 6, 18], 1920, 1080) is True
    # Genuine dialog / log line update -> NOT ignored
    assert frame_stream.is_ignorable_dirty_rect([200, 180, 420, 160], 1920, 1080) is False


def test_vm_wait_screen_change_skips_clock_noise_dispatches_hook_and_ocrs_dirty_rect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook_events: list[dict[str, Any]] = []
    frame_stream.register_frame_hook("audit_observer", lambda ev: hook_events.append(ev))

    wait_calls = 0

    def fake_request(method: str, path: str, **kw: Any) -> dict[str, Any]:
        nonlocal wait_calls
        assert method == "GET" and path == "/frame/wait"
        wait_calls += 1
        if wait_calls == 1:
            # First event is taskbar clock noise -> should be skipped automatically
            return {
                "ok": True,
                "changed": True,
                "frame_seq": 11,
                "screen_width": 1920,
                "screen_height": 1080,
                "dirty_rect": [1830, 1045, 70, 26],
                "image_base64": "CLOCK",
                "mime_type": "image/jpeg",
                "image_width": 90,
                "image_height": 40,
            }
        return {
            "ok": True,
            "changed": True,
            "frame_seq": 12,
            "screen_width": 1920,
            "screen_height": 1080,
            "dirty_rect": [300, 240, 480, 140],
            "region": [290, 230, 500, 160],
            "image_base64": "POPUP",
            "mime_type": "image/jpeg",
            "image_width": 500,
            "image_height": 160,
            "changed_blocks": 18,
            "diff_ratio": 0.01,
        }

    monkeypatch.setattr(server, "_request", fake_request)
    monkeypatch.setattr(
        server,
        "recognize_screenshot_data",
        lambda shot: {"ocr_available": True, "ocr_text": "VPN 已连接", "ocr_provider": "DmlExecutionProvider", "ocr_lines": []},
    )

    res = server.vm_wait_screen_change(since_seq=10, timeout_ms=5000, ocr=True, include_image=False)
    assert isinstance(res, dict)
    assert wait_calls == 2
    assert res["changed"] is True
    assert res["frame_seq"] == 12
    assert res["ignored_noise_events"] == 1
    assert res["ocr_text"] == "VPN 已连接"
    assert len(hook_events) == 1
    assert hook_events[0]["frame_seq"] == 12


def test_vm_screenshot_dirty_only_uses_frame_dirty_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kw: Any) -> dict[str, Any]:
        captured["path"] = path
        captured["params"] = kw.get("params")
        return {
            "ok": True,
            "unchanged": False,
            "frame_seq": 42,
            "dirty_rect": [100, 100, 320, 96],
            "region": [90, 90, 340, 116],
            "screen_width": 1920,
            "screen_height": 1080,
            "image_width": 340,
            "image_height": 116,
            "image_base64": "DIRTY",
            "mime_type": "image/jpeg",
        }

    monkeypatch.setattr(server, "_request", fake_request)
    monkeypatch.setattr(
        server,
        "recognize_screenshot_data",
        lambda shot: {"ocr_available": True, "ocr_text": "Deploy OK", "ocr_lines": []},
    )

    res = server.vm_screenshot(dirty_only=True, since_seq=40, ocr=True, include_image=False)
    assert captured["path"] == "/frame/dirty"
    assert captured["params"]["since_seq"] == 40
    assert captured["params"]["max_width"] == 0
    assert isinstance(res, dict)
    assert res["dirty_only"] is True
    assert res["frame_seq"] == 42
    assert res["ocr_text"] == "Deploy OK"


def test_event_driven_wait_text_uses_frame_wait_when_worker_supports_it(monkeypatch: pytest.MonkeyPatch) -> None:
    server._WORKER_CAPABILITIES.add("dirty_rect_wait")
    paths_called: list[str] = []

    def fake_request(method: str, path: str, **kw: Any) -> dict[str, Any]:
        paths_called.append(path)
        if path == "/screenshot":
            return {
                "image_base64": "INIT",
                "mime_type": "image/jpeg",
                "screen_width": 1920,
                "screen_height": 1080,
                "image_width": 1920,
                "image_height": 1080,
            }
        if path == "/frame/state":
            return {"running": True, "frame_seq": 5}
        if path == "/frame/wait":
            return {
                "ok": True,
                "changed": True,
                "frame_seq": 6,
                "screen_width": 1920,
                "screen_height": 1080,
                "dirty_rect": [100, 200, 360, 80],
                "region": [90, 190, 380, 100],
                "image_base64": "DIRTY_DONE",
                "mime_type": "image/jpeg",
                "image_width": 380,
                "image_height": 100,
            }
        raise AssertionError(f"Unexpected call: {method} {path}")

    monkeypatch.setattr(server, "_request", fake_request)
    monkeypatch.setattr(
        server,
        "recognize_screenshot_data",
        lambda shot: {
            "ocr_available": True,
            "ocr_text": "[CUA_DONE] ready" if shot.get("image_base64") == "DIRTY_DONE" else "working...",
            "ocr_lines": [],
        },
    )

    res = server.vm_act_batch(
        actions=[{"type": "wait_text", "contains": "[CUA_DONE]", "timeout_ms": 5000}],
        screenshot_after=False,
    )
    assert isinstance(res, dict)
    assert res["ok"] is True
    assert res["results"][0]["event_driven"] is True
    assert "/frame/wait" in paths_called


def test_vm_wait_screen_change_forwards_worker_noise_filter_and_coalesce_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_params: dict[str, Any] = {}

    def fake_request(method: str, path: str, **kw: Any) -> dict[str, Any]:
        assert method == "GET" and path == "/frame/wait"
        captured_params.update(kw.get("params") or {})
        return {
            "ok": True,
            "changed": True,
            "coalesce_capped": True,
            "worker_ignored_noise_events": 4,
            "frame_seq": 30,
            "screen_width": 1920,
            "screen_height": 1080,
            "dirty_rect": [120, 120, 500, 220],
            "region": [110, 110, 520, 240],
            "image_base64": "STREAM_CAP",
            "mime_type": "image/jpeg",
            "image_width": 520,
            "image_height": 240,
            "changed_blocks": 30,
            "diff_ratio": 0.02,
        }

    monkeypatch.setattr(server, "_request", fake_request)
    monkeypatch.setattr(
        server,
        "recognize_screenshot_data",
        lambda shot: {"ocr_available": True, "ocr_text": "streaming log", "ocr_lines": []},
    )

    res = server.vm_wait_screen_change(
        since_seq=20,
        timeout_ms=8000,
        settle_ms=200,
        max_coalesce_ms=1200,
        ignore_clock=True,
        ignore_cursor_noise=False,
        ocr=True,
        include_image=False,
    )
    assert isinstance(res, dict)
    assert captured_params["max_coalesce_ms"] == 1200
    assert captured_params["ignore_clock"] == "true"
    assert captured_params["ignore_cursor_noise"] == "false"
    assert res["coalesce_capped"] is True
    assert res["ignored_noise_events"] == 4
    assert res["ocr_text"] == "streaming log"


def test_event_driven_wait_text_throttles_rapid_changes_and_passes_coalesce_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server._WORKER_CAPABILITIES.add("dirty_rect_wait")
    wait_calls = 0
    wait_params_seen: list[dict[str, Any]] = []
    sleep_calls: list[float] = []

    def fake_request(method: str, path: str, **kw: Any) -> dict[str, Any]:
        nonlocal wait_calls
        if path == "/screenshot":
            return {
                "image_base64": "INIT",
                "mime_type": "image/jpeg",
                "screen_width": 1920,
                "screen_height": 1080,
                "image_width": 1920,
                "image_height": 1080,
            }
        if path == "/frame/state":
            return {"running": True, "frame_seq": 10}
        if path == "/frame/wait":
            wait_calls += 1
            wait_params_seen.append(dict(kw.get("params") or {}))
            return {
                "ok": True,
                "changed": True,
                "coalesce_capped": (wait_calls == 2),
                "frame_seq": 10 + wait_calls,
                "screen_width": 1920,
                "screen_height": 1080,
                "dirty_rect": [80, 120, 420, 120],
                "region": [70, 110, 440, 140],
                "image_base64": f"FRAME_{wait_calls}",
                "mime_type": "image/jpeg",
                "image_width": 440,
                "image_height": 140,
            }
        raise AssertionError(f"Unexpected call: {method} {path}")

    monkeypatch.setattr(server, "_request", fake_request)
    monkeypatch.setattr(server.time, "sleep", lambda sec: sleep_calls.append(sec))
    monkeypatch.setattr(
        server,
        "recognize_screenshot_data",
        lambda shot: {
            "ocr_available": True,
            "ocr_text": "[DONE]" if shot.get("image_base64") == "FRAME_2" else "still scrolling...",
            "ocr_lines": [],
        },
    )

    res = server.vm_act_batch(
        actions=[
            {
                "type": "wait_text",
                "contains": "[DONE]",
                "timeout_ms": 6000,
                "min_interval_ms": 400,
                "max_coalesce_ms": 1000,
            }
        ],
        screenshot_after=False,
    )
    assert isinstance(res, dict)
    assert res["ok"] is True
    assert wait_calls == 2
    assert wait_params_seen[0]["max_coalesce_ms"] == 1000
    assert wait_params_seen[0]["ignore_clock"] == "true"
    assert wait_params_seen[0]["ignore_cursor_noise"] == "true"
    # First change is immediate (no sleep before FRAME_1); second change is throttled by min_interval_ms
    assert len(sleep_calls) == 1
    assert 0.25 <= sleep_calls[0] <= 0.45


# ---------------------------------------------------------------------------
# Module 2: Generic templates, sanitized replay cache, Fail-Safe & self-healing fallback
# ---------------------------------------------------------------------------


def test_site_connect_record_never_persists_plaintext_secrets(tmp_path: Path) -> None:
    store = site_connect.PlaybookStore(base_dir=tmp_path / "playbooks")
    saved = store.save(
        "hospital-a",
        template="web_portal",
        channel="cdp",
        default_params={"url": "https://portal.example.local", "username": "ops", "password": "SHOULD_NOT_BE_SAVED"},
        secrets={"password": "SuperSecretPassword!123"},
        steps=[
            {"type": "cdp_launch", "url": "https://portal.example.local"},
            {
                "type": "cdp_act",
                "actions": [
                    {"type": "fill", "selector": "input[name='user']", "text": "{{param:username}}"},
                    {"type": "fill", "selector": "input[type='password']", "text": "SuperSecretPassword!123"},
                    {"type": "click", "text_contains": "登录"},
                ],
            },
        ],
    )
    raw_disk = (tmp_path / "playbooks" / "hospital-a.json").read_text(encoding="utf-8")
    assert "SuperSecretPassword!123" not in raw_disk
    assert "SHOULD_NOT_BE_SAVED" not in raw_disk
    assert "{{secret:password}}" in raw_disk
    assert "password" not in saved["default_params"]


def test_vm_connect_site_list_templates_and_dry_run_web_portal() -> None:
    tpls = server.vm_connect_site(action="list_templates")
    assert tpls["ok"] is True
    for name in ("web_portal", "vpn_client", "rdp_mstsc", "remote_desktop"):
        assert name in tpls["templates"]

    dry = server.vm_connect_site(
        site_slug="demo-hospital",
        action="connect",
        template="web_portal",
        params={"url": "https://bastion.local", "username": "admin", "submit_text": "登录"},
        secrets={"password": "Secret#99"},
        dry_run=True,
    )
    assert dry["ok"] is True
    assert dry["status"] == "dry_run_ok"
    assert "Secret#99" not in json.dumps(dry)


def test_vm_connect_site_replay_cache_success_and_session_state_update(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Record sanitized replay cache
    rec = server.vm_connect_site(
        site_slug="site-alpha",
        action="record",
        template="web_portal",
        params={"url": "https://bastion.alpha.local", "username": "ops_user", "submit_text": "登录"},
        secrets={"password": "MySecretValue"},
    )
    assert rec["ok"] is True

    calls: list[str] = []
    monkeypatch.setattr(
        server,
        "vm_cdp_launch",
        lambda **kw: (calls.append("cdp_launch") or {"ok": True, "active_target": {"url": kw["url"]}}),
    )
    monkeypatch.setattr(
        server,
        "vm_cdp_act",
        lambda **kw: (calls.append("cdp_act") or {"ok": True, "executed": len(kw["actions"]), "inspect": {"text": "欢迎进入运维主页"}}),
    )
    session_updates: list[dict[str, Any]] = []
    monkeypatch.setattr(
        server,
        "vm_session_state",
        lambda **kw: (session_updates.append(kw) or {"ok": True}),
    )

    # 2. Replay from cache
    res = server.vm_connect_site(
        site_slug="site-alpha",
        action="connect",
        secrets={"password": "MySecretValue"},
    )
    assert res["ok"] is True
    assert res["status"] == "connected"
    assert res["source"] == "replay_cache"
    assert calls == ["cdp_launch", "cdp_act"]
    assert session_updates[0]["state"]["active_site"] == "site-alpha"


def test_vm_connect_site_fail_safe_halts_immediately_on_kick_or_2fa(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "vm_cdp_launch", lambda **kw: {"ok": True, "active_target": {"url": kw["url"]}})
    monkeypatch.setattr(
        server,
        "vm_cdp_act",
        lambda **kw: {"ok": True, "executed": 2, "inspect": {"text": "该账号已在其他设备登录，是否强制下线？"}},
    )

    res = server.vm_connect_site(
        site_slug="site-prod",
        action="connect",
        template="web_portal",
        params={"url": "https://prod-bastion.local", "username": "ops"},
        secrets={"password": "P@ss"},
    )
    assert res["ok"] is False
    assert res["status"] == "human_takeover_required"
    assert any("强制下线" in kw or "已在其他" in kw for kw in res["matched_keywords"])


def test_vm_connect_site_ui_change_returns_fallback_to_agent_for_self_healing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "vm_cdp_launch", lambda **kw: {"ok": True, "active_target": {"url": kw["url"]}})

    def broken_selector(**kw: Any) -> dict[str, Any]:
        raise RuntimeError("Selector #old-login-btn not found")

    monkeypatch.setattr(server, "vm_cdp_act", broken_selector)
    monkeypatch.setattr(server, "vm_cdp_inspect", lambda **kw: {"url": "https://bastion.local/v2", "title": "New Portal", "text": "新版登录页"})
    monkeypatch.setattr(server, "vm_screenshot", lambda **kw: {"ocr_text": "新版登录页 立即登录"})

    res = server.vm_connect_site(
        site_slug="site-upgraded",
        action="connect",
        template="web_portal",
        params={"url": "https://bastion.local", "username": "ops", "submit_selector": "#old-login-btn"},
        secrets={"password": "P@ss"},
    )
    assert res["ok"] is False
    assert res["status"] == "fallback_to_agent"
    assert res["failed_step_index"] == 1
    assert "self-heal" in res["instruction"]


# ---------------------------------------------------------------------------
# Module 3: Pluggable event-driven sliding-window fast-brain (vm_run_gui_goal)
# ---------------------------------------------------------------------------


def test_vm_run_gui_goal_disabled_by_default_and_blocks_external_host() -> None:
    disabled = server.vm_run_gui_goal(goal="Click settings icon")
    assert disabled["ok"] is False
    assert disabled["status"] == "disabled"

    server.CONFIG["fast_brain"] = {
        "enabled": True,
        "base_url": "https://api.external-cloud.example/v1",
        "model": "vision-model",
        "allow_external_hosts": False,
    }
    blocked = server.vm_run_gui_goal(goal="Click settings icon")
    assert blocked["ok"] is False
    assert blocked["status"] == "privacy_blocked"
    assert fast_brain.is_private_or_local_url("http://127.0.0.1:8000/v1") is True
    assert fast_brain.is_private_or_local_url("http://192.168.10.50:8000/v1") is True
    assert fast_brain.is_private_or_local_url("https://api.openai.com/v1") is False


def test_fast_brain_sliding_window_bounds_and_fail_safe_checks() -> None:
    window_sizes_seen: list[int] = []
    executed_actions: list[dict[str, Any]] = []
    step_counter = 0

    class MockProvider:
        def decide_next_action(
            self,
            *,
            goal: str,
            frames: list[dict[str, Any]],
            history: list[dict[str, Any]],
            screen_meta: dict[str, Any],
            ocr_text: str,
        ) -> tuple[dict[str, Any], dict[str, int]]:
            nonlocal step_counter
            window_sizes_seen.append(len(frames))
            step_counter += 1
            if step_counter == 1:
                return {"action": "click", "x": 200, "y": 200, "reason": "open gear icon"}, {"prompt_tokens": 500, "completion_tokens": 40, "total_tokens": 540}
            if step_counter == 2:
                return {"action": "click", "x": 250, "y": 260, "reason": "apply option"}, {"prompt_tokens": 600, "completion_tokens": 45, "total_tokens": 645}
            return {"action": "done", "summary": "Applied option cleanly"}, {"prompt_tokens": 550, "completion_tokens": 30, "total_tokens": 580}

    seq = 10

    def fake_capture(region: list[int] | None = None) -> dict[str, Any]:
        return {"image_base64": "BASE", "mime_type": "image/jpeg", "screen_width": 1920, "screen_height": 1080, "frame_seq": seq}

    def fake_wait(**kw: Any) -> dict[str, Any]:
        nonlocal seq
        seq += 1
        return {"changed": True, "frame_seq": seq, "image_base64": f"FRAME_{seq}", "mime_type": "image/jpeg", "screen_width": 1920, "screen_height": 1080}

    res = fast_brain.run_gui_goal(
        goal="Open settings gear and apply",
        cfg=fast_brain.FastBrainConfig(enabled=True, max_window_frames=2),
        provider=MockProvider(),
        max_steps=6,
        allowed_region=[100, 100, 400, 400],
        capture_frame_fn=fake_capture,
        wait_change_fn=fake_wait,
        ocr_fn=lambda shot: {"ocr_text": "Settings dialog ready"},
        execute_primitive_fn=lambda act: (executed_actions.append(act) or {"ok": True}),
    )
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["steps_executed"] == 2
    assert max(window_sizes_seen) <= 2
    assert res["token_usage"]["total_tokens"] == 1765
    assert "image_base64" not in res


def test_fast_brain_blocks_out_of_region_and_dangerous_paste() -> None:
    class OutOfBoundsProvider:
        def decide_next_action(self, **kw: Any) -> tuple[dict[str, Any], dict[str, int]]:
            return {"action": "click", "x": 900, "y": 900, "reason": "outside box"}, {}

    res_oob = fast_brain.run_gui_goal(
        goal="Click inside box only",
        cfg=fast_brain.FastBrainConfig(enabled=True),
        provider=OutOfBoundsProvider(),
        allowed_region=[100, 100, 300, 300],
        capture_frame_fn=lambda region=None: {"image_base64": "B", "screen_width": 1920, "screen_height": 1080},
        wait_change_fn=lambda **kw: {"changed": False},
        ocr_fn=lambda shot: {"ocr_text": "normal"},
        execute_primitive_fn=lambda act: (_ for _ in ()).throw(AssertionError("Must not execute out-of-region click")),
    )
    assert res_oob["ok"] is False
    assert res_oob["status"] == "blocked_out_of_region"

    class DangerousPasteProvider:
        def decide_next_action(self, **kw: Any) -> tuple[dict[str, Any], dict[str, int]]:
            return {"action": "paste", "text": "rm -rf /var/data", "press_enter": True}, {}

    res_danger = fast_brain.run_gui_goal(
        goal="Clean temp",
        cfg=fast_brain.FastBrainConfig(enabled=True),
        provider=DangerousPasteProvider(),
        capture_frame_fn=lambda region=None: {"image_base64": "B", "screen_width": 1920, "screen_height": 1080},
        wait_change_fn=lambda **kw: {"changed": False},
        ocr_fn=lambda shot: {"ocr_text": "normal"},
        execute_primitive_fn=lambda act: (_ for _ in ()).throw(AssertionError("Must not execute dangerous paste")),
    )
    assert res_danger["ok"] is False
    assert res_danger["status"] == "blocked_dangerous"
