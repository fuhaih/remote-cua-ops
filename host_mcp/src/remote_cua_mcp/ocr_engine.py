"""Host-side offline OCR engine (RapidOCR ONNX) with terminal dark-theme enhancement and screen coordinate mapping."""

from __future__ import annotations

import base64
import contextlib
import io
import logging
import re
import sys
import threading
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageOps, ImageStat

OcrCallable = Callable[[np.ndarray], Any]

_ENGINE_LOCK = threading.Lock()
_ENGINE_INSTANCE: OcrCallable | None = None


def _get_default_engine() -> OcrCallable:
    """Lazy-initialize RapidOCR ONNX singleton on first OCR request (zero MCP startup overhead)."""
    global _ENGINE_INSTANCE
    if _ENGINE_INSTANCE is not None:
        return _ENGINE_INSTANCE

    with _ENGINE_LOCK:
        if _ENGINE_INSTANCE is not None:
            return _ENGINE_INSTANCE
        with contextlib.redirect_stdout(sys.stderr):
            try:
                from rapidocr import RapidOCR  # type: ignore[import-untyped]

                _ENGINE_INSTANCE = RapidOCR()
            except ImportError:
                from rapidocr_onnxruntime import RapidOCR as LegacyRapidOCR  # type: ignore[import-untyped]

                _ENGINE_INSTANCE = LegacyRapidOCR()
            for logger_name in ("RapidOCR", "rapidocr"):
                lg = logging.getLogger(logger_name)
                lg.setLevel(logging.WARNING)
                for h in lg.handlers:
                    if isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stdout:
                        h.stream = sys.stderr
        return _ENGINE_INSTANCE


def _parse_raw_ocr_output(raw_out: Any) -> list[tuple[list[list[float]], str, float]]:
    """Normalize output across rapidocr v2/v3 (RapidOCROutput) and rapidocr_onnxruntime."""
    if raw_out is None:
        return []

    # rapidocr >= 2.0/3.0 dataclass: .boxes, .txts, .scores
    if hasattr(raw_out, "txts") and hasattr(raw_out, "boxes"):
        txts = getattr(raw_out, "txts", None)
        boxes = getattr(raw_out, "boxes", None)
        scores = getattr(raw_out, "scores", None)
        if not txts or boxes is None:
            return []
        parsed: list[tuple[list[list[float]], str, float]] = []
        for idx, txt in enumerate(txts):
            text_str = str(txt)
            if not text_str.strip():
                continue
            box_arr = boxes[idx]
            pts = [[float(pt[0]), float(pt[1])] for pt in box_arr]
            sc = float(scores[idx]) if scores is not None and idx < len(scores) else 1.0
            parsed.append((pts, text_str, sc))
        return parsed

    # rapidocr_onnxruntime tuple: (items, elapse)
    items = raw_out[0] if isinstance(raw_out, tuple) and len(raw_out) >= 1 else raw_out
    if not items or not isinstance(items, list):
        return []

    legacy_parsed: list[tuple[list[list[float]], str, float]] = []
    for entry in items:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        raw_box, raw_txt = entry[0], entry[1]
        raw_score = entry[2] if len(entry) >= 3 else 1.0
        text_str = str(raw_txt)
        if not text_str.strip():
            continue
        pts = [[float(pt[0]), float(pt[1])] for pt in raw_box]
        legacy_parsed.append((pts, text_str, float(raw_score)))
    return legacy_parsed


