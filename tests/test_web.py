from __future__ import annotations

import io
import json

from conftest import drain, make_png, make_words, wait_for_status

from app import storage as store


# -- authentication ------------------------------------------------------------
def test_librarian_routes_require_login(client):
    assert client.get("/librarian/").status_code == 302
    assert client.post("/librarian/pages", data={}).status_code == 302
    # Redirect points at the login page rather than leaking content.
    resp = client.get("/librarian/", follow_redirects=False)
    assert "/librarian/login" in resp.headers["Location"]


def test_wrong_passphrase_is_rejected(client):
    resp = client.post("/librarian/login", data={"passphrase": "nope"})
    assert resp.status_code == 200
    assert "口令不正确" in resp.get_data(as_text=True)
    assert client.get("/librarian/").status_code == 302


def test_logout_clears_session(client, login):
    login()
    assert client.get("/librarian/").status_code == 200
    client.post("/librarian/logout")
    assert client.get("/librarian/").status_code == 302


# -- reader visibility before publication --------------------------------------
def test_unpublished_pages_are_invisible_to_readers(app, client, upload_page, storage):
    upload_page("hidden-1")
    page_id = 1
    # Draft: nothing reader-facing exists.
    assert client.get("/").status_code == 200
    assert "hidden-1" not in client.get("/").get_data(as_text=True)
    assert client.get(f"/pages/{page_id}").status_code == 404
    assert client.get(f"/pages/{page_id}/image").status_code == 404
    assert client.get("/api/search?q=London").get_json()["results"] == []

    # Original image route must never resolve without a librarian session.
    anon = app.test_client()
    assert anon.get(f"/librarian/pages/{page_id}/original").status_code == 302
    # The logged-in client used for upload still can.
    assert client.get(f"/librarian/pages/{page_id}/original").status_code == 200


def test_unknown_page_returns_404(client):
    assert client.get("/pages/999").status_code == 404
    assert client.get("/pages/999/image").status_code == 404


# -- upload validation over HTTP -----------------------------------------------
def test_upload_rejects_bad_image_and_duplicate_name(app, client, login, storage):
    login()
    # Non-RGB image.
    rgba = io.BytesIO()
    from PIL import Image

    Image.new("RGBA", (10, 10)).save(rgba, format="PNG")
    resp = client.post(
        "/librarian/pages",
        data={
            "name": "bad-mode",
            "image": (rgba, "p.png"),
            "words": (io.BytesIO(make_words()), "w.json"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "RGB" in resp.get_data(as_text=True)
    assert storage.list_pages() == []

    # Oversized.
    big = io.BytesIO()
    Image.new("RGB", (5000, 10)).save(big, format="PNG")
    resp = client.post(
        "/librarian/pages",
        data={
            "name": "too-big",
            "image": (big, "p.png"),
            "words": (io.BytesIO(make_words()), "w.json"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "4096" in resp.get_data(as_text=True)

    # Bad JSON.
    resp = client.post(
        "/librarian/pages",
        data={
            "name": "bad-json",
            "image": (io.BytesIO(make_png()), "p.png"),
            "words": (io.BytesIO(b"{broken"), "w.json"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "invalid JSON" in resp.get_data(as_text=True)

    # Duplicate name after a good upload.
    good = client.post(
        "/librarian/pages",
        data={
            "name": "dup",
            "image": (io.BytesIO(make_png()), "p.png"),
            "words": (io.BytesIO(make_words()), "w.json"),
        },
        content_type="multipart/form-data",
    )
    assert good.status_code == 302
    resp = client.post(
        "/librarian/pages",
        data={
            "name": "dup",
            "image": (io.BytesIO(make_png()), "p.png"),
            "words": (io.BytesIO(make_words()), "w.json"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "已存在" in resp.get_data(as_text=True)
    assert len(storage.list_pages()) == 1


def test_mask_api_rejects_out_of_bounds_box(app, client, upload_page):
    upload_page("mask-bounds")
    resp = client.post(
        "/librarian/api/pages/1/masks", json={"x": 110, "y": 0, "w": 50, "h": 10}
    )
    assert resp.status_code == 400
    assert "outside" in resp.get_json()["error"]


# -- whole-word removal semantics through the API -------------------------------
def test_partial_overlap_removes_whole_word_from_page_and_search(
    app, client, upload_page, storage
):
    upload_page("overlap-1")
    page_id = 1
    # The mask only nicks the corner of the "1887" box (40,5,20x10).
    client.post(
        f"/librarian/api/pages/{page_id}/masks",
        json={"x": 58, "y": 12, "w": 4, "h": 4},
    )
    client.post(f"/librarian/pages/{page_id}/publish")
    drain(app)
    wait_for_status(storage, page_id, store.PUBLISHED)

    words = storage.page_words(page_id)
    hidden = [w["text"] for w in words if not w["visible"]]
    assert hidden == ["1887"]
    assert client.get("/api/search?q=1887").get_json()["results"] == []
    london = client.get("/api/search?q=London").get_json()["results"]
    assert len(london) == 2


def test_search_is_case_insensitive_and_whole_word(app, client, upload_page, storage):
    upload_page("case-1")
    page_id = 1
    client.post(f"/librarian/pages/{page_id}/publish")
    drain(app)
    wait_for_status(storage, page_id, store.PUBLISHED)

    upper = client.get("/api/search?q=LONDON").get_json()["results"]
    lower = client.get("/api/search?q=london").get_json()["results"]
    assert len(upper) == len(lower) == 2
    # Substring must not match.
    assert client.get("/api/search?q=Lond").get_json()["results"] == []
    assert client.get("/api/search?q=").get_json()["results"] == []


# -- health ---------------------------------------------------------------------
def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}
