"""Generic site entrance templates, sanitized replay cache, self-healing fallback, and Fail-Safe breaker."""

from __future__ import annotations

import copy
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .safety import check_command_safety, check_vm_file_path

DEFAULT_PLAYBOOK_DIR = Path(__file__).resolve().parents[3] / ".cache" / "playbooks"

_SITE_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_PLACEHOLDER_RE = re.compile(r"\{\{(param|secret|env):([A-Za-z0-9._-]+)\}\}")
_PASSWORD_HINT_RE = re.compile(
    r"(?:type\s*=\s*['\"]?password|password|passwd|pwd|secret|token|pin|密码|口令)",
    re.IGNORECASE,
)

# Hard-coded high-risk / interactive-blocker keywords that must halt automated login/GUI loops immediately.
DEFAULT_FAIL_SAFE_KEYWORDS: tuple[str, ...] = (
    # Auth / 2FA / CAPTCHA blockers
    "验证码",
    "图形验证",
    "滑动验证",
    "扫码登录",
    "扫码认证",
    "二次认证",
    "双因素",
    "动态口令",
    "短信验证",
    "手机验证",
    "2fa",
    "mfa",
    "otp",
    "captcha",
    "verify you are human",
    # Session kick / lockout / credential errors
    "强制下线",
    "踢出",
    "挤下线",
    "已在其他",
    "其他设备登录",
    "异地登录",
    "账号已锁定",
    "账户已锁定",
    "账户锁定",
    "密码错误",
    "密码已过期",
    "密码即将过期",
    "请修改密码",
    # Destructive / production confirmation prompts
    "确认删除",
    "永久删除",
    "清空数据",
    "清空表",
    "重启生产",
    "停止生产服务",
    "格式化磁盘",
)

SUPPORTED_PLAYBOOK_STEP_TYPES = {
    "cdp_launch",
    "cdp_act",
    "cdp_assert",
    "focus_window",
    "act_batch",
    "wait_text",
    "click_text",
    "sleep",
    "exec_shell",
}


def validate_site_slug(site_slug: str) -> str:
    slug = str(site_slug or "").strip()
    if not slug or not _SITE_SLUG_RE.match(slug) or ".." in slug:
        raise ValueError(
            f"Invalid site_slug {site_slug!r}: must match ^[A-Za-z0-9._-]{{1,64}}$ without path traversal."
        )
    return slug


def detect_fail_safe_triggers(text: str, extra_keywords: list[str] | None = None) -> list[str]:
    """Scan OCR/DOM text for any default or custom Fail-Safe keywords (case-insensitive)."""
    if not text:
        return []
    low = text.lower()
    keywords: list[str] = list(DEFAULT_FAIL_SAFE_KEYWORDS)
    if extra_keywords:
        for kw in extra_keywords:
            clean = str(kw or "").strip()
            if clean and clean not in keywords:
                keywords.append(clean)
    hits: list[str] = []
    for kw in keywords:
        if kw.lower() in low:
            hits.append(kw)
    return hits


def list_builtin_templates() -> dict[str, dict[str, Any]]:
    """Return metadata describing all built-in generic entrance templates."""
    return {
        "web_portal": {
            "description": "Generic Web bastion / portal login via zero-screenshot Chrome CDP.",
            "required_params": ["url"],
            "optional_params": [
                "username",
                "username_selector",
                "password_selector",
                "submit_selector",
                "submit_text",
                "success_text",
                "success_selector",
                "cdp_port",
                "new_tab",
                "wait_ms",
            ],
            "optional_secrets": ["password"],
        },
        "vpn_client": {
            "description": "Generic desktop VPN client window login via focus_window + host GPU OCR + batch.",
            "required_params": ["window_title"],
            "optional_params": [
                "username",
                "username_anchor",
                "password_anchor",
                "connect_text",
                "connected_text",
                "region",
                "timeout_ms",
            ],
            "optional_secrets": ["password"],
        },
        "rdp_mstsc": {
            "description": "Launch or focus Windows mstsc RDP session and await ready indicator.",
            "required_params": ["host"],
            "optional_params": ["window_title", "ready_text", "region", "timeout_ms"],
            "optional_secrets": [],
        },
        "remote_desktop": {
            "description": "Generic third-party remote control client (e.g. ToDesk / Sunlogin) via OCR anchor.",
            "required_params": ["client_title"],
            "optional_params": [
                "device_code",
                "code_anchor",
                "password_anchor",
                "connect_text",
                "ready_text",
                "region",
                "timeout_ms",
            ],
            "optional_secrets": ["password"],
        },
    }