def _prepare_image_variants(pil_img: Image.Image) -> list[tuple[np.ndarray, float]]:
    """Prepare primary (and optional fallback) numpy RGB arrays plus upscale factor."""
    rgb = pil_img.convert("RGB")
    w, h = rgb.size

    up_scale = 2.0 if (h < 720 or w < 960) else 1.0
    if up_scale > 1.0:
        work = rgb.resize((max(1, int(round(w * up_scale))), max(1, int(round(h * up_scale)))), Image.Resampling.BICUBIC)
    else:
        work = rgb

    gray = work.convert("L")
    mean_luma = float(ImageStat.Stat(gray).mean[0])

    variants: list[tuple[np.ndarray, float]] = []
    if mean_luma < 68.0:
        # Dark terminal / dark UI: invert to dark-on-light + autocontrast first, keep original as fallback
        inverted = ImageOps.autocontrast(ImageOps.invert(gray), cutoff=1).convert("RGB")
        variants.append((np.asarray(inverted), up_scale))
        variants.append((np.asarray(work), up_scale))
    else:
        variants.append((np.asarray(work), up_scale))
    return variants


def recognize_screenshot_data(
    shot: dict[str, Any],
    *,
    engine: OcrCallable | None = None,
) -> dict[str, Any]:
    """Run offline OCR on a Worker screenshot payload and map bounding boxes to real screen coordinates."""
    b64 = shot.get("image_base64")
    if not b64 or not isinstance(b64, str):
        return {"ocr_available": True, "ocr_text": "", "ocr_lines": []}

    img_bytes = base64.b64decode(b64)
    return recognize_image_bytes(
        img_bytes,
        screen_width=int(shot.get("screen_width", 0) or 0),
        screen_height=int(shot.get("screen_height", 0) or 0),
        region=shot.get("region"),
        engine=engine,
    )


