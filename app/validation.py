"""Validation for librarian uploads (RGB PNG + word-box JSON)."""
from __future__ import annotations

import io
import json
from typing import Any

from PIL import Image, UnidentifiedImageError


class ValidationError(ValueError):
    """Raised when an uploaded artefact does not meet the contract."""


def validate_image(
    data: bytes, max_dimension: int
) -> tuple[Image.Image, int, int]:
    """Validate that ``data`` is an RGB PNG no larger than ``max_dimension``.

    Returns the decoded image (caller closes it) together with width/height.
    Re-encoding never happens: the original bytes are what gets stored, so the
    page shown to the librarian is byte-identical to the upload.
    """
    if not data:
        raise ValidationError("empty image upload")
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except (UnidentifiedImageError, OSError) as exc:
        raise ValidationError(f"not a readable image: {exc}") from exc

    if img.format != "PNG":
        img.close()
        raise ValidationError(f"only PNG images are accepted (got {img.format})")
    if img.mode != "RGB":
        img.close()
        raise ValidationError(f"only RGB images are accepted (got mode {img.mode})")

    width, height = img.size
    if width <= 0 or height <= 0:
        img.close()
        raise ValidationError("image has a non-positive dimension")
    if width > max_dimension or height > max_dimension:
        img.close()
        raise ValidationError(
            f"image {width}x{height} exceeds the {max_dimension}px side limit"
        )
    return img, width, height


def _is_int(value: Any) -> bool:
    # bool is a subclass of int — reject it explicitly.
    return isinstance(value, int) and not isinstance(value, bool)


def validate_words(
    raw: bytes, width: int, height: int, max_words: int
) -> list[dict[str, Any]]:
    """Validate the OCR JSON payload.

    Expected shape::

        {"words": [
            {"text": "hello", "box": {"x": 1, "y": 2, "w": 30, "h": 12}}, ...
        ]}

    Every box must be a non-empty, in-bounds pixel rectangle.
    """
    if not raw:
        raise ValidationError("empty JSON upload")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"invalid JSON: {exc}") from exc

    if not isinstance(payload, dict) or "words" not in payload:
        raise ValidationError("JSON must be an object with a 'words' array")
    entries = payload["words"]
    if not isinstance(entries, list):
        raise ValidationError("'words' must be an array")
    if len(entries) > max_words:
        raise ValidationError(
            f"too many words ({len(entries)} > {max_words}); split the page"
        )

    words: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValidationError(f"word #{index} is not an object")
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValidationError(f"word #{index} has an empty 'text'")
        box = entry.get("box")
        if not isinstance(box, dict):
            raise ValidationError(f"word #{index} has no 'box' object")
        coords = {}
        for key in ("x", "y", "w", "h"):
            value = box.get(key)
            if not _is_int(value):
                raise ValidationError(
                    f"word #{index} box.{key} must be an integer"
                )
            coords[key] = value
        if coords["w"] <= 0 or coords["h"] <= 0:
            raise ValidationError(f"word #{index} box must have positive size")
        if (
            coords["x"] < 0
            or coords["y"] < 0
            or coords["x"] + coords["w"] > width
            or coords["y"] + coords["h"] > height
        ):
            raise ValidationError(
                f"word #{index} box {coords} is outside the {width}x{height} image"
            )
        words.append(
            {
                "text": text.strip(),
                "x": coords["x"],
                "y": coords["y"],
                "w": coords["w"],
                "h": coords["h"],
            }
        )
    return words


def validate_mask(
    payload: Any, width: int, height: int, max_masks: int, existing_count: int
) -> dict[str, int]:
    """Validate a librarian-drawn mask rectangle against page dimensions."""
    if existing_count >= max_masks:
        raise ValidationError(f"mask limit ({max_masks}) reached for this page")
    if not isinstance(payload, dict):
        raise ValidationError("mask must be a JSON object")
    box = {}
    for key in ("x", "y", "w", "h"):
        value = payload.get(key)
        if not _is_int(value):
            raise ValidationError(f"mask.{key} must be an integer")
        box[key] = value
    if box["w"] <= 0 or box["h"] <= 0:
        raise ValidationError("mask must have positive width and height")
    if (
        box["x"] < 0
        or box["y"] < 0
        or box["x"] + box["w"] > width
        or box["y"] + box["h"] > height
    ):
        raise ValidationError(
            f"mask {box} is outside the {width}x{height} image"
        )
    return box
