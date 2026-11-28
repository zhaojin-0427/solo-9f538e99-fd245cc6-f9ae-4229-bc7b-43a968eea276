"""Generate a sample RGB PNG + word-box JSON for manual try-outs.

Usage: python scripts/make_sample.py [output_dir]
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw


def main(out_dir: str) -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    width, height = 640, 400
    img = Image.new("RGB", (width, height), (245, 240, 228))
    draw = ImageDraw.Draw(img)

    words = [
        ("2nd", 40, 40), ("March", 100, 40), ("1887", 190, 40),
        ("Dear", 40, 100), ("Holmes", 110, 100),
        ("My", 40, 160), ("address", 90, 160), ("is", 190, 160),
        ("221B", 230, 160), ("Baker", 300, 160), ("Street", 380, 160),
        ("London", 470, 160),
        ("Yours", 40, 240), ("truly", 120, 240), ("Watson", 200, 240),
    ]
    entries = []
    for text, x, y in words:
        draw.text((x, y), text, fill=(30, 30, 30))
        bbox = draw.textbbox((x, y), text)
        entries.append({
            "text": text,
            "box": {
                "x": bbox[0], "y": bbox[1],
                "w": bbox[2] - bbox[0], "h": bbox[3] - bbox[1],
            },
        })

    png_path = out / "letter-1.png"
    json_path = out / "letter-1.json"
    img.save(png_path, format="PNG")
    json_path.write_text(
        json.dumps({"words": entries}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"wrote {png_path} ({width}x{height}, RGB)")
    print(f"wrote {json_path} ({len(entries)} words)")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "/tmp/sample"
    main(target)