def recognize_image_bytes(
    image_bytes: bytes,
    *,
    screen_width: int = 0,
    screen_height: int = 0,
    region: list[int] | None = None,
    engine: OcrCallable | None = None,
) -> dict[str, Any]:
    """Recognize text and real screen coordinates from raw JPEG/PNG bytes."""
    with Image.open(io.BytesIO(image_bytes)) as raw_pil:
        pil_img = raw_pil.convert("RGB")

    pil_w, pil_h = pil_img.size
    if region and len(region) == 4:
        rx, ry, rw, rh = (int(v) for v in region)
    else:
        rx, ry = 0, 0
        rw = screen_width if screen_width > 0 else pil_w
        rh = screen_height if screen_height > 0 else pil_h

    scale_x = float(rw) / max(1.0, float(pil_w))
    scale_y = float(rh) / max(1.0, float(pil_h))

    ocr_fn = engine or _get_default_engine()
    raw_items: list[tuple[list[list[float]], str, float]] = []
    used_upscale = 1.0

    for arr, up_scale in _prepare_image_variants(pil_img):
        used_upscale = up_scale
        with contextlib.redirect_stdout(sys.stderr):
            raw_res = ocr_fn(arr)
        candidate = _parse_raw_ocr_output(raw_res)
        if len(candidate) > len(raw_items):
            raw_items = candidate
        # If primary pass already produced confident detections, skip fallback pass
        if raw_items and (sum(item[2] for item in raw_items) / len(raw_items)) >= 0.72:
            break

    lines: list[dict[str, Any]] = []
    for pts, text, score in raw_items:
        xs = [p[0] / used_upscale for p in pts]
        ys = [p[1] / used_upscale for p in pts]
        ix_min, ix_max = min(xs), max(xs)
        iy_min, iy_max = min(ys), max(ys)

        sx = int(round(rx + ix_min * scale_x))
        sy = int(round(ry + iy_min * scale_y))
        sw = max(1, int(round((ix_max - ix_min) * scale_x)))
        sh = max(1, int(round((iy_max - iy_min) * scale_y)))
        cx = int(round(rx + ((ix_min + ix_max) / 2.0) * scale_x))
        cy = int(round(ry + ((iy_min + iy_max) / 2.0) * scale_y))

        lines.append(
            {
                "text": text,
                "score": round(float(score), 4),
                "rect": [sx, sy, sw, sh],
                "center": [cx, cy],
            }
        )

    # Sort top-to-bottom (grouping lines within ~10px vertical band), then left-to-right
    lines.sort(key=lambda item: (item["rect"][1] // 12, item["rect"][0]))
    full_text = "\n".join(item["text"] for item in lines)

    return {
        "ocr_available": True,
        "ocr_text": full_text,
        "ocr_lines": lines,
    }


def match_wait_condition(
    ocr_data: dict[str, Any],
    *,
    contains: str = "",
    regex: str = "",
    case_sensitive: bool = False,
) -> tuple[bool, str]:
    """Check whether OCR output satisfies a wait_text substring or regex condition."""
    full_text = str(ocr_data.get("ocr_text", ""))
    if not full_text:
        return False, ""

    if contains:
        if case_sensitive:
            idx = full_text.find(contains)
        else:
            idx = full_text.lower().find(contains.lower())
        if idx >= 0:
            return True, full_text[idx : idx + len(contains)]

    if regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        m = re.search(regex, full_text, flags | re.MULTILINE)
        if m:
            return True, m.group(0)

    return False, ""


def locate_text_target(
    ocr_data: dict[str, Any],
    *,
    text: str = "",
    contains: str = "",
    regex: str = "",
    index: int = 0,
    case_sensitive: bool = False,
) -> dict[str, Any] | None:
    """Locate the N-th matching text target and return its real screen click coordinates.

    When a substring matches inside a multi-word OCR line, horizontally interpolates the click X
    coordinate so merged toolbar labels (e.g. '上传 下载 剪贴板') still click the right word.
    """
    lines: list[dict[str, Any]] = list(ocr_data.get("ocr_lines") or [])
    if not lines:
        return None

    candidates: list[dict[str, Any]] = []

    def _norm(s: str) -> str:
        return s if case_sensitive else s.lower()

    # Pass 1: exact line match when `text` is given
    if text:
        target_norm = _norm(text.strip())
        for ln in lines:
            raw_ln = str(ln["text"]).strip()
            if _norm(raw_ln) == target_norm:
                candidates.append(
                    {
                        "matched_text": raw_ln,
                        "line_text": raw_ln,
                        "x": int(ln["center"][0]),
                        "y": int(ln["center"][1]),
                        "rect": list(ln["rect"]),
                        "exact": True,
                    }
                )

    # Pass 2: substring match (either explicit `contains`, or fallback when `text` is part of a merged line)
    sub_query = contains.strip() if contains else (text.strip() if (text and not candidates) else "")
    if sub_query:
        sub_norm = _norm(sub_query)
        for ln in lines:
            raw_ln = str(ln["text"])
            hay = _norm(raw_ln)
            pos = hay.find(sub_norm)
            if pos < 0:
                continue
            sx, sy, sw, sh = (int(v) for v in ln["rect"])
            total_len = max(1, len(raw_ln))
            rel_center = (pos + len(sub_query) / 2.0) / float(total_len)
            est_x = int(round(sx + sw * rel_center))
            est_y = int(round(sy + sh / 2.0))
            candidates.append(
                {
                    "matched_text": raw_ln[pos : pos + len(sub_query)],
                    "line_text": raw_ln,
                    "x": est_x,
                    "y": est_y,
                    "rect": [sx, sy, sw, sh],
                    "exact": len(raw_ln.strip()) == len(sub_query),
                }
            )

    # Pass 3: regex match
    if regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        for ln in lines:
            raw_ln = str(ln["text"])
            m = re.search(regex, raw_ln, flags)
            if not m:
                continue
            sx, sy, sw, sh = (int(v) for v in ln["rect"])
            total_len = max(1, len(raw_ln))
            rel_center = ((m.start() + m.end()) / 2.0) / float(total_len)
            est_x = int(round(sx + sw * rel_center))
            est_y = int(round(sy + sh / 2.0))
            candidates.append(
                {
                    "matched_text": m.group(0),
                    "line_text": raw_ln,
                    "x": est_x,
                    "y": est_y,
                    "rect": [sx, sy, sw, sh],
                    "exact": (m.start() == 0 and m.end() == len(raw_ln)),
                }
            )

    idx = max(0, int(index))
    if idx >= len(candidates):
        return None
    return candidates[idx]
