"""Unit tests for host-side offline OCR engine, coordinate mapping, and stdio hygiene."""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from remote_cua_mcp.ocr_engine import (
    configure_ocr,
    get_ocr_runtime_info,
    locate_text_target,
    match_wait_condition,
    recognize_image_bytes,
    recognize_screenshot_data,
    resolve_ocr_device,
)


def _make_png_bytes(width: int, height: int, bg: tuple[int, int, int], lines: list[tuple[tuple[int, int], str, tuple[int, int, int]]]) -> bytes:
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    for xy, text, color in lines:
        draw.text(xy, text, fill=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_real_rapidocr_dark_terminal_and_stdout_clean(capsys: pytest.CaptureFixture[str]) -> None:
    png_bytes = _make_png_bytes(
        640,
        150,
        (10, 12, 16),
        [
            ((24, 22), "Upload Download Clipboard", (190, 225, 255)),
            ((24, 82), "[CUA_DONE] exit_code=0 rows=42", (120, 245, 140)),
        ],
    )
    res = recognize_image_bytes(
        png_bytes,
        screen_width=1600,
        screen_height=900,
        region=[300, 120, 640, 150],
    )
    # RapidOCR must NEVER leak logs to stdout (which carries MCP stdio JSON-RPC)
    captured = capsys.readouterr()
    assert captured.out == ""

    assert res["ocr_available"] is True
    assert "[CUA_DONE]" in res["ocr_text"]
    assert "exit_code=0" in res["ocr_text"]

    ok, matched = match_wait_condition(res, contains="[cua_done]")
    assert ok is True
    assert matched == "[CUA_DONE]"

    ok_re, matched_re = match_wait_condition(res, regex=r"rows=\d+")
    assert ok_re is True
    assert matched_re == "rows=42"

    # Merged toolbar line should horizontally interpolate 'Download' near center of line within region x>=300
    dl_hit = locate_text_target(res, text="Download")
    assert dl_hit is not None
    assert 340 <= dl_hit["x"] <= 480
    assert 130 <= dl_hit["y"] <= 170


def test_coordinate_mapping_with_downscaled_screenshot_and_region() -> None:
    # Simulate a region [500, 200, 800, 400] that was downscaled by max_width=400 -> image is 400x200
    # _prepare_image_variants will upscale 400x200 by 2.0 -> 800x400 before calling fake_engine
    png_bytes = _make_png_bytes(400, 200, (250, 250, 250), [])
    b64 = base64.b64encode(png_bytes).decode("ascii")

    @dataclass
    class FakeRapidOutput:
        boxes: Any
        txts: tuple[str, ...]
        scores: tuple[float, ...]

    def fake_engine(arr: np.ndarray) -> FakeRapidOutput:
        # Image fed to engine is upscaled 2x (800x400).
        # Put a button at [200..360, 100..160] in 800x400 space -> [100..180, 50..80] in 400x200 image space
        # -> multiplied by scale (800/400 = 2.0) + region offset (500, 200) -> real screen [700, 300, 160, 60], center (780, 330)
        assert arr.shape[1] == 800 and arr.shape[0] == 400
        box = [[[200, 100], [360, 100], [360, 160], [200, 160]]]
        return FakeRapidOutput(boxes=box, txts=("确认上传",), scores=(0.99,))

    shot = {
        "image_base64": b64,
        "mime_type": "image/png",
        "screen_width": 1920,
        "screen_height": 1080,
        "image_width": 400,
        "image_height": 200,
        "region": [500, 200, 800, 400],
    }
    res = recognize_screenshot_data(shot, engine=fake_engine)
    assert res["ocr_text"] == "确认上传"
    assert len(res["ocr_lines"]) == 1
    ln = res["ocr_lines"][0]
    assert ln["rect"] == [700, 300, 160, 60]
    assert ln["center"] == [780, 330]

    hit = locate_text_target(res, text="确认上传")
    assert hit is not None
    assert hit["x"] == 780
    assert hit["y"] == 330
    assert hit["exact"] is True


def test_legacy_tuple_ocr_format_compatibility() -> None:
    png_bytes = _make_png_bytes(1000, 800, (240, 240, 240), [])

    def legacy_engine(arr: np.ndarray) -> tuple[list[Any], float]:
        items = [
            [[[100, 50], [200, 50], [200, 90], [100, 90]], "LineB", 0.91],
            [[[10, 50], [80, 50], [80, 90], [10, 90]], "LineA", 0.95],
        ]
        return items, 0.012

    res = recognize_image_bytes(png_bytes, screen_width=1000, screen_height=800, engine=legacy_engine)
    # Same vertical band -> sorted left-to-right
    assert res["ocr_text"] == "LineA\nLineB"


def test_resolve_ocr_device_preferences_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REMOTE_CUA_OCR_DEVICE", raising=False)
    assert resolve_ocr_device("auto", ["CUDAExecutionProvider", "CPUExecutionProvider"]) == "cuda"
    assert resolve_ocr_device("auto", ["CPUExecutionProvider"]) == "cpu"
    assert resolve_ocr_device("cuda", ["CPUExecutionProvider"]) == "cpu"
    assert resolve_ocr_device("cpu", ["DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider"]) == "cpu"

    monkeypatch.setattr("platform.system", lambda: "Windows")
    assert resolve_ocr_device("auto", ["DmlExecutionProvider", "CPUExecutionProvider"]) == "dml"
    assert resolve_ocr_device("dml", ["DmlExecutionProvider", "CPUExecutionProvider"]) == "dml"
    assert resolve_ocr_device("dml", ["CPUExecutionProvider"]) == "cpu"

    monkeypatch.setenv("REMOTE_CUA_OCR_DEVICE", "cpu")
    assert resolve_ocr_device(None, ["DmlExecutionProvider", "CPUExecutionProvider"]) == "cpu"


def test_configure_ocr_validation_and_runtime_info() -> None:
    with pytest.raises(ValueError, match="Unsupported ocr_device"):
        configure_ocr(device="tpu")
    with pytest.raises(ValueError, match="Unsupported ocr_model_size"):
        configure_ocr(model_size="giant")

    cfg = configure_ocr(device="auto", device_id=0, model_size="small", reset_engine=False)
    assert cfg == {"device": "auto", "device_id": 0, "model_size": "small"}
    info = get_ocr_runtime_info()
    assert info["configured_device"] == "auto"
    assert isinstance(info["available_providers"], list)
    if "DmlExecutionProvider" in info["available_providers"]:
        assert info["resolved_device"] == "dml"
        assert info["active_provider"] == "DmlExecutionProvider"
