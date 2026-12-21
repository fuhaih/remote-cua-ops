"""Host-side frame-change filtering, event hook registry, and incremental dirty-rect OCR helpers."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

FrameHook = Callable[[dict[str, Any]], None]

_HOOKS_LOCK = threading.Lock()
_FRAME_HOOKS: dict[str, FrameHook] = {}


def register_frame_hook(name: str, callback: FrameHook) -> None:
    """Register a host-side subscriber notified whenever a non-noise VM dirty-rect event arrives."""
    clean_name = str(name).strip()
    if not clean_name:
        raise ValueError("Hook name must not be empty")
    if not callable(callback):
        raise ValueError("Hook callback must be callable")
    with _HOOKS_LOCK:
        _FRAME_HOOKS[clean_name] = callback


def unregister_frame_hook(name: str) -> bool:
    """Remove a registered host-side frame hook."""
    with _HOOKS_LOCK:
        return _FRAME_HOOKS.pop(str(name).strip(), None) is not None


def list_frame_hooks() -> list[str]:
    """Return names of currently registered host-side frame hooks."""
    with _HOOKS_LOCK:
        return sorted(_FRAME_HOOKS.keys())


def clear_frame_hooks() -> None:
    """Clear all registered host-side frame hooks (primarily for tests)."""
    with _HOOKS_LOCK:
        _FRAME_HOOKS.clear()


def dispatch_frame_event(event: dict[str, Any]) -> list[str]:
    """Dispatch a frame-change event to all registered hooks without letting one failure break others."""
    with _HOOKS_LOCK:
        items = list(_FRAME_HOOKS.items())
    errors: list[str] = []
    for name, cb in items:
        try:
            cb(event)
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    return errors


def _rect_inside(inner: list[int], outer: list[int]) -> bool:
    ix, iy, iw, ih = inner
    ox, oy, ow, oh = outer
    return ix >= ox and iy >= oy and (ix + iw) <= (ox + ow) and (iy + ih) <= (oy + oh)


def _rects_intersect(a: list[int], b: list[int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not (ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay)


def is_ignorable_dirty_rect(
    dirty_rect: list[int] | None,
    screen_width: int,
    screen_height: int,
    *,
    watch_region: list[int] | None = None,
    ignore_clock: bool = True,
    ignore_cursor_noise: bool = True,
    min_area: int = 128,
) -> bool:
    """Second-layer host semantic noise filter (taskbar clock tick & blinking cursor)."""
    if not dirty_rect or len(dirty_rect) != 4:
        return False
    dx, dy, dw, dh = (int(v) for v in dirty_rect)
    if dw <= 0 or dh <= 0:
        return True

    if ignore_clock and screen_width >= 640 and screen_height >= 480:
        clock_strip = [max(0, screen_width - 180), max(0, screen_height - 52), 180, 52]
        watch_targets_clock = watch_region is not None and _rects_intersect(watch_region, clock_strip)
        if not watch_targets_clock and _rect_inside([dx, dy, dw, dh], clock_strip):
            return True

    if ignore_cursor_noise:
        if dw * dh < min_area:
            return True
        if dw <= 12 and dh <= 28:
            return True

    return False


def wait_for_filtered_frame_change(
    request_fn: Callable[..., dict[str, Any]],
    *,
    since_seq: int = 0,
    timeout_ms: int = 10000,
    settle_ms: int = 250,
    max_coalesce_ms: int = 0,
    region: list[int] | None = None,
    include_image: bool = True,
    quality: int = 88,
    max_width: int = 0,
    grayscale: bool = False,
    ignore_clock: bool = True,
    ignore_cursor_noise: bool = True,
    base_timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Wait for the next meaningful VM frame change via Worker /frame/wait with Worker-first & host fallback noise filtering."""
    clamped_timeout = max(100, min(int(timeout_ms), 60000))
    clamped_settle = max(0, min(int(settle_ms), 5000))
    clamped_max_coalesce = max(0, min(int(max_coalesce_ms), clamped_timeout)) if max_coalesce_ms else 0
    started = time.monotonic()
    deadline = started + clamped_timeout / 1000.0
    cursor_seq = max(0, int(since_seq))
    ignored_noise_events = 0

    while True:
        remaining_ms = int(round((deadline - time.monotonic()) * 1000))
        if remaining_ms <= 0:
            return {
                "ok": True,
                "changed": False,
                "unchanged": True,
                "timed_out": True,
                "coalesce_capped": False,
                "frame_seq": cursor_seq,
                "since_seq": since_seq,
                "dirty_rect": None,
                "ignored_noise_events": ignored_noise_events,
                "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
            }

        params: dict[str, Any] = {
            "since_seq": cursor_seq,
            "timeout_ms": remaining_ms,
            "settle_ms": clamped_settle,
            "include_image": "true" if include_image else "false",
            "quality": max(20, min(int(quality), 100)),
            "max_width": max(0, int(max_width)),
            "ignore_clock": "true" if ignore_clock else "false",
            "ignore_cursor_noise": "true" if ignore_cursor_noise else "false",
        }
        if clamped_max_coalesce > 0:
            params["max_coalesce_ms"] = max(clamped_settle, min(clamped_max_coalesce, remaining_ms))
        if region is not None:
            params["region"] = f"{region[0]},{region[1]},{region[2]},{region[3]}"
        if grayscale:
            params["grayscale"] = "true"

        req_timeout = max(base_timeout_sec, remaining_ms / 1000.0 + 10.0)
        res = request_fn("GET", "/frame/wait", params=params, timeout=req_timeout)

        worker_ignored = int(res.get("worker_ignored_noise_events", 0) or 0)
        new_seq = int(res.get("frame_seq", cursor_seq) or cursor_seq)
        if not res.get("changed"):
            res["ignored_noise_events"] = ignored_noise_events + worker_ignored
            res["elapsed_ms"] = int(round((time.monotonic() - started) * 1000))
            return res

        dirty_rect = res.get("dirty_rect")
        sw = int(res.get("screen_width", 0) or 0)
        sh = int(res.get("screen_height", 0) or 0)
        if is_ignorable_dirty_rect(
            dirty_rect,
            sw,
            sh,
            watch_region=region,
            ignore_clock=ignore_clock,
            ignore_cursor_noise=ignore_cursor_noise,
        ):
            ignored_noise_events += 1 + worker_ignored
            cursor_seq = max(cursor_seq + 1, new_seq)
            continue

        res["ignored_noise_events"] = ignored_noise_events + worker_ignored
        res["elapsed_ms"] = int(round((time.monotonic() - started) * 1000))
        dispatch_frame_event(res)
        return res
