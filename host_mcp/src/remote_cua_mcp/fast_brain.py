"""Pluggable event-driven sliding-window GUI fast-brain sub-executor (vm_run_gui_goal)."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import httpx

from .safety import check_command_safety
from .site_connect import detect_fail_safe_triggers

SUPPORTED_FAST_BRAIN_ACTIONS = {
    "click",
    "double_click",
    "right_click",
    "move",
    "scroll",
    "type",
    "paste",
    "hotkey",
    "wait",
    "done",
    "abort",
}

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)

_SYSTEM_PROMPT = (
    "You are a bounded GUI sub-executor operating inside an isolated headless Windows VM.\n"
    "Given a user goal, screen dimensions, OCR text of the latest frame, and at most 2 recent frames, "
    "return STRICTLY ONE JSON object describing the single next atomic action.\n"
    "Allowed actions:\n"
    '- {"action":"click","x":int,"y":int,"reason":"..."}\n'
    '- {"action":"double_click","x":int,"y":int,"reason":"..."}\n'
    '- {"action":"right_click","x":int,"y":int,"reason":"..."}\n'
    '- {"action":"scroll","x":int,"y":int,"delta":int,"reason":"..."}\n'
    '- {"action":"type","text":str,"press_enter":bool,"reason":"..."}\n'
    '- {"action":"paste","text":str,"press_enter":bool,"reason":"..."}\n'
    '- {"action":"hotkey","keys":[str,...],"reason":"..."}\n'
    '- {"action":"wait","ms":int,"reason":"..."}\n'
    '- {"action":"done","summary":"..."}\n'
    '- {"action":"abort","reason":"..."}\n'
    "All coordinates MUST use real screen_width x screen_height coordinates. "
    "If you encounter 2FA, CAPTCHA, session-kick confirmation, account lock, or destructive production prompts, "
    'immediately output {"action":"abort","reason":"..."}.'
)


@dataclass
class FastBrainConfig:
    enabled: bool = False
    base_url: str = ""
    api_key_env: str = "REMOTE_CUA_FAST_BRAIN_API_KEY"
    model: str = ""
    timeout_sec: float = 20.0
    max_window_frames: int = 2
    allow_external_hosts: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "FastBrainConfig":
        d = raw if isinstance(raw, dict) else {}
        return cls(
            enabled=bool(d.get("enabled", False)),
            base_url=str(d.get("base_url", "") or "").strip(),
            api_key_env=str(d.get("api_key_env", "REMOTE_CUA_FAST_BRAIN_API_KEY") or "REMOTE_CUA_FAST_BRAIN_API_KEY").strip(),
            model=str(d.get("model", "") or "").strip(),
            timeout_sec=max(3.0, min(float(d.get("timeout_sec", 20.0)), 120.0)),
            max_window_frames=max(1, min(int(d.get("max_window_frames", 2)), 2)),
            allow_external_hosts=bool(d.get("allow_external_hosts", False)),
        )


def is_private_or_local_url(url: str) -> bool:
    """Return True if url targets localhost / loopback / private RFC1918 LAN host."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_loopback or ip.is_private or ip.is_link_local)
    except ValueError:
        return False


def parse_model_action_json(raw_text: str) -> dict[str, Any]:
    """Extract and validate a single JSON action object from model text output."""
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("Fast-brain model returned empty content")
    m = _JSON_BLOCK_RE.search(text)
    candidate = m.group(1) if m else text
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start >= 0 and end > start:
            candidate = candidate[start : end + 1]
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("Fast-brain output must be a JSON object")
    act = str(parsed.get("action", "")).strip().lower()
    if act not in SUPPORTED_FAST_BRAIN_ACTIONS:
        raise ValueError(f"Unsupported fast-brain action: {act!r}")
    parsed["action"] = act
    return parsed


