from __future__ import annotations

import io
import json

from conftest import drain, make_png, make_words, wait_for_status

from app import storage as store
from app.renderer import rectangles_intersect


# -- geometry -----------------------------------------------------------------
def test_rectangle_intersection_pixel_level():
    a = {"x": 0, "y": 0, "w": 10, "h": 10}
    # Overlapping pixels in any corner -> intersects.
    assert rectangles_intersect(a, {"x": 9, "y": 9, "w": 5, "h": 5})
    # Pure boundary-line touch shares no pixel -> does not intersect.
    assert not rectangles_intersect(a, {"x": 10, "y": 0, "w": 5, "h": 5})
    assert not rectangles_intersect(a, {"x": 11, "y": 0, "w": 5, "h": 5})
    assert not rectangles_intersect(a, {"x": 0, "y": 20, "w": 5, "h": 5})
    # One-pixel nick is enough to hide the whole word.
    assert rectangles_intersect(a, {"x": 9, "y": 9, "w": 1, "h": 1})


# -- end-to-end happy path ----------------------------------------------------
def test_upload_publish_render_and_redaction_flow(app, client, upload_page, storage, renderer):
    resp = upload_page("letter-a")
    assert resp.status_code == 302
    page_id = 1

    page = storage.get_page(page_id)
    assert page["status"] == store.DRAFT

    # Mask covering the word "secret" box (5,30,40x12) and nothing else.
    resp = client.post(
        f"/librarian/api/pages/{page_id}/masks",
        json={"x": 10, "y": 32, "w": 20, "h": 8},
    )
    assert resp.status_code == 200
    assert resp.get_json()["status"] == store.DRAFT  # draft stays draft

    # Publish, then render synchronously.
    resp = client.post(f"/librarian/pages/{page_id}/publish")
    assert resp.status_code == 302
    drain(app)
    page = wait_for_status(storage, page_id, store.PUBLISHED)
    assert page["render_error"] is None

    # Exactly one persistent redacted image exists; no temp files linger.
    redacted = renderer.redacted_path(page_id)
    assert redacted.is_file()
    assert list(renderer.tmp_dir.iterdir()) == []

    # The intersected whole word is hidden; the others remain visible.
    words = storage.page_words(page_id)
    visible = [w["text"] for w in words if w["visible"]]
    hidden = [w["text"] for w in words if not w["visible"]]
    assert "secret" in hidden and hidden == ["secret"]
    assert visible == ["London", "1887", "London"]

    # Reader endpoints serve the blacked-out image and no original bytes.
    resp = client.get(f"/pages/{page_id}/image")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "image/png"
    assert "no-store" in resp.headers["Cache-Control"]
    original = page["image_blob"]
    assert resp.data != original
    # Black pixels were actually painted inside the mask.
    from PIL import Image

    with Image.open(io.BytesIO(resp.data)) as rendered:
        assert rendered.mode == "RGB"
        assert rendered.getpixel((15, 35)) == (0, 0, 0)
        assert rendered.getpixel((2, 2)) != (0, 0, 0)

    # Search only returns visible words on published pages.
    resp = client.get("/api/search?q=London")
    results = resp.get_json()["results"]
    assert len(results) == 2
    assert all(r["page_id"] == page_id for r in results)
    assert client.get("/api/search?q=secret").get_json()["results"] == []

    # Page text shown to readers excludes the hidden whole word.
    page_html = client.get(f"/pages/{page_id}").get_data(as_text=True)
    assert "secret" not in page_html
    assert "London" in page_html


# -- supplemental masking withdraws immediately -------------------------------
def test_supplemental_mask_withdraws_page_and_old_link_until_rerender(
    app, client, upload_page, storage, renderer
):
    upload_page("letter-b")
    page_id = 1
    client.post(f"/librarian/api/pages/{page_id}/masks",
                json={"x": 10, "y": 32, "w": 20, "h": 8})
    client.post(f"/librarian/pages/{page_id}/publish")
    drain(app)
    wait_for_status(storage, page_id, store.PUBLISHED)
    old_url = f"/pages/{page_id}/image"
    assert client.get(old_url).status_code == 200
    assert len(client.get("/api/search?q=London").get_json()["results"]) == 2

    # Accept a supplemental mask that overlaps a "London" box.
    resp = client.post(
        f"/librarian/api/pages/{page_id}/masks",
        json={"x": 60, "y": 40, "w": 10, "h": 5},
    )
    payload = resp.get_json()
    assert resp.status_code == 200
    assert payload["status"] == store.PENDING

    # Same instant: old image link 404s and the page leaves search results.
    assert client.get(old_url).status_code == 404
    assert client.get(f"/pages/{page_id}").status_code == 404
    results = client.get("/api/search?q=London").get_json()["results"]
    assert results == []
    assert not renderer.redacted_path(page_id).exists()

    # After the new render completes the page returns with the extra word gone.
    drain(app)
    wait_for_status(storage, page_id, store.PUBLISHED)
    assert client.get(old_url).status_code == 200
    results = client.get("/api/search?q=London").get_json()["results"]
    assert len(results) == 1  # one London remains, the masked one is gone
    words = storage.page_words(page_id)
    assert sum(1 for w in words if not w["visible"]) == 2


