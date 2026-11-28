"""Redacted-image rendering pipeline and its background worker.

The renderer owns the only image files on disk:

* ``DATA_DIR/redacted/<page_id>.png`` — the single persistent redacted image,
  replaced atomically per generation;
* ``DATA_DIR/tmp/...`` — temporary files that are always cleaned up, even on
  failure, so a broken render never leaves a half-written image behind.

Failure isolation is structural: an exception while rendering one page only
marks *that* page ``failed`` (it stays un-served) while the worker moves on to
the next queued page.
"""
from __future__ import annotations

import io
import logging
import os
import tempfile
import threading
from pathlib import Path

from PIL import Image

from . import storage as store

log = logging.getLogger(__name__)


def rectangles_intersect(a: dict, b: dict) -> bool:
    """True when rectangle ``a`` covers any pixel of rectangle ``b``.

    Boxes are pixel rectangles, so merely sharing a boundary line (no pixel
    in common) does not count; the mask must press onto an actual pixel of
    the word box, at which point the whole word gets hidden.
    """
    return not (
        a["x"] + a["w"] <= b["x"]
        or b["x"] + b["w"] <= a["x"]
        or a["y"] + a["h"] <= b["y"]
        or b["y"] + b["h"] <= a["y"]
    )


class Renderer:
    def __init__(
        self,
        storage: store.Storage,
        redacted_dir: Path,
        tmp_dir: Path,
        force_fail: bool = False,
    ):
        self.storage = storage
        self.redacted_dir = Path(redacted_dir)
        self.tmp_dir = Path(tmp_dir)
        self.force_fail = force_fail
        self.redacted_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def redacted_path(self, page_id: int) -> Path:
        return self.redacted_dir / f"{page_id}.png"

    def remove_redacted(self, page_id: int) -> None:
        """Delete the served image so old links stop working immediately."""
        try:
            os.remove(self.redacted_path(page_id))
        except FileNotFoundError:
            pass

    # -- one render ----------------------------------------------------------
    def render_page(self, page_id: int, generation: int) -> None:
        """Render a claimed (``rendering``) page or raise trying.

        Order of operations matters:

        1. snapshot masks from the DB;
        2. draw the redacted image into a temp file, then atomically replace
           the persistent file (old bytes are never partially exposed);
        3. hide intersected words in the DB;
        4. flip the page to ``published`` only if its generation is unchanged.

        Any exception leaves the page un-published; the worker records it as
        ``failed`` and the page keeps being un-served.
        """
        if self.force_fail:
            raise RuntimeError(
                "forced render failure (RENDER_FORCE_FAIL=1) — test fixture"
            )

        page = self.storage.get_page(page_id)
        if page is None:
            raise KeyError(f"page {page_id} vanished while rendering")

        masks = [
            {"x": m["x"], "y": m["y"], "w": m["w"], "h": m["h"]}
            for m in self.storage.list_masks(page_id)
        ]
        words = self.storage.page_words(page_id)

        with Image.open(io.BytesIO(page["image_blob"])) as img:
            img.load()
            draw = ImageDrawCompat(img)
            for mask in masks:
                draw.black_rectangle(mask)

            # Temp file lives on the same filesystem as the destination so
            # os.replace below is atomic.
            fd, tmp_name = tempfile.mkstemp(
                prefix=f"page-{page_id}-", suffix=".png.tmp", dir=self.tmp_dir
            )
            os.close(fd)
            try:
                img.save(tmp_name, format="PNG", optimize=True)
                os.replace(tmp_name, self.redacted_path(page_id))
            finally:
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)

        hidden_ids = [
            w["id"]
            for w in words
            if any(rectangles_intersect(mask, w) for mask in masks)
        ]
        self.storage.hide_words(page_id, hidden_ids)

        if not self.storage.mark_published(page_id, generation):
            # A supplemental mask arrived mid-render: the image just written
            # is already stale. Drop it; the queued generation replaces it.
            self.remove_redacted(page_id)
            raise RuntimeError(
                f"page {page_id} generation {generation} superseded while rendering"
            )
        log.info(
            "rendered page %s (%sx%s, %d masks, %d/%d words hidden)",
            page["name"], page["width"], page["height"], len(masks),
            len(hidden_ids), len(words),
        )


class ImageDrawCompat:
    """Tiny wrapper around ImageDraw so the black-fill call stays in one place."""

    def __init__(self, img: Image.Image):
        from PIL import ImageDraw

        self._draw = ImageDraw.Draw(img)

    def black_rectangle(self, box: dict) -> None:
        # Inclusive pixel coordinates as used by every box in this app.
        self._draw.rectangle(
            [box["x"], box["y"], box["x"] + box["w"] - 1, box["y"] + box["h"] - 1],
            fill=(0, 0, 0),
        )


class RenderWorker(threading.Thread):
    """Background thread draining the ``pending`` queue."""

    def __init__(
        self,
        storage: store.Storage,
        renderer: Renderer,
        poll_interval: float = 1.0,
    ):
        super().__init__(name="render-worker", daemon=True)
        self.storage = storage
        self.renderer = renderer
        self.poll_interval = poll_interval
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # pragma: no cover - exercised via tests/run loop
        log.info("render worker started")
        while not self._stop.is_set():
            try:
                self.drain_once()
            except Exception:  # the thread must never die
                log.exception("render worker loop error")
            self._stop.wait(self.poll_interval)
        log.info("render worker stopped")

    def drain_once(self) -> int:
        """Process every currently queued page; returns how many were done."""
        processed = 0
        while not self._stop.is_set():
            page = self.storage.claim_next_pending()
            if page is None:
                break
            processed += 1
            generation = page["render_generation"]
            try:
                self.renderer.render_page(page["id"], generation)
            except Exception as exc:
                log.exception("render failed for page %s", page["id"])
                if not self.storage.mark_failed(page["id"], generation, str(exc)):
                    # Generation moved on (new mask accepted mid-failure);
                    # make sure no stale image is left to serve.
                    self.renderer.remove_redacted(page["id"])
        return processed
