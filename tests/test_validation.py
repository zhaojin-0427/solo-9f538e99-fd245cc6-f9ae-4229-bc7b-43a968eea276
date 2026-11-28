from __future__ import annotations

import io
import json

import pytest
from PIL import Image

from app.validation import ValidationError, validate_image, validate_mask, validate_words


def png(mode="RGB", size=(100, 50)):
    buf = io.BytesIO()
    Image.new(mode, size).save(buf, format="PNG")
    return buf.getvalue()


def test_accepts_rgb_png_within_limit():
    img, w, h = validate_image(png(), 4096)
    assert (w, h) == (100, 50)
    img.close()


def test_rejects_non_png():
    buf = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buf, format="JPEG")
    with pytest.raises(ValidationError, match="PNG"):
        validate_image(buf.getvalue(), 4096)


def test_rejects_non_rgb_mode():
    with pytest.raises(ValidationError, match="RGB"):
        validate_image(png(mode="RGBA"), 4096)


def test_rejects_oversized_side():
    with pytest.raises(ValidationError, match="4096"):
        validate_image(png(size=(4097, 10)), 4096)


def test_rejects_garbage_bytes():
    with pytest.raises(ValidationError):
        validate_image(b"not-an-image", 4096)


def test_words_happy_path():
    raw = json.dumps(
        {"words": [{"text": "hi", "box": {"x": 0, "y": 0, "w": 5, "h": 5}}]}
    ).encode()
    words = validate_words(raw, 100, 100, 100)
    assert words[0]["text"] == "hi"


def test_words_reject_out_of_bounds_box():
    raw = json.dumps(
        {"words": [{"text": "hi", "box": {"x": 90, "y": 0, "w": 20, "h": 5}}]}
    ).encode()
    with pytest.raises(ValidationError, match="outside"):
        validate_words(raw, 100, 100, 100)


def test_words_reject_zero_size_and_bad_types():
    with pytest.raises(ValidationError, match="positive"):
        validate_words(
            json.dumps({"words": [{"text": "x", "box": {"x": 1, "y": 1, "w": 0, "h": 5}}]}).encode(),
            100, 100, 100,
        )
    with pytest.raises(ValidationError, match="integer"):
        validate_words(
            json.dumps({"words": [{"text": "x", "box": {"x": "1", "y": 1, "w": 1, "h": 5}}]}).encode(),
            100, 100, 100,
        )
    with pytest.raises(ValidationError, match="empty 'text'"):
        validate_words(
            json.dumps({"words": [{"text": "  ", "box": {"x": 1, "y": 1, "w": 1, "h": 5}}]}).encode(),
            100, 100, 100,
        )


def test_words_reject_bad_json_and_shape():
    with pytest.raises(ValidationError, match="invalid JSON"):
        validate_words(b"{nope", 100, 100, 100)
    with pytest.raises(ValidationError, match="'words'"):
        validate_words(b"{}", 100, 100, 100)


def test_mask_validation_bounds():
    ok = validate_mask({"x": 1, "y": 2, "w": 3, "h": 4}, 100, 100, 10, 0)
    assert ok == {"x": 1, "y": 2, "w": 3, "h": 4}
    with pytest.raises(ValidationError, match="outside"):
        validate_mask({"x": 99, "y": 0, "w": 5, "h": 5}, 100, 100, 10, 0)
    with pytest.raises(ValidationError, match="limit"):
        validate_mask({"x": 0, "y": 0, "w": 1, "h": 1}, 100, 100, 1, 1)