# -- render failure isolation and retry ----------------------------------------
def test_supplemental_render_failure_then_retry(
    app, client, upload_page, storage, renderer
):
    upload_page("letter-c")
    page_id = 1
    client.post(f"/librarian/api/pages/{page_id}/masks",
                json={"x": 10, "y": 32, "w": 20, "h": 8})
    client.post(f"/librarian/pages/{page_id}/publish")
    drain(app)
    wait_for_status(storage, page_id, store.PUBLISHED)

    # A second, healthy page proves failure of one page never blocks others.
    upload_page("letter-d")
    page_two = 2
    client.post(f"/librarian/pages/{page_two}/publish")
    drain(app)
    wait_for_status(storage, page_two, store.PUBLISHED)

    # Supplemental mask on page one -> withdrawn immediately.
    client.post(f"/librarian/api/pages/{page_id}/masks",
                json={"x": 40, "y": 5, "w": 5, "h": 5})
    page = storage.get_page(page_id)
    assert page["status"] == store.PENDING
    assert not renderer.redacted_path(page_id).exists()

    # Force the next render to fail.
    renderer.force_fail = True
    drain(app)
    page = wait_for_status(storage, page_id, store.FAILED)
    assert "forced render failure" in page["render_error"]

    # Failed page stays un-served; no half-written image or temp file exists.
    assert client.get(f"/pages/{page_id}/image").status_code == 404
    assert not renderer.redacted_path(page_id).exists()
    assert list(renderer.tmp_dir.iterdir()) == []

    # The other published page remains fully readable and searchable.
    assert client.get(f"/pages/{page_two}/image").status_code == 200
    assert len(client.get("/api/search?q=London").get_json()["results"]) == 2

    # Retry is rejected while not failed; then the real retry succeeds.
    resp = client.post(f"/librarian/pages/{page_two}/retry",
                       follow_redirects=False)
    assert resp.status_code == 302  # flashes an error, no state change
    assert storage.get_page(page_two)["status"] == store.PUBLISHED

    renderer.force_fail = False
    resp = client.post(f"/librarian/pages/{page_id}/retry")
    assert resp.status_code == 302
    drain(app)
    page = wait_for_status(storage, page_id, store.PUBLISHED)
    assert page["render_error"] is None
    assert client.get(f"/pages/{page_id}/image").status_code == 200
    # Both supplemental targets are now hidden.
    words = storage.page_words(page_id)
    assert sum(1 for w in words if not w["visible"]) == 2


# -- restart recovery ----------------------------------------------------------
def test_rendering_page_is_requeued_on_restart(tmp_path, upload_page, client, storage):
    upload_page("letter-e")
    page_id = 1
    client.post(f"/librarian/pages/{page_id}/masks",
                json={"x": 10, "y": 32, "w": 20, "h": 8})
    client.post(f"/librarian/pages/{page_id}/publish")

    # Simulate a crash after claiming but before finishing the render.
    claimed = storage.claim_next_pending()
    assert claimed["id"] == page_id
    assert storage.get_page(page_id)["status"] == store.RENDERING

    # A brand-new app over the same DATA_DIR recovers the queue.
    from tests.conftest import TestConfig

    config = TestConfig()
    config.DATA_DIR = tmp_path / "data"
    config.DB_PATH = config.DATA_DIR / "archive.sqlite3"
    config.REDACTED_DIR = config.DATA_DIR / "redacted"
    config.TMP_DIR = config.DATA_DIR / "tmp"
    from app import create_app

    app2 = create_app(config, start_worker=False)
    try:
        assert storage.get_page(page_id)["status"] == store.PENDING
        app2.extensions["render_worker"].drain_once()
        assert storage.get_page(page_id)["status"] == store.PUBLISHED
    finally:
        app2.extensions["render_worker"].stop()


# -- single persistent image ---------------------------------------------------
def test_only_one_redacted_file_per_page_and_no_originals_on_disk(
    app, client, upload_page, storage, renderer, tmp_path
):
    upload_page("letter-f")
    page_id = 1
    client.post(f"/librarian/pages/{page_id}/publish")
    drain(app)
    wait_for_status(storage, page_id, store.PUBLISHED)

    # Re-render twice via supplemental masks.
    for box in ({"x": 5, "y": 5, "w": 2, "h": 2}, {"x": 50, "y": 50, "w": 3, "h": 3}):
        client.post(f"/librarian/api/pages/{page_id}/masks", json=box)
        drain(app)
        wait_for_status(storage, page_id, store.PUBLISHED)

    redacted_files = list(renderer.redacted_dir.glob("*.png"))
    assert redacted_files == [renderer.redacted_path(page_id)]
    # No stray image files anywhere else under the data directory.
    all_pngs = [p for p in tmp_path.rglob("*.png")]
    assert all_pngs == [renderer.redacted_path(page_id)]
    assert list(renderer.tmp_dir.iterdir()) == []