class GuiFastBrainProvider(Protocol):
    def decide_next_action(
        self,
        *,
        goal: str,
        frames: list[dict[str, Any]],
        history: list[dict[str, Any]],
        screen_meta: dict[str, Any],
        ocr_text: str,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Return (action_dict, usage_dict)."""
        ...


class OpenAICompatibleFastBrain:
    """OpenAI-compatible /chat/completions vision provider (vLLM, SGLang, Ollama, or opted-in cloud API)."""

    def __init__(self, cfg: FastBrainConfig) -> None:
        self.cfg = cfg

    def decide_next_action(
        self,
        *,
        goal: str,
        frames: list[dict[str, Any]],
        history: list[dict[str, Any]],
        screen_meta: dict[str, Any],
        ocr_text: str,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        base = self.cfg.base_url.rstrip("/")
        endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        api_key = os.environ.get(self.cfg.api_key_env, "").strip()
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        user_content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "goal": goal,
                        "screen": screen_meta,
                        "recent_actions": history[-6:],
                        "latest_ocr_text": (ocr_text or "")[:1500],
                    },
                    ensure_ascii=False,
                ),
            }
        ]
        for frame in frames[-self.cfg.max_window_frames :]:
            b64 = frame.get("image_base64")
            mime = frame.get("mime_type", "image/jpeg")
            if b64:
                user_content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    }
                )

        payload = {
            "model": self.cfg.model,
            "temperature": 0.0,
            "max_tokens": 300,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        }

        local_endpoint = is_private_or_local_url(endpoint)
        with httpx.Client(timeout=self.cfg.timeout_sec, trust_env=(not local_endpoint)) as client:
            resp = client.post(endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("Fast-brain endpoint returned no choices")
        msg = choices[0].get("message") or {}
        content = msg.get("content", "")
        if isinstance(content, list):
            content = "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        action = parse_model_action_json(str(content))

        raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        usage = {
            "prompt_tokens": int(raw_usage.get("prompt_tokens", 0) or 0),
            "completion_tokens": int(raw_usage.get("completion_tokens", 0) or 0),
            "total_tokens": int(raw_usage.get("total_tokens", 0) or 0),
        }
        return action, usage


def _point_in_region(x: int, y: int, region: list[int] | None) -> bool:
    if region is None:
        return True
    rx, ry, rw, rh = region
    return rx <= x <= (rx + rw) and ry <= y <= (ry + rh)


def run_gui_goal(
    *,
    goal: str,
    cfg: FastBrainConfig,
    provider: GuiFastBrainProvider | None = None,
    max_steps: int = 12,
    timeout_sec: int = 60,
    allowed_region: list[int] | None = None,
    stop_on_keywords: list[str] | None = None,
    settle_ms: int = 300,
    confirm_dangerous: bool = False,
    capture_frame_fn: Callable[..., dict[str, Any]],
    wait_change_fn: Callable[..., dict[str, Any]],
    ocr_fn: Callable[[dict[str, Any]], dict[str, Any]],
    execute_primitive_fn: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Run a bounded, event-driven, sliding-window GUI goal loop and return a plain-text summary."""
    clean_goal = str(goal or "").strip()
    if not clean_goal:
        raise ValueError("goal must not be empty")

    if provider is None:
        if not cfg.enabled:
            return {
                "ok": False,
                "status": "disabled",
                "error": "Fast-brain GUI executor is disabled in config.json (fast_brain.enabled=false).",
                "instruction": "Configure fast_brain (base_url, model, enabled=true) in config.json, or use CDP / GPU OCR / vm_act_batch directly.",
            }
        if not cfg.base_url or not cfg.model:
            return {
                "ok": False,
                "status": "misconfigured",
                "error": "fast_brain.base_url and fast_brain.model must both be set when fast_brain.enabled=true.",
            }
        if not is_private_or_local_url(cfg.base_url) and not cfg.allow_external_hosts:
            return {
                "ok": False,
                "status": "privacy_blocked",
                "error": f"Refused to send VM screenshots to non-local host: {cfg.base_url}",
                "instruction": "Use a localhost/intranet OpenAI-compatible VLM endpoint, or explicitly set fast_brain.allow_external_hosts=true for non-sensitive testing.",
            }
        provider = OpenAICompatibleFastBrain(cfg)

    clamped_steps = max(1, min(int(max_steps), 25))
    clamped_timeout = max(5, min(int(timeout_sec), 180))
    window_size = max(1, min(int(cfg.max_window_frames), 2))
    started = time.monotonic()
    deadline = started + clamped_timeout

    frames_window: deque[dict[str, Any]] = deque(maxlen=window_size)
    history: list[dict[str, Any]] = []
    usage_totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    # Baseline frame + initial Fail-Safe OCR scan before any click
    baseline = capture_frame_fn(region=allowed_region)
    baseline_ocr = str(ocr_fn(baseline).get("ocr_text", "") or "")
    init_hits = detect_fail_safe_triggers(baseline_ocr, extra_keywords=stop_on_keywords)
    if init_hits:
        return {
            "ok": False,
            "status": "human_takeover_required",
            "goal": clean_goal,
            "steps_executed": 0,
            "matched_keywords": init_hits,
            "final_ocr_text": baseline_ocr[:1000],
            "token_usage": usage_totals,
            "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
            "instruction": "Fail-Safe keyword detected on initial screen before acting. Call request_human_takeover.",
        }

    frames_window.append(baseline)
    latest_ocr_text = baseline_ocr
    screen_meta = {
        "screen_width": baseline.get("screen_width"),
        "screen_height": baseline.get("screen_height"),
        "allowed_region": allowed_region,
    }
    last_seq = int(baseline.get("frame_seq", 0) or 0)

    for step_idx in range(clamped_steps):
        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "status": "timed_out",
                "goal": clean_goal,
                "steps_executed": len(history),
                "history": history,
                "final_ocr_text": latest_ocr_text[:1000],
                "token_usage": usage_totals,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
            }

        action, step_usage = provider.decide_next_action(
            goal=clean_goal,
            frames=list(frames_window),
            history=history,
            screen_meta=screen_meta,
            ocr_text=latest_ocr_text,
        )
        for k in usage_totals:
            usage_totals[k] += int(step_usage.get(k, 0) or 0)

        act_type = action["action"]
        if act_type == "done":
            return {
                "ok": True,
                "status": "completed",
                "goal": clean_goal,
                "summary": str(action.get("summary", "Goal completed")),
                "steps_executed": len(history),
                "history": history,
                "final_ocr_text": latest_ocr_text[:1000],
                "token_usage": usage_totals,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
            }

        if act_type == "abort":
            return {
                "ok": False,
                "status": "aborted",
                "goal": clean_goal,
                "reason": str(action.get("reason", "Fast-brain aborted")),
                "steps_executed": len(history),
                "history": history,
                "final_ocr_text": latest_ocr_text[:1000],
                "token_usage": usage_totals,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
            }

        # Pre-action guardrails: allowed_region & safety.py
        if act_type in ("click", "double_click", "right_click", "move", "scroll"):
            ax = int(action.get("x", -1))
            ay = int(action.get("y", -1))
            if ax >= 0 and ay >= 0 and not _point_in_region(ax, ay, allowed_region):
                return {
                    "ok": False,
                    "status": "blocked_out_of_region",
                    "goal": clean_goal,
                    "blocked_action": action,
                    "allowed_region": allowed_region,
                    "steps_executed": len(history),
                    "history": history,
                    "token_usage": usage_totals,
                    "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                }

        if act_type in ("type", "paste"):
            txt = str(action.get("text", ""))
            is_safe, reason = check_command_safety(txt)
            if not is_safe and not confirm_dangerous:
                return {
                    "ok": False,
                    "status": "blocked_dangerous",
                    "goal": clean_goal,
                    "reason": reason,
                    "blocked_action": {"action": act_type},
                    "steps_executed": len(history),
                    "history": history,
                    "token_usage": usage_totals,
                    "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                }

        exec_res = execute_primitive_fn(action)
        history.append({"step": step_idx, "action": act_type, "reason": action.get("reason", ""), "ok": bool(exec_res.get("ok", True))})

        # Event-driven wait for visual change (only append genuinely updated frame to sliding window)
        remaining_ms = max(200, int(round((deadline - time.monotonic()) * 1000)))
        wait_budget = min(4000, remaining_ms)
        change_res = wait_change_fn(
            since_seq=last_seq,
            timeout_ms=wait_budget,
            settle_ms=settle_ms,
            region=allowed_region,
        )
        if change_res.get("frame_seq"):
            last_seq = int(change_res["frame_seq"])

        if change_res.get("changed") and change_res.get("image_base64"):
            next_frame = change_res
            frames_window.append(next_frame)
            latest_ocr_text = str(ocr_fn(next_frame).get("ocr_text", "") or "")
        else:
            # Refresh current view only if no dirty event returned an image
            refreshed = capture_frame_fn(region=allowed_region)
            if not refreshed.get("unchanged"):
                frames_window.append(refreshed)
                latest_ocr_text = str(ocr_fn(refreshed).get("ocr_text", "") or "")

        step_hits = detect_fail_safe_triggers(latest_ocr_text, extra_keywords=stop_on_keywords)
        if step_hits:
            return {
                "ok": False,
                "status": "human_takeover_required",
                "goal": clean_goal,
                "steps_executed": len(history),
                "matched_keywords": step_hits,
                "history": history,
                "final_ocr_text": latest_ocr_text[:1000],
                "token_usage": usage_totals,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                "instruction": "Fail-Safe keyword detected after action. Halted immediately; call request_human_takeover.",
            }

    return {
        "ok": False,
        "status": "max_steps_reached",
        "goal": clean_goal,
        "steps_executed": len(history),
        "history": history,
        "final_ocr_text": latest_ocr_text[:1000],
        "token_usage": usage_totals,
        "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
    }
