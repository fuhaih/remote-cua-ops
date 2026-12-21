"""Silent SSE metadata frame subscriber, hotspot backoff, live terminal OCR log, and background disconnect sentinel.

Architectural invariants:
1. Passive SSE stream receives ONLY ~120-byte dirty-rect metadata JSON (never pushes JPEG frames).
2. Level-0 silent default: when neither live OCR log nor sentinel is active, 0 images are fetched and 0 OCR runs occur.
3. Hard rate limits + region isolation + hotspot anti-flap backoff protect host & VM even when Task Manager or live charts run.
4. Strictly host-local digestion: ZERO automatic LLM / fast-brain calls are ever triggered from frame events.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from .frame_stream import dispatch_frame_event, is_ignorable_dirty_rect
from .site_connect import detect_fail_safe_triggers

DEFAULT_LIVE_LOG_DIR = Path(__file__).resolve().parents[3] / ".cache" / "live_logs"
DEFAULT_LOG_MAX_AGE_DAYS = 7.0
DEFAULT_LOG_MAX_FILES = 50
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per session log file

# Extra connection/session-drop & security-interception triggers for background sentinel
SENTINEL_EXTRA_KEYWORDS: tuple[str, ...] = (
    "连接已断开",
    "断开连接",
    "连接断开",
    "连接超时",
    "会话已断开",
    "会话超时",
    "会话已过期",
    "会话失效",
    "重新连接",
    "网络异常",
    "网络中断",
    "已离线",
    "已被拦截",
    "安全拦截",
    "病毒警告",
    "disconnected",
    "connection lost",
    "session expired",
    "session timed out",
    "remote desktop disconnected",
    "reconnecting",
)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _rects_intersect(a: list[int], b: list[int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not (ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay)


def _normalize_line_for_overlap(line: str) -> str:
    return " ".join(line.strip().split())


def deduplicate_terminal_lines(
    prev_lines: list[str],
    curr_lines: list[str],
    *,
    max_overlap_window: int = 80,
) -> list[str]:
    """Extract only genuinely new lines appended to a scrolling terminal snapshot using suffix-prefix overlap."""
    cleaned_curr = [ln.rstrip() for ln in curr_lines if ln.strip()]
    if not cleaned_curr:
        return []
    cleaned_prev = [ln.rstrip() for ln in prev_lines if ln.strip()]
    if not cleaned_prev:
        return cleaned_curr

    prev_tail = cleaned_prev[-max_overlap_window:]
    norm_prev = [_normalize_line_for_overlap(x) for x in prev_tail]
    norm_curr = [_normalize_line_for_overlap(x) for x in cleaned_curr]

    # Exact duplicate frame
    if norm_curr == norm_prev[-len(norm_curr) :]:
        return []

    max_k = min(len(norm_prev), len(norm_curr))
    best_k = 0
    for k in range(max_k, 0, -1):
        if norm_prev[-k:] == norm_curr[:k]:
            best_k = k
            break

    if best_k > 0:
        return cleaned_curr[best_k:]

    # Fallback: if OCR had a minor character jitter on the first line, try matching from the last identical anchor line
    last_prev_norm = norm_prev[-1]
    for idx in range(len(norm_curr) - 1, -1, -1):
        if norm_curr[idx] == last_prev_norm:
            return cleaned_curr[idx + 1 :]

    # If the bottom lines match except the very last line (in-place progress update), emit only the updated tail
    if len(norm_prev) >= 2 and len(norm_curr) >= 2 and norm_prev[-2] == norm_curr[-2] and norm_prev[-1] != norm_curr[-1]:
        return [cleaned_curr[-1]]

    return cleaned_curr


@dataclass
class _HotspotBucket:
    non_alert_hits: deque[float] = field(default_factory=deque)
    backoff_until: float = 0.0
    backoff_level: int = 0
    last_seen: float = 0.0


class HotspotBackoffTracker:
    """Auto-backoff tracker for noisy repeating dirty regions (e.g. Task Manager graphs / live counters)."""

    def __init__(
        self,
        *,
        grid_px: int = 64,
        window_sec: float = 30.0,
        flap_threshold: int = 4,
        base_backoff_sec: float = 10.0,
        max_backoff_sec: float = 30.0,
        cooldown_reset_sec: float = 60.0,
    ) -> None:
        self.grid_px = max(16, int(grid_px))
        self.window_sec = max(5.0, float(window_sec))
        self.flap_threshold = max(2, int(flap_threshold))
        self.base_backoff_sec = max(2.0, float(base_backoff_sec))
        self.max_backoff_sec = max(self.base_backoff_sec, float(max_backoff_sec))
        self.cooldown_reset_sec = max(self.window_sec, float(cooldown_reset_sec))
        self._buckets: dict[tuple[int, int, int, int], _HotspotBucket] = {}
        self.suppressed_events: int = 0

    def _bucket_key(self, rect: list[int]) -> tuple[int, int, int, int]:
        g = self.grid_px
        x, y, w, h = (int(v) for v in rect)
        return (x // g, y // g, max(1, (w + g - 1) // g), max(1, (h + g - 1) // g))

    def is_suppressed(self, rect: list[int] | None, *, now: float | None = None) -> bool:
        if not rect or len(rect) != 4:
            return False
        ts = time.monotonic() if now is None else now
        key = self._bucket_key(rect)
        bucket = self._buckets.get(key)
        if bucket is None:
            return False
        if (ts - bucket.last_seen) >= self.cooldown_reset_sec:
            self._buckets.pop(key, None)
            return False
        if ts < bucket.backoff_until:
            self.suppressed_events += 1
            return True
        return False

    def record_benign_ocr(self, rect: list[int] | None, *, now: float | None = None) -> float:
        """Record a non-alert OCR check for rect. Returns applied backoff seconds (0.0 if not backed off)."""
        if not rect or len(rect) != 4:
            return 0.0
        ts = time.monotonic() if now is None else now
        key = self._bucket_key(rect)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _HotspotBucket()
            self._buckets[key] = bucket

        if bucket.last_seen > 0 and (ts - bucket.last_seen) >= self.cooldown_reset_sec:
            bucket.non_alert_hits.clear()
            bucket.backoff_level = 0
            bucket.backoff_until = 0.0

        bucket.last_seen = ts
        bucket.non_alert_hits.append(ts)
        cutoff = ts - self.window_sec
        while bucket.non_alert_hits and bucket.non_alert_hits[0] < cutoff:
            bucket.non_alert_hits.popleft()

        if len(bucket.non_alert_hits) >= self.flap_threshold:
            backoff_sec = min(self.max_backoff_sec, self.base_backoff_sec * (2**bucket.backoff_level))
            bucket.backoff_level = min(bucket.backoff_level + 1, 4)
            bucket.backoff_until = ts + backoff_sec
            return backoff_sec
        return 0.0

    def reset(self) -> None:
        self._buckets.clear()
        self.suppressed_events = 0

    def active_hotspots_count(self, *, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        return sum(1 for b in self._buckets.values() if ts < b.backoff_until)


class LiveFrameMonitor:
    """Host-side passive SSE metadata subscriber + opt-in live terminal OCR log + opt-in background sentinel."""

    def __init__(
        self,
        *,
        base_url_fn: Callable[[], str],
        headers_fn: Callable[[], dict[str, str]],
        fetch_dirty_fn: Callable[..., dict[str, Any]],
        ocr_fn: Callable[[dict[str, Any]], dict[str, Any]],
        log_dir: Path | None = None,
        log_max_age_days: float = DEFAULT_LOG_MAX_AGE_DAYS,
        log_max_files: int = DEFAULT_LOG_MAX_FILES,
        log_max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    ) -> None:
        self._base_url_fn = base_url_fn
        self._headers_fn = headers_fn
        self._fetch_dirty_fn = fetch_dirty_fn
        self._ocr_fn = ocr_fn
        env_log_dir = os.environ.get("REMOTE_CUA_LIVE_LOG_DIR", "").strip()
        self._log_dir = Path(log_dir) if log_dir is not None else (Path(env_log_dir) if env_log_dir else DEFAULT_LIVE_LOG_DIR)
        self._log_max_age_days = max(0.0, float(log_max_age_days))
        self._log_max_files = max(1, int(log_max_files))
        self._log_max_bytes = max(256, int(log_max_bytes))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._sse_thread: threading.Thread | None = None

        # Level-0 silent metadata state
        self._sse_running: bool = False
        self._sse_connected: bool = False
        self._sse_last_error: str = ""
        self._sse_events_received: int = 0
        self._sse_reconnects: int = 0
        self._latest_frame_seq: int = 0
        self._latest_dirty_rect: list[int] | None = None
        self._latest_screen_size: tuple[int, int] = (0, 0)
        self._last_event_monotonic: float = 0.0
        self._last_event_utc: str = ""

        # Opt-in Live Terminal OCR Log state
        self._log_active: bool = False
        self._log_session_id: str = ""
        self._log_path: Path | None = None
        self._log_region: list[int] | None = None
        self._log_min_interval_sec: float = 1.0
        self._log_expires_monotonic: float = 0.0
        self._log_expires_utc: str = ""
        self._log_stop_contains: str = ""
        self._log_stop_regex: re.Pattern[str] | None = None
        self._log_auto_stop_on_match: bool = True
        self._log_stop_matched: bool = False
        self._log_matched_text: str = ""
        self._log_last_ocr_monotonic: float = 0.0
        self._log_last_seq: int = 0
        self._log_ocr_runs: int = 0
        self._log_prev_frame_lines: list[str] = []
        self._log_lines_buffer: deque[str] = deque(maxlen=2000)
        self._log_total_lines_written: int = 0
        self._log_bytes_written: int = 0
        self._log_file_capped: bool = False
        self._log_last_pruned_files: int = 0

        # Opt-in Background Disconnect / Anomaly Sentinel state
        self._sentinel_active: bool = False
        self._sentinel_paused_on_alert: bool = False
        self._sentinel_region: list[int] | None = None
        self._sentinel_min_interval_sec: float = 5.0
        self._sentinel_min_changed_blocks: int = 4
        self._sentinel_expires_monotonic: float = 0.0
        self._sentinel_expires_utc: str = ""
        self._sentinel_extra_keywords: list[str] = []
        self._sentinel_auto_pause_on_alert: bool = True
        self._sentinel_last_ocr_monotonic: float = 0.0
        self._sentinel_last_seq: int = 0
        self._sentinel_ocr_runs: int = 0
        self._sentinel_alerts: deque[dict[str, Any]] = deque(maxlen=50)
        self._sentinel_hotspot = HotspotBackoffTracker()

    # ------------------------------------------------------------------
    # Silent SSE Metadata Subscriber Lifecycle
    # ------------------------------------------------------------------

    def ensure_stream_running(self) -> None:
        with self._lock:
            if self._sse_running and self._sse_thread is not None and self._sse_thread.is_alive():
                return
            self._stop_event.clear()
            self._sse_running = True
            self._sse_thread = threading.Thread(
                target=self._sse_loop,
                name="CuaHostFrameStreamSubscriber",
                daemon=True,
            )
            self._sse_thread.start()

    def stop_all(self) -> None:
        """Stop live OCR log, sentinel, and SSE subscriber cleanly (e.g. on vm_suspend)."""
        with self._lock:
            self._log_active = False
            self._sentinel_active = False
            self._sse_running = False
            self._sse_connected = False
            self._stop_event.set()
            t = self._sse_thread
            self._sse_thread = None
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def get_latest_frame_seq(self) -> int:
        with self._lock:
            if self._sse_connected and self._latest_frame_seq > 0:
                return self._latest_frame_seq
            return 0

    def _sse_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                url = self._base_url_fn().rstrip("/") + "/frame/stream"
                headers = {**self._headers_fn(), "Accept": "text/event-stream"}
                with self._lock:
                    since_seq = self._latest_frame_seq
                params = {
                    "since_seq": since_seq,
                    "min_push_ms": 250,
                    "heartbeat_ms": 15000,
                    "ignore_clock": "true",
                    "ignore_cursor_noise": "true",
                }
                timeout = httpx.Timeout(connect=5.0, read=25.0, write=5.0, pool=5.0)
                with httpx.Client(trust_env=False, timeout=timeout) as client:
                    with client.stream("GET", url, headers=headers, params=params) as resp:
                        resp.raise_for_status()
                        with self._lock:
                            self._sse_connected = True
                            self._sse_last_error = ""
                        backoff = 1.0

                        event_name = "message"
                        data_lines: list[str] = []
                        for raw_line in resp.iter_lines():
                            if self._stop_event.is_set():
                                break
                            line = raw_line.strip()
                            if not line:
                                if data_lines:
                                    payload_str = "\n".join(data_lines)
                                    data_lines = []
                                    self._handle_sse_message(event_name, payload_str)
                                event_name = "message"
                                continue
                            if line.startswith(":"):
                                continue
                            if line.startswith("event:"):
                                event_name = line[6:].strip()
                            elif line.startswith("data:"):
                                data_lines.append(line[5:].strip())
            except Exception as exc:
                with self._lock:
                    self._sse_connected = False
                    self._sse_last_error = str(exc)[:300]
                    self._sse_reconnects += 1
                if self._stop_event.wait(backoff):
                    break
                backoff = min(5.0, backoff * 2.0)

        with self._lock:
            self._sse_connected = False
            self._sse_running = False

    def _handle_sse_message(self, event_name: str, payload_str: str) -> None:
        try:
            payload = json.loads(payload_str)
        except Exception:
            return
        if not isinstance(payload, dict):
            return

        if event_name == "ready":
            with self._lock:
                seq = int(payload.get("frame_seq", 0) or 0)
                if seq > self._latest_frame_seq:
                    self._latest_frame_seq = seq
                sw = int(payload.get("screen_width", 0) or 0)
                sh = int(payload.get("screen_height", 0) or 0)
                if sw > 0 and sh > 0:
                    self._latest_screen_size = (sw, sh)
            return

        if event_name == "frame_change" or payload.get("changed"):
            self.process_frame_event(payload)

    def process_frame_event(self, event: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        """Process one dirty-rect metadata event from SSE (or directly in unit tests).

        Level-0 silent by default: fetches 0 images and runs 0 OCR when both opt-in consumers are inactive.
        """
        ts = time.monotonic() if now is None else now
        seq = int(event.get("frame_seq", 0) or 0)
        dirty_rect = event.get("dirty_rect")
        sw = int(event.get("screen_width", 0) or 0)
        sh = int(event.get("screen_height", 0) or 0)
        changed_blocks = int(event.get("changed_blocks", 0) or 0)

        log_due = False
        log_region: list[int] | None = None
        log_since_seq = 0
        sentinel_due = False
        sentinel_region: list[int] | None = None
        sentinel_since_seq = 0

        with self._lock:
            self._sse_events_received += 1
            if seq > self._latest_frame_seq:
                self._latest_frame_seq = seq
            if isinstance(dirty_rect, list) and len(dirty_rect) == 4:
                self._latest_dirty_rect = [int(v) for v in dirty_rect]
            if sw > 0 and sh > 0:
                self._latest_screen_size = (sw, sh)
            self._last_event_monotonic = ts
            self._last_event_utc = _utc_now_iso()

            # Auto-expire TTLs
            if self._log_active and self._log_expires_monotonic > 0 and ts >= self._log_expires_monotonic:
                self._log_active = False
            if self._sentinel_active and self._sentinel_expires_monotonic > 0 and ts >= self._sentinel_expires_monotonic:
                self._sentinel_active = False

            # Check opt-in Live Terminal OCR Log eligibility
            if self._log_active and isinstance(dirty_rect, list) and len(dirty_rect) == 4:
                in_region = (self._log_region is None) or _rects_intersect(dirty_rect, self._log_region)
                interval_ok = (self._log_last_ocr_monotonic <= 0) or ((ts - self._log_last_ocr_monotonic) >= self._log_min_interval_sec)
                if in_region and interval_ok:
                    log_due = True
                    log_region = list(self._log_region) if self._log_region is not None else None
                    log_since_seq = self._log_last_seq
                    self._log_last_ocr_monotonic = ts

            # Check opt-in Background Sentinel eligibility
            if self._sentinel_active and not self._sentinel_paused_on_alert and isinstance(dirty_rect, list) and len(dirty_rect) == 4:
                in_region = (self._sentinel_region is None) or _rects_intersect(dirty_rect, self._sentinel_region)
                blocks_ok = (changed_blocks <= 0) or (changed_blocks >= self._sentinel_min_changed_blocks)
                not_noise = not is_ignorable_dirty_rect(dirty_rect, sw, sh, watch_region=self._sentinel_region)
                interval_ok = (self._sentinel_last_ocr_monotonic <= 0) or ((ts - self._sentinel_last_ocr_monotonic) >= self._sentinel_min_interval_sec)
                if in_region and blocks_ok and not_noise and interval_ok:
                    if not self._sentinel_hotspot.is_suppressed(dirty_rect, now=ts):
                        sentinel_due = True
                        sentinel_region = list(self._sentinel_region) if self._sentinel_region is not None else None
                        sentinel_since_seq = self._sentinel_last_seq
                        self._sentinel_last_ocr_monotonic = ts

        dispatch_frame_event(event)

        result: dict[str, Any] = {
            "log_ocr_ran": False,
            "log_new_lines": 0,
            "sentinel_ocr_ran": False,
            "sentinel_alerted": False,
        }

        if log_due:
            new_lines_count = self._run_live_ocr_log_step(seq=seq, since_seq=log_since_seq, region=log_region)
            result["log_ocr_ran"] = True
            result["log_new_lines"] = new_lines_count

        if sentinel_due:
            alerted = self._run_sentinel_step(
                seq=seq,
                since_seq=sentinel_since_seq,
                region=sentinel_region,
                dirty_rect=dirty_rect if isinstance(dirty_rect, list) else None,
                now=ts,
            )
            result["sentinel_ocr_ran"] = True
            result["sentinel_alerted"] = alerted

        return result

    # ------------------------------------------------------------------
    # Opt-in Consumer 1: Live Terminal Incremental OCR Log
    # ------------------------------------------------------------------

    def _prune_old_logs(self, *, keep_path: Path | None = None, now_epoch: float | None = None) -> int:
        """Remove expired (> max_age_days) and excess (> max_files) .log files in _log_dir."""
        if not self._log_dir.exists() or not self._log_dir.is_dir():
            return 0
        now_ts = time.time() if now_epoch is None else float(now_epoch)
        cutoff_ts = now_ts - self._log_max_age_days * 86400.0 if self._log_max_age_days > 0 else None
        keep_resolved = keep_path.resolve() if keep_path is not None else None

        candidates: list[tuple[float, Path]] = []
        pruned = 0
        try:
            entries = list(self._log_dir.iterdir())
        except OSError:
            return 0

        for p in entries:
            if not p.is_file() or p.suffix.lower() != ".log":
                continue
            try:
                p_resolved = p.resolve()
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if keep_resolved is not None and p_resolved == keep_resolved:
                continue
            if cutoff_ts is not None and mtime < cutoff_ts:
                try:
                    p.unlink()
                    pruned += 1
                except OSError:
                    pass
                continue
            candidates.append((mtime, p))

        # Keep at most _log_max_files total (including keep_path if present)
        max_others = max(0, self._log_max_files - (1 if keep_resolved is not None else 0))
        if len(candidates) > max_others:
            candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)
            for _, old_p in candidates[max_others:]:
                try:
                    old_p.unlink()
                    pruned += 1
                except OSError:
                    pass

        return pruned

    def start_live_ocr_log(
        self,
        *,
        region: list[int] | None,
        ttl_minutes: int = 15,
        min_interval_ms: int = 1000,
        stop_on_contains: str = "",
        stop_on_regex: str = "",
        auto_stop_on_match: bool = True,
        session_name: str = "",
        start_stream: bool = True,
    ) -> dict[str, Any]:
        ttl = max(1, min(int(ttl_minutes), 120))
        min_iv_ms = max(500, min(int(min_interval_ms), 10000))
        compiled_re = re.compile(stop_on_regex) if str(stop_on_regex or "").strip() else None

        now_mono = time.monotonic()
        expires_mono = now_mono + ttl * 60.0
        expires_utc = datetime.fromtimestamp(time.time() + ttl * 60.0, tz=timezone.utc).isoformat()
        now_dt = datetime.now(timezone.utc)
        stamp = now_dt.strftime("%Y%m%d_%H%M%S") + f"_{now_dt.microsecond // 1000:03d}"
        safe_prefix = _SAFE_NAME_RE.sub("_", str(session_name or "terminal").strip()).strip("_") or "terminal"
        session_id = f"{safe_prefix}_{stamp}"

        self._log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self._log_dir / f"{session_id}.log"
        header = f"# CUA Live OCR Log started at {_utc_now_iso()} region={region}\n"
        log_path.write_text(header, encoding="utf-8")
        pruned_count = self._prune_old_logs(keep_path=log_path)

        with self._lock:
            self._log_active = True
            self._log_session_id = session_id
            self._log_path = log_path
            self._log_region = list(region) if region is not None else None
            self._log_min_interval_sec = min_iv_ms / 1000.0
            self._log_expires_monotonic = expires_mono
            self._log_expires_utc = expires_utc
            self._log_stop_contains = str(stop_on_contains or "").strip()
            self._log_stop_regex = compiled_re
            self._log_auto_stop_on_match = bool(auto_stop_on_match)
            self._log_stop_matched = False
            self._log_matched_text = ""
            self._log_last_ocr_monotonic = 0.0
            self._log_last_seq = self._latest_frame_seq
            self._log_ocr_runs = 0
            self._log_prev_frame_lines = []
            self._log_lines_buffer.clear()
            self._log_total_lines_written = 0
            self._log_bytes_written = len(header.encode("utf-8"))
            self._log_file_capped = False
            self._log_last_pruned_files = pruned_count

        if start_stream:
            self.ensure_stream_running()

        return self.get_live_ocr_log_status()

    def _run_live_ocr_log_step(self, *, seq: int, since_seq: int, region: list[int] | None) -> int:
        try:
            # Always capture the full watched terminal region (dirty_only=False on region) so suffix-prefix overlap
            # aligns cleanly across scrolling terminal frames.
            shot = self._fetch_dirty_fn(since_seq=since_seq, region=region, full_region=True)
            if not isinstance(shot, dict) or shot.get("unchanged") or "image_base64" not in shot:
                return 0
            ocr_res = self._ocr_fn(shot)
            ocr_text = str(ocr_res.get("ocr_text", "") or "")
            curr_lines = [ln for ln in ocr_text.splitlines() if ln.strip()]
        except Exception:
            return 0

        with self._lock:
            self._log_ocr_runs += 1
            if seq > self._log_last_seq:
                self._log_last_seq = seq
            new_lines = deduplicate_terminal_lines(self._log_prev_frame_lines, curr_lines)
            if curr_lines:
                self._log_prev_frame_lines = curr_lines

            if new_lines:
                for ln in new_lines:
                    self._log_lines_buffer.append(ln)
                self._log_total_lines_written += len(new_lines)
                if self._log_path is not None and not self._log_file_capped:
                    chunk = "".join(ln + "\n" for ln in new_lines)
                    chunk_bytes = len(chunk.encode("utf-8"))
                    try:
                        if self._log_bytes_written + chunk_bytes <= self._log_max_bytes:
                            with self._log_path.open("a", encoding="utf-8") as fh:
                                fh.write(chunk)
                            self._log_bytes_written += chunk_bytes
                        else:
                            cap_note = "# [CUA] Log file size cap reached; continuing in-memory ring buffer only.\n"
                            with self._log_path.open("a", encoding="utf-8") as fh:
                                fh.write(cap_note)
                            self._log_bytes_written += len(cap_note.encode("utf-8"))
                            self._log_file_capped = True
                    except OSError:
                        pass

            # Check optional stop condition on full current text or appended text
            if not self._log_stop_matched and (self._log_stop_contains or self._log_stop_regex is not None):
                if self._log_stop_contains and self._log_stop_contains.lower() in ocr_text.lower():
                    self._log_stop_matched = True
                    self._log_matched_text = self._log_stop_contains
                    if self._log_auto_stop_on_match:
                        self._log_active = False
                elif self._log_stop_regex is not None:
                    m = self._log_stop_regex.search(ocr_text)
                    if m:
                        self._log_stop_matched = True
                        self._log_matched_text = m.group(0)
                        if self._log_auto_stop_on_match:
                            self._log_active = False

            return len(new_lines)

    def read_live_ocr_log(self, *, tail_lines: int = 120) -> dict[str, Any]:
        limit = max(1, min(int(tail_lines), 2000))
        with self._lock:
            status = self.get_live_ocr_log_status()
            tail = list(self._log_lines_buffer)[-limit:]
            status["tail_lines"] = len(tail)
            status["content"] = "\n".join(tail)
            return status

    def stop_live_ocr_log(self, *, tail_lines: int = 80) -> dict[str, Any]:
        with self._lock:
            self._log_active = False
        return self.read_live_ocr_log(tail_lines=tail_lines)

    def get_live_ocr_log_status(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        with self._lock:
            if self._log_active and self._log_expires_monotonic > 0 and now_mono >= self._log_expires_monotonic:
                self._log_active = False
            rem_sec = max(0, int(round(self._log_expires_monotonic - now_mono))) if self._log_active else 0
            return {
                "ok": True,
                "active": self._log_active,
                "session_id": self._log_session_id,
                "log_path": str(self._log_path) if self._log_path is not None else "",
                "region": list(self._log_region) if self._log_region is not None else None,
                "min_interval_ms": int(round(self._log_min_interval_sec * 1000)),
                "expires_at_utc": self._log_expires_utc if self._log_active else "",
                "remaining_sec": rem_sec,
                "ocr_runs": self._log_ocr_runs,
                "total_lines": self._log_total_lines_written,
                "bytes_written": self._log_bytes_written,
                "file_capped": self._log_file_capped,
                "pruned_old_logs": self._log_last_pruned_files,
                "stop_matched": self._log_stop_matched,
                "matched_text": self._log_matched_text,
                "sse_connected": self._sse_connected,
            }

    # ------------------------------------------------------------------
    # Opt-in Consumer 2: Background Disconnect / Anomaly Sentinel
    # ------------------------------------------------------------------

    def start_sentinel(
        self,
        *,
        ttl_minutes: int = 60,
        min_interval_ms: int = 5000,
        min_changed_blocks: int = 4,
        region: list[int] | None = None,
        extra_keywords: list[str] | None = None,
        auto_pause_on_alert: bool = True,
        start_stream: bool = True,
    ) -> dict[str, Any]:
        ttl = max(1, min(int(ttl_minutes), 480))
        min_iv_ms = max(3000, min(int(min_interval_ms), 60000))
        min_blocks = max(1, min(int(min_changed_blocks), 200))

        now_mono = time.monotonic()
        expires_mono = now_mono + ttl * 60.0
        expires_utc = datetime.fromtimestamp(time.time() + ttl * 60.0, tz=timezone.utc).isoformat()

        merged_extra: list[str] = list(SENTINEL_EXTRA_KEYWORDS)
        for kw in extra_keywords or []:
            clean = str(kw or "").strip()
            if clean and clean not in merged_extra:
                merged_extra.append(clean)

        with self._lock:
            self._sentinel_active = True
            self._sentinel_paused_on_alert = False
            self._sentinel_region = list(region) if region is not None else None
            self._sentinel_min_interval_sec = min_iv_ms / 1000.0
            self._sentinel_min_changed_blocks = min_blocks
            self._sentinel_expires_monotonic = expires_mono
            self._sentinel_expires_utc = expires_utc
            self._sentinel_extra_keywords = merged_extra
            self._sentinel_auto_pause_on_alert = bool(auto_pause_on_alert)
            self._sentinel_last_ocr_monotonic = 0.0
            self._sentinel_last_seq = self._latest_frame_seq
            self._sentinel_ocr_runs = 0
            self._sentinel_hotspot.reset()

        if start_stream:
            self.ensure_stream_running()

        return self.get_sentinel_status()

    def _run_sentinel_step(
        self,
        *,
        seq: int,
        since_seq: int,
        region: list[int] | None,
        dirty_rect: list[int] | None,
        now: float,
    ) -> bool:
        try:
            shot = self._fetch_dirty_fn(since_seq=since_seq, region=region, full_region=False)
            if not isinstance(shot, dict) or shot.get("unchanged") or "image_base64" not in shot:
                return False
            ocr_res = self._ocr_fn(shot)
            ocr_text = str(ocr_res.get("ocr_text", "") or "")
        except Exception:
            return False

        with self._lock:
            self._sentinel_ocr_runs += 1
            if seq > self._sentinel_last_seq:
                self._sentinel_last_seq = seq

            hits = detect_fail_safe_triggers(ocr_text, extra_keywords=self._sentinel_extra_keywords)
            if hits:
                alert = {
                    "utc": _utc_now_iso(),
                    "frame_seq": seq,
                    "dirty_rect": dirty_rect,
                    "matched_keywords": hits,
                    "ocr_snippet": ocr_text[:600],
                }
                self._sentinel_alerts.append(alert)
                if self._sentinel_auto_pause_on_alert:
                    self._sentinel_paused_on_alert = True
                return True

            # Benign change (e.g. Task Manager / live chart): feed hotspot anti-flap tracker
            self._sentinel_hotspot.record_benign_ocr(dirty_rect, now=now)
            return False

    def stop_sentinel(self) -> dict[str, Any]:
        with self._lock:
            self._sentinel_active = False
            self._sentinel_paused_on_alert = False
        return self.get_sentinel_status()

    def ack_sentinel_alerts(self, *, resume: bool = False) -> dict[str, Any]:
        with self._lock:
            cleared = len(self._sentinel_alerts)
            self._sentinel_alerts.clear()
            if resume and self._sentinel_active:
                self._sentinel_paused_on_alert = False
        st = self.get_sentinel_status()
        st["cleared_alerts"] = cleared
        return st

    def get_sentinel_status(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        with self._lock:
            if self._sentinel_active and self._sentinel_expires_monotonic > 0 and now_mono >= self._sentinel_expires_monotonic:
                self._sentinel_active = False
            rem_sec = max(0, int(round(self._sentinel_expires_monotonic - now_mono))) if self._sentinel_active else 0
            return {
                "ok": True,
                "active": self._sentinel_active,
                "paused_on_alert": self._sentinel_paused_on_alert,
                "region": list(self._sentinel_region) if self._sentinel_region is not None else None,
                "min_interval_ms": int(round(self._sentinel_min_interval_sec * 1000)),
                "min_changed_blocks": self._sentinel_min_changed_blocks,
                "expires_at_utc": self._sentinel_expires_utc if self._sentinel_active else "",
                "remaining_sec": rem_sec,
                "ocr_runs": self._sentinel_ocr_runs,
                "suppressed_hotspot_events": self._sentinel_hotspot.suppressed_events,
                "active_hotspot_backoffs": self._sentinel_hotspot.active_hotspots_count(now=now_mono),
                "alert_count": len(self._sentinel_alerts),
                "alerts": list(self._sentinel_alerts),
                "sse_connected": self._sse_connected,
            }

    def get_summary_for_status(self) -> dict[str, Any]:
        """Compact summary embedded into vm_status() so the main Agent sees sentinel alerts immediately."""
        with self._lock:
            log_st = self.get_live_ocr_log_status()
            sen_st = self.get_sentinel_status()
            return {
                "sse_running": self._sse_running,
                "sse_connected": self._sse_connected,
                "sse_events_received": self._sse_events_received,
                "latest_frame_seq": self._latest_frame_seq,
                "last_event_utc": self._last_event_utc,
                "sse_last_error": self._sse_last_error if not self._sse_connected else "",
                "live_ocr_log": {
                    "active": log_st["active"],
                    "session_id": log_st["session_id"],
                    "total_lines": log_st["total_lines"],
                    "ocr_runs": log_st["ocr_runs"],
                    "stop_matched": log_st["stop_matched"],
                },
                "sentinel": {
                    "active": sen_st["active"],
                    "paused_on_alert": sen_st["paused_on_alert"],
                    "ocr_runs": sen_st["ocr_runs"],
                    "suppressed_hotspot_events": sen_st["suppressed_hotspot_events"],
                    "alert_count": sen_st["alert_count"],
                    "alerts": sen_st["alerts"][-5:],
                },
            }
