"""Unit tests for image budget (WebP, Pillow fallback, 2 MiB cap) and SoM coordinate scaling."""

from __future__ import annotations

import io
import sys

import numpy as np
from PIL import Image

from autopilot.intent import vision_plugin as vp
from autopilot.intent.context_budget import (
    HARD_MAX_IMAGE_BYTES,
    compress_screenshot,
    precrop_screenshot,
    scale_element_bounds,
    shift_element_bounds,
)
from autopilot.intent.som import annotate_som_screenshot, build_som_index


def _make_synthetic_png(width: int, height: int, *, seed: int = 42) -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 256, (height, width, 3), dtype=np.uint8)
    img = Image.fromarray(arr)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_precrop_and_scale_bounds_fit_resized_image_for_som():
    raw = _make_synthetic_png(1080, 2400, seed=1)
    # Two elements spanning ~700x900 (< 70% of 1080x2400) so precrop both crops AND downscales
    elements = [
        {
            "tag": "button",
            "text": "登录",
            "locator": "id::btn_login",
            "clickable": True,
            "bounds": [120, 400, 300, 120],
            "rect": [120, 400, 300, 120],
        },
        {
            "tag": "button",
            "text": "注册",
            "locator": "id::btn_register",
            "clickable": True,
            "bounds": [500, 1100, 320, 140],
            "rect": [500, 1100, 320, 140],
        },
    ]

    cropped_png, mime, meta = precrop_screenshot(raw, elements, max_side=384)
    assert mime == "image/png"
    assert meta["cropped"] is True
    assert isinstance(meta.get("box"), list) and len(meta["box"]) == 4
    sx, sy = meta["scale_xy"]
    assert 0.0 < sx < 1.0
    assert 0.0 < sy < 1.0

    dst_w, dst_h = meta["dst_wh"]
    assert max(dst_w, dst_h) <= 384

    box = meta["box"]
    shifted = shift_element_bounds(elements, (box[0], box[1], box[2], box[3]))
    scaled = scale_element_bounds(shifted, sx, sy)

    som_index = build_som_index(scaled, screen_size=(dst_w, dst_h))
    assert list(som_index.keys()) == [1, 2]
    for entry in som_index.values():
        x, y, w, h = entry["bounds"]
        assert 0 <= x < dst_w
        assert 0 <= y < dst_h
        assert x + w <= dst_w + 1
        assert y + h <= dst_h + 1

    annotated = annotate_som_screenshot(cropped_png, som_index)
    assert annotated.startswith(b"\x89PNG\r\n\x1a\n")
    assert annotated != cropped_png
    with Image.open(io.BytesIO(annotated)) as out_img:
        assert out_img.size == (dst_w, dst_h)


def test_build_vision_payload_scales_som_bounds_on_large_screenshot(monkeypatch):
    raw = _make_synthetic_png(1080, 2400, seed=2)
    monkeypatch.setenv("AUTOPILOT_VISION_SCREENSHOT", "1")
    monkeypatch.setenv("AUTOPILOT_VISION_DOM", "1")
    monkeypatch.setenv("AUTOPILOT_VISION_IMAGE_MODE", "force")
    monkeypatch.setenv("AUTOPILOT_VISION_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("AUTOPILOT_VISION_MODEL", "gpt-4o-mini")
    monkeypatch.delenv("AUTOPILOT_VISION_IMAGE_FORMAT", raising=False)

    monkeypatch.setattr(
        vp,
        "collect_ui_elements",
        lambda ctx, platform="android": [
            {
                "tag": "Button",
                "text": "提交订单",
                "locator": "id::submit_order",
                "clickable": True,
                "bounds": [200, 1800, 680, 140],
            }
        ],
    )

    parts, meta = vp.build_vision_payload(
        action="click",
        target="提交订单",
        value="",
        platform="android",
        ctx=object(),
        png=raw,
    )
    assert meta["screenshot"] is True
    assert meta["som"] is True
    assert meta["som_count"] == 1
    assert meta["image_mime"] == "image/webp"

    dst_w, dst_h = meta["image_crop"]["dst_wh"]
    entry = meta["som_index"][1]
    x, y, w, h = entry["bounds"]
    assert 0 <= x < dst_w
    assert 0 <= y < dst_h
    assert x + w <= dst_w + 1
    assert y + h <= dst_h + 1

    # Base64 must stay strictly isolated to the image_url channel
    text_parts = [p["text"] for p in parts if p.get("type") == "text"]
    assert text_parts
    for txt in text_parts:
        assert "data:image/" not in txt
        assert ";base64," not in txt
    img_parts = [p for p in parts if p.get("type") == "image_url"]
    assert len(img_parts) == 1
    assert img_parts[0]["image_url"]["url"].startswith("data:image/webp;base64,")


def test_compress_screenshot_webp_shrinks_significantly():
    raw = _make_synthetic_png(900, 1400, seed=3)
    out, mime = compress_screenshot(
        raw,
        target_short_side=480,
        max_kb=150,
        quality=80,
        preferred_format="webp",
    )
    assert mime == "image/webp"
    assert len(out) < len(raw) * 0.25
    assert len(out) <= 150 * 1024


def test_pillow_fallback_when_cv2_unavailable(monkeypatch):
    raw = _make_synthetic_png(1080, 1920, seed=4)
    monkeypatch.setitem(sys.modules, "cv2", None)

    els = [{"tag": "button", "text": "确定", "clickable": True, "bounds": [100, 200, 600, 500]}]
    cropped, crop_mime, meta = precrop_screenshot(raw, els, max_side=384)
    assert crop_mime == "image/png"
    assert meta["backend"] == "pillow"
    assert meta["cropped"] is True
    assert max(meta["dst_wh"]) <= 384
    assert 0.0 < meta["scale_xy"][0] < 1.0
    assert 0.0 < meta["scale_xy"][1] < 1.0
    assert len(cropped) < len(raw)

    webp_bytes, webp_mime = compress_screenshot(
        cropped,
        target_short_side=384,
        max_kb=120,
        preferred_format="webp",
    )
    assert webp_mime == "image/webp"
    assert len(webp_bytes) <= 120 * 1024

    jpg_bytes, jpg_mime = compress_screenshot(
        cropped,
        target_short_side=384,
        max_kb=120,
        preferred_format="jpeg",
    )
    assert jpg_mime == "image/jpeg"
    assert len(jpg_bytes) <= 120 * 1024


def test_compress_screenshot_enforces_hard_2mib_cap():
    # Large high-entropy noisy image: PNG is multi-megabyte; request max_kb=5000 (> 2 MiB)
    raw = _make_synthetic_png(2400, 2400, seed=5)
    assert len(raw) > HARD_MAX_IMAGE_BYTES

    out, mime = compress_screenshot(
        raw,
        target_short_side=2400,
        max_kb=5000,
        quality=95,
        preferred_format="webp",
    )
    assert mime in ("image/webp", "image/jpeg")
    assert len(out) <= HARD_MAX_IMAGE_BYTES