def build_template_steps(template_name: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Compile a built-in generic entrance template into executable playbook steps."""
    name = str(template_name or "").strip().lower()
    p = dict(params or {})

    if name == "web_portal":
        url = str(p.get("url", "")).strip()
        if not url:
            raise ValueError("Template 'web_portal' requires params['url']")
        cdp_port = int(p.get("cdp_port", 9222))
        wait_ms = int(p.get("wait_ms", 2500))
        steps: list[dict[str, Any]] = [
            {
                "type": "cdp_launch",
                "url": "{{param:url}}",
                "cdp_port": cdp_port,
                "new_tab": bool(p.get("new_tab", False)),
                "wait_ms": wait_ms,
            }
        ]
        cdp_actions: list[dict[str, Any]] = []
        user_sel = str(p.get("username_selector", "") or "").strip()
        pass_sel = str(p.get("password_selector", "") or "").strip()
        if user_sel or p.get("username"):
            cdp_actions.append(
                {
                    "type": "fill",
                    "selector": user_sel or 'input[type="text"], input[name="username"], input[name="user"]',
                    "text": "{{param:username}}",
                }
            )
        if pass_sel or p.get("has_password", True):
            cdp_actions.append(
                {
                    "type": "fill",
                    "selector": pass_sel or 'input[type="password"]',
                    "text": "{{secret:password}}",
                    "secret_key": "password",
                }
            )
        submit_sel = str(p.get("submit_selector", "") or "").strip()
        submit_text = str(p.get("submit_text", "") or "").strip()
        if submit_sel:
            cdp_actions.append({"type": "click", "selector": submit_sel})
        elif submit_text:
            cdp_actions.append({"type": "click", "text_contains": submit_text})
        else:
            cdp_actions.append({"type": "key", "key": "Enter"})

        success_sel = str(p.get("success_selector", "") or "").strip()
        success_text = str(p.get("success_text", "") or "").strip()
        if success_sel or success_text:
            wait_step: dict[str, Any] = {"type": "wait", "timeout_ms": int(p.get("timeout_ms", 12000))}
            if success_sel:
                wait_step["selector"] = success_sel
            if success_text:
                wait_step["text_contains"] = success_text
            cdp_actions.append(wait_step)

        steps.append(
            {
                "type": "cdp_act",
                "cdp_port": cdp_port,
                "url_contains": str(p.get("url_contains", "") or ""),
                "actions": cdp_actions,
                "inspect_after": True,
            }
        )
        return steps

    if name == "vpn_client":
        win_title = str(p.get("window_title", "")).strip()
        if not win_title:
            raise ValueError("Template 'vpn_client' requires params['window_title']")
        region = p.get("region")
        steps = [{"type": "focus_window", "title_contains": "{{param:window_title}}"}]
        if p.get("username_anchor"):
            steps.append(
                {
                    "type": "click_text",
                    "contains": str(p["username_anchor"]),
                    "offset_x": int(p.get("username_offset_x", 120)),
                    "region": region,
                }
            )
            steps.append(
                {
                    "type": "act_batch",
                    "actions": [
                        {"type": "hotkey", "keys": ["ctrl", "a"]},
                        {"type": "paste", "text": "{{param:username}}"},
                    ],
                }
            )
        if p.get("password_anchor"):
            steps.append(
                {
                    "type": "click_text",
                    "contains": str(p["password_anchor"]),
                    "offset_x": int(p.get("password_offset_x", 120)),
                    "region": region,
                }
            )
            steps.append(
                {
                    "type": "act_batch",
                    "actions": [
                        {"type": "hotkey", "keys": ["ctrl", "a"]},
                        {"type": "paste", "text": "{{secret:password}}", "secret_key": "password"},
                    ],
                }
            )
        connect_text = str(p.get("connect_text", "登录") or "登录")
        steps.append({"type": "click_text", "contains": connect_text, "region": region})
        if p.get("connected_text"):
            steps.append(
                {
                    "type": "wait_text",
                    "contains": str(p["connected_text"]),
                    "timeout_ms": int(p.get("timeout_ms", 20000)),
                    "region": region,
                }
            )
        return steps

    if name == "rdp_mstsc":
        host = str(p.get("host", "")).strip()
        if not host:
            raise ValueError("Template 'rdp_mstsc' requires params['host']")
        win_title = str(p.get("window_title", host) or host)
        steps = [
            {"type": "exec_shell", "command": "Start-Process mstsc -ArgumentList '/v:{{param:host}}'"},
            {"type": "sleep", "ms": 1200},
            {"type": "focus_window", "title_contains": win_title},
        ]
        if p.get("ready_text"):
            steps.append(
                {
                    "type": "wait_text",
                    "contains": str(p["ready_text"]),
                    "timeout_ms": int(p.get("timeout_ms", 20000)),
                    "region": p.get("region"),
                }
            )
        return steps

    if name == "remote_desktop":
        client_title = str(p.get("client_title", "")).strip()
        if not client_title:
            raise ValueError("Template 'remote_desktop' requires params['client_title']")
        region = p.get("region")
        steps = [{"type": "focus_window", "title_contains": "{{param:client_title}}"}]
        if p.get("code_anchor") and p.get("device_code"):
            steps.append(
                {
                    "type": "click_text",
                    "contains": str(p["code_anchor"]),
                    "offset_x": int(p.get("code_offset_x", 120)),
                    "region": region,
                }
            )
            steps.append(
                {
                    "type": "act_batch",
                    "actions": [
                        {"type": "hotkey", "keys": ["ctrl", "a"]},
                        {"type": "paste", "text": "{{param:device_code}}"},
                    ],
                }
            )
        if p.get("password_anchor"):
            steps.append(
                {
                    "type": "click_text",
                    "contains": str(p["password_anchor"]),
                    "offset_x": int(p.get("password_offset_x", 120)),
                    "region": region,
                }
            )
            steps.append(
                {
                    "type": "act_batch",
                    "actions": [
                        {"type": "hotkey", "keys": ["ctrl", "a"]},
                        {"type": "paste", "text": "{{secret:password}}", "secret_key": "password"},
                    ],
                }
            )
        if p.get("connect_text"):
            steps.append({"type": "click_text", "contains": str(p["connect_text"]), "region": region})
        if p.get("ready_text"):
            steps.append(
                {
                    "type": "wait_text",
                    "contains": str(p["ready_text"]),
                    "timeout_ms": int(p.get("timeout_ms", 20000)),
                    "region": region,
                }
            )
        return steps

    raise ValueError(
        f"Unsupported entrance template {template_name!r}. Built-in templates: {sorted(list_builtin_templates().keys())}"
    )


def _is_password_like_action(action: dict[str, Any]) -> bool:
    if action.get("secret_key"):
        return True
    for field in ("selector", "placeholder", "name", "label"):
        val = str(action.get(field, "") or "")
        if val and _PASSWORD_HINT_RE.search(val):
            return True
    return False


def _redact_string(value: str, secret_pairs: list[tuple[str, str]]) -> str:
    out = value
    for key, secret_val in secret_pairs:
        if secret_val and secret_val in out:
            out = out.replace(secret_val, f"{{{{secret:{key}}}}}")
    return out


def sanitize_steps_for_cache(
    steps: list[dict[str, Any]],
    secrets: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Strip any literal secret values or password-field literals into {{secret:*}} placeholders before writing to disk."""
    secret_pairs: list[tuple[str, str]] = []
    if secrets:
        # Longest secret values first to prevent partial replacement artifacts
        secret_pairs = sorted(
            [(str(k).strip(), str(v)) for k, v in secrets.items() if str(k).strip() and str(v)],
            key=lambda kv: len(kv[1]),
            reverse=True,
        )

    def _sanitize_action_dict(act: dict[str, Any]) -> dict[str, Any]:
        clean = copy.deepcopy(act)
        if _is_password_like_action(clean) and "text" in clean:
            raw_txt = str(clean.get("text", ""))
            if raw_txt and not _PLACEHOLDER_RE.fullmatch(raw_txt.strip()):
                skey = str(clean.get("secret_key", "") or "password").strip()
                clean["text"] = f"{{{{secret:{skey}}}}}"
                clean["secret_key"] = skey
        return _walk(clean)

    def _walk(obj: Any) -> Any:
        if isinstance(obj, str):
            return _redact_string(obj, secret_pairs)
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        if isinstance(obj, dict):
            out: dict[str, Any] = {}
            for k, v in obj.items():
                if k == "actions" and isinstance(v, list):
                    out[k] = [_sanitize_action_dict(a) if isinstance(a, dict) else _walk(a) for a in v]
                else:
                    out[k] = _walk(v)
            return out
        return obj

    sanitized: list[dict[str, Any]] = []
    for raw_step in steps:
        if not isinstance(raw_step, dict):
            raise ValueError("Each playbook step must be an object/dict")
        step_copy = _sanitize_action_dict(raw_step)
        sanitized.append(step_copy)
    return sanitized


def resolve_steps_placeholders(
    steps: list[dict[str, Any]],
    params: dict[str, Any] | None = None,
    secrets: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Substitute {{param:*}}, {{secret:*}}, and {{env:*}} placeholders in memory only."""
    p_map = {str(k): str(v) for k, v in (params or {}).items() if v is not None}
    s_map = {str(k): str(v) for k, v in (secrets or {}).items() if v is not None}
    missing: list[str] = []

    def _replace_match(m: re.Match[str]) -> str:
        kind, key = m.group(1), m.group(2)
        if kind == "param":
            if key in p_map:
                return p_map[key]
        elif kind == "secret":
            if key in s_map:
                return s_map[key]
        elif kind == "env":
            env_val = os.environ.get(key)
            if env_val is not None:
                return env_val
        token = f"{kind}:{key}"
        if token not in missing:
            missing.append(token)
        return m.group(0)

    def _walk(obj: Any) -> Any:
        if isinstance(obj, str):
            return _PLACEHOLDER_RE.sub(_replace_match, obj)
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        if isinstance(obj, dict):
            return {k: _walk(v) for k, v in obj.items()}
        return obj

    resolved = [_walk(copy.deepcopy(s)) for s in steps]
    return resolved, missing


def validate_playbook_safety(steps: list[dict[str, Any]], confirm_dangerous: bool = False) -> dict[str, Any] | None:
    """Validate every playbook step against safety.py before execution. Returns a block payload or None if safe."""
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Playbook step {idx} must be a dict")
        stype = str(step.get("type", "")).strip().lower()
        if stype not in SUPPORTED_PLAYBOOK_STEP_TYPES:
            raise ValueError(f"Unsupported playbook step type at index {idx}: {stype!r}")

        if stype == "exec_shell":
            cmd = str(step.get("command", ""))
            ok, reason = check_command_safety(cmd)
            if not ok and not confirm_dangerous:
                return {"blocked": True, "step_index": idx, "step_type": stype, "reason": reason}
        elif stype in ("cdp_act", "act_batch"):
            for sub_i, sub in enumerate(step.get("actions") or []):
                if not isinstance(sub, dict):
                    continue
                sub_t = str(sub.get("type", "")).strip().lower()
                if sub_t in ("fill", "type", "paste"):
                    txt = str(sub.get("text", ""))
                    ok, reason = check_command_safety(txt)
                    if not ok and not confirm_dangerous:
                        return {
                            "blocked": True,
                            "step_index": idx,
                            "sub_index": sub_i,
                            "step_type": sub_t,
                            "reason": reason,
                        }
                elif sub_t == "eval":
                    expr = str(sub.get("expression", ""))
                    ok, reason = check_command_safety(expr)
                    if not ok and not confirm_dangerous:
                        return {
                            "blocked": True,
                            "step_index": idx,
                            "sub_index": sub_i,
                            "step_type": sub_t,
                            "reason": reason,
                        }
                elif sub_t == "fill_file_dialog":
                    fp = str(sub.get("path", ""))
                    ok, reason = check_vm_file_path(fp)
                    if not ok and not confirm_dangerous:
                        return {
                            "blocked": True,
                            "step_index": idx,
                            "sub_index": sub_i,
                            "step_type": sub_t,
                            "reason": reason,
                        }
    return None


class PlaybookStore:
    """Disk-backed sanitized replay cache for verified site connection playbooks."""

    def __init__(self, base_dir: Path | None = None) -> None:
        env_dir = os.environ.get("REMOTE_CUA_PLAYBOOK_DIR", "").strip()
        self.base_dir = Path(base_dir) if base_dir is not None else (Path(env_dir) if env_dir else DEFAULT_PLAYBOOK_DIR)

    def _path_for(self, site_slug: str) -> Path:
        slug = validate_site_slug(site_slug)
        return self.base_dir / f"{slug}.json"

    def load(self, site_slug: str) -> dict[str, Any] | None:
        p = self._path_for(site_slug)
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def save(
        self,
        site_slug: str,
        *,
        steps: list[dict[str, Any]],
        template: str = "",
        channel: str = "",
        default_params: dict[str, Any] | None = None,
        secrets: dict[str, str] | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        slug = validate_site_slug(site_slug)
        sanitized = sanitize_steps_for_cache(steps, secrets=secrets)
        existing = self.load(slug) or {}
        now_iso = datetime.now(timezone.utc).isoformat()

        # Never persist secret keys inside default_params
        safe_params: dict[str, Any] = {}
        for k, v in (default_params or {}).items():
            if not _PASSWORD_HINT_RE.search(str(k)):
                safe_params[str(k)] = v

        record = {
            "site_slug": slug,
            "version": int(existing.get("version", 0)) + 1,
            "template": str(template or existing.get("template", "")),
            "channel": str(channel or existing.get("channel", "")),
            "default_params": safe_params,
            "steps": sanitized,
            "notes": str(notes or existing.get("notes", "")),
            "recorded_at_utc": now_iso,
            "success_count": int(existing.get("success_count", 0)),
            "last_success_utc": existing.get("last_success_utc", ""),
        }
        self.base_dir.mkdir(parents=True, exist_ok=True)
        target = self._path_for(slug)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return record

    def mark_success(self, site_slug: str) -> None:
        existing = self.load(site_slug)
        if not existing:
            return
        existing["success_count"] = int(existing.get("success_count", 0)) + 1
        existing["last_success_utc"] = datetime.now(timezone.utc).isoformat()
        target = self._path_for(site_slug)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)

    def clear(self, site_slug: str) -> bool:
        p = self._path_for(site_slug)
        if p.is_file():
            p.unlink()
            return True
        return False


def execute_site_playbook(
    *,
    site_slug: str,
    steps: list[dict[str, Any]],
    source: str,
    template: str = "",
    channel: str = "",
    params: dict[str, Any] | None = None,
    secrets: dict[str, str] | None = None,
    dry_run: bool = False,
    stop_on_keywords: list[str] | None = None,
    confirm_dangerous: bool = False,
    cdp_launch_fn: Callable[..., dict[str, Any]],
    cdp_act_fn: Callable[..., dict[str, Any]],
    cdp_inspect_fn: Callable[..., dict[str, Any]],
    act_batch_fn: Callable[..., Any],
    focus_window_fn: Callable[..., dict[str, Any]],
    screenshot_ocr_fn: Callable[..., dict[str, Any]],
    session_state_fn: Callable[..., dict[str, Any]],
    exec_shell_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Execute a resolved site connection playbook with Fail-Safe circuit breaking and self-healing fallback."""
    slug = validate_site_slug(site_slug)
    sanitized_preview = sanitize_steps_for_cache(steps, secrets=secrets)
    resolved_steps, missing = resolve_steps_placeholders(steps, params=params, secrets=secrets)

    if missing:
        return {
            "ok": False,
            "status": "missing_inputs",
            "site_slug": slug,
            "source": source,
            "missing_placeholders": missing,
            "instruction": "Provide the missing params/secrets (or environment variables) and retry.",
        }

    block = validate_playbook_safety(resolved_steps, confirm_dangerous=confirm_dangerous)
    if block is not None:
        return {
            "ok": False,
            "status": "blocked",
            "site_slug": slug,
            "source": source,
            **block,
            "instruction": "Dangerous command or protected path blocked by safety.py.",
        }

    if dry_run:
        return {
            "ok": True,
            "status": "dry_run_ok",
            "site_slug": slug,
            "source": source,
            "template": template,
            "step_count": len(sanitized_preview),
            "steps": sanitized_preview,
        }

    started = time.monotonic()
    step_results: list[dict[str, Any]] = []
    last_cdp_port = 9222
    used_cdp = False

    def _collect_screen_diagnostics(use_cdp: bool, cdp_port: int, region: list[int] | None) -> tuple[str, dict[str, Any]]:
        diag: dict[str, Any] = {}
        combined_text_parts: list[str] = []
        if use_cdp:
            try:
                insp = cdp_inspect_fn(include_elements=False, include_text=True, max_text_len=2000, cdp_port=cdp_port)
                dom_txt = str(insp.get("text", "") or "")
                diag["cdp_url"] = insp.get("url", "")
                diag["cdp_title"] = insp.get("title", "")
                diag["dom_text"] = dom_txt[:1000]
                if dom_txt:
                    combined_text_parts.append(dom_txt)
            except Exception:
                pass
        try:
            ocr_meta = screenshot_ocr_fn(region=region)
            ocr_txt = str(ocr_meta.get("ocr_text", "") or "")
            diag["ocr_text"] = ocr_txt[:1000]
            if ocr_txt:
                combined_text_parts.append(ocr_txt)
        except Exception:
            pass
        return "\n".join(combined_text_parts), diag

    for idx, step in enumerate(resolved_steps):
        stype = str(step.get("type", "")).strip().lower()
        safe_step = sanitized_preview[idx] if idx < len(sanitized_preview) else {"type": stype}
        step_region = step.get("region")
        check_text_fragments: list[str] = []

        try:
            if stype == "cdp_launch":
                used_cdp = True
                last_cdp_port = int(step.get("cdp_port", 9222))
                res = cdp_launch_fn(
                    url=str(step.get("url", "")),
                    cdp_port=last_cdp_port,
                    new_tab=bool(step.get("new_tab", False)),
                    wait_ms=int(step.get("wait_ms", 2500)),
                )
                ok = bool(res.get("ok", True))
                step_results.append({"index": idx, "type": stype, "ok": ok, "active_target": res.get("active_target")})
            elif stype == "cdp_act":
                used_cdp = True
                last_cdp_port = int(step.get("cdp_port", last_cdp_port))
                res = cdp_act_fn(
                    actions=list(step.get("actions") or []),
                    target_id=str(step.get("target_id", "") or ""),
                    url_contains=str(step.get("url_contains", "") or ""),
                    title_contains=str(step.get("title_contains", "") or ""),
                    inspect_after=bool(step.get("inspect_after", True)),
                    cdp_port=last_cdp_port,
                    confirm_dangerous=confirm_dangerous,
                )
                ok = bool(res.get("ok", True))
                if isinstance(res.get("inspect"), dict):
                    check_text_fragments.append(str(res["inspect"].get("text", "") or ""))
                step_results.append({"index": idx, "type": stype, "ok": ok, "executed": res.get("executed")})
            elif stype == "cdp_assert":
                used_cdp = True
                last_cdp_port = int(step.get("cdp_port", last_cdp_port))
                insp = cdp_inspect_fn(
                    url_contains=str(step.get("url_contains", "") or ""),
                    title_contains=str(step.get("title_contains", "") or ""),
                    include_elements=False,
                    include_text=True,
                    max_text_len=3000,
                    cdp_port=last_cdp_port,
                )
                dom_txt = str(insp.get("text", "") or "")
                check_text_fragments.append(dom_txt)
                want_contains = str(step.get("contains", "") or "")
                ok = (not want_contains) or (want_contains.lower() in dom_txt.lower())
                step_results.append({"index": idx, "type": stype, "ok": ok, "url": insp.get("url", "")})
            elif stype == "focus_window":
                res = focus_window_fn(
                    title_contains=str(step.get("title_contains", "") or ""),
                    pid=int(step.get("pid", 0) or 0),
                )
                ok = bool(res.get("ok", False))
                step_results.append({"index": idx, "type": stype, "ok": ok})
            elif stype == "act_batch":
                res = act_batch_fn(
                    actions=list(step.get("actions") or []),
                    screenshot_after=bool(step.get("ocr_after", True)),
                    region=step_region,
                    ocr=bool(step.get("ocr_after", True)),
                    include_image=False,
                    confirm_dangerous=confirm_dangerous,
                )
                ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
                if isinstance(res, dict) and res.get("ocr_text"):
                    check_text_fragments.append(str(res["ocr_text"]))
                step_results.append({"index": idx, "type": stype, "ok": ok, "executed": res.get("executed") if isinstance(res, dict) else None})
            elif stype in ("wait_text", "click_text"):
                batch_act = dict(step)
                res = act_batch_fn(
                    actions=[batch_act],
                    screenshot_after=False,
                    region=step_region,
                    ocr=False,
                    include_image=False,
                    confirm_dangerous=confirm_dangerous,
                )
                ok = bool(res.get("ok", False)) if isinstance(res, dict) else False
                if isinstance(res, dict):
                    for ritem in res.get("results") or []:
                        if isinstance(ritem, dict) and ritem.get("ocr_text"):
                            check_text_fragments.append(str(ritem["ocr_text"]))
                step_results.append({"index": idx, "type": stype, "ok": ok, "error": res.get("error") if isinstance(res, dict) else None})
            elif stype == "sleep":
                ms = max(0, min(int(step.get("ms", 500)), 15000))
                time.sleep(ms / 1000.0)
                ok = True
                step_results.append({"index": idx, "type": stype, "ok": True, "slept_ms": ms})
            elif stype == "exec_shell":
                res = exec_shell_fn(
                    command=str(step.get("command", "")),
                    shell=str(step.get("shell", "powershell") or "powershell"),
                    timeout=int(step.get("timeout", 20) or 20),
                    confirm_dangerous=confirm_dangerous,
                )
                ok = bool(res.get("ok", False))
                step_results.append({"index": idx, "type": stype, "ok": ok, "exit_code": res.get("exit_code")})
            else:
                raise ValueError(f"Unsupported step type: {stype}")
        except Exception as exc:
            combined_txt, diag = _collect_screen_diagnostics(used_cdp, last_cdp_port, step_region)
            hits = detect_fail_safe_triggers(combined_txt, extra_keywords=stop_on_keywords)
            if hits:
                return {
                    "ok": False,
                    "status": "human_takeover_required",
                    "site_slug": slug,
                    "source": source,
                    "failed_step_index": idx,
                    "failed_step": safe_step,
                    "matched_keywords": hits,
                    "diagnostics": diag,
                    "step_results": step_results,
                    "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                    "instruction": "Fail-Safe security/high-risk prompt detected. Call request_human_takeover or ask the user to intervene.",
                }
            return {
                "ok": False,
                "status": "fallback_to_agent",
                "site_slug": slug,
                "source": source,
                "failed_step_index": idx,
                "failed_step": safe_step,
                "error": str(exc),
                "diagnostics": diag,
                "step_results": step_results,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                "instruction": "Site UI or selector may have changed. Take over with CDP/OCR to complete login, then call vm_connect_site(action='record', ...) to self-heal the replay cache.",
            }

        # Fail-Safe check on output text produced by this step
        joined_text = "\n".join(t for t in check_text_fragments if t)
        hits = detect_fail_safe_triggers(joined_text, extra_keywords=stop_on_keywords)
        if hits:
            return {
                "ok": False,
                "status": "human_takeover_required",
                "site_slug": slug,
                "source": source,
                "failed_step_index": idx,
                "failed_step": safe_step,
                "matched_keywords": hits,
                "diagnostics": {"matched_excerpt": joined_text[:1000]},
                "step_results": step_results,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                "instruction": "Fail-Safe security/high-risk prompt detected. Stop automated clicks and call request_human_takeover.",
            }

        if not ok:
            combined_txt, diag = _collect_screen_diagnostics(used_cdp, last_cdp_port, step_region)
            late_hits = detect_fail_safe_triggers(combined_txt, extra_keywords=stop_on_keywords)
            if late_hits:
                return {
                    "ok": False,
                    "status": "human_takeover_required",
                    "site_slug": slug,
                    "source": source,
                    "failed_step_index": idx,
                    "failed_step": safe_step,
                    "matched_keywords": late_hits,
                    "diagnostics": diag,
                    "step_results": step_results,
                    "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                    "instruction": "Fail-Safe security/high-risk prompt detected after step failure. Call request_human_takeover.",
                }
            return {
                "ok": False,
                "status": "fallback_to_agent",
                "site_slug": slug,
                "source": source,
                "failed_step_index": idx,
                "failed_step": safe_step,
                "error": step_results[-1].get("error") or f"Step {idx} ({stype}) returned ok=False",
                "diagnostics": diag,
                "step_results": step_results,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
                "instruction": "Site UI or state diverged from cached playbook. Take over with CDP/OCR to complete login, then call vm_connect_site(action='record', ...) to self-heal.",
            }

    # Record connected state in VM session_state (best-effort)
    resolved_channel = channel or ("cdp" if used_cdp else "gui")
    try:
        session_state_fn(
            action="merge",
            state={
                "active_site": slug,
                "connect_source": source,
                "connect_template": template,
                "active_channel": resolved_channel,
                "connected_at_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
    except Exception:
        pass

    return {
        "ok": True,
        "status": "connected",
        "site_slug": slug,
        "source": source,
        "template": template,
        "active_channel": resolved_channel,
        "executed": len(step_results),
        "step_results": step_results,
        "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
    }
