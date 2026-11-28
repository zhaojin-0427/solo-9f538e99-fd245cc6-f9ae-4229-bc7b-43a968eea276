"""Reader-facing blueprint: only published pages and visible words."""
from __future__ import annotations

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    render_template,
    request,
    send_file,
)

from .. import storage as store
from ..renderer import Renderer

bp = Blueprint("reader", __name__)


def _renderer() -> Renderer:
    return current_app.extensions["renderer"]


def _no_cache(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@bp.get("/")
def index():
    pages = current_app.extensions["storage"].list_published_pages()
    return render_template("reader/index.html", pages=pages)


@bp.get("/healthz")
def healthz():
    # Liveness does not leak page information.
    return jsonify(status="ok")


@bp.get("/pages/<int:page_id>")
def page_view(page_id: int):
    storage = current_app.extensions["storage"]
    page = storage.get_page(page_id)
    if page is None or page["status"] != store.PUBLISHED:
        abort(404)
    if not _renderer().redacted_path(page_id).is_file():
        # DB says published but the image file is missing: keep the page
        # un-served rather than erroring on image load.
        abort(404)
    words = [
        {
            "word_index": w["word_index"],
            "text": w["text"],
            "x": w["x"], "y": w["y"], "w": w["w"], "h": w["h"],
        }
        for w in storage.page_words(page_id, visible_only=True)
    ]
    return render_template(
        "reader/page.html",
        page=page,
        words=words,
        page_text=" ".join(w["text"] for w in words),
    )


@bp.get("/pages/<int:page_id>/image")
def page_image(page_id: int):
    storage = current_app.extensions["storage"]
    page = storage.get_page(page_id)
    if page is None or page["status"] != store.PUBLISHED:
        abort(404)
    path = _renderer().redacted_path(page_id)
    if not path.is_file():
        abort(404)
    response = send_file(path, mimetype="image/png")
    # no-store is essential: a supplemental mask must make the old image
    # unreachable through the same URL, including via browser cache.
    return _no_cache(response)


@bp.get("/search")
def search():
    term = request.args.get("q", "").strip()
    results = []
    if term:
        storage = current_app.extensions["storage"]
        results = [dict(r) for r in storage.search(term)]
    return render_template("reader/search.html", term=term, results=results)


@bp.get("/api/search")
def api_search():
    term = request.args.get("q", "").strip()
    if not term:
        return jsonify(query="", results=[])
    storage = current_app.extensions["storage"]
    results = [dict(r) for r in storage.search(term)]
    return _no_cache(jsonify(query=term, results=results))
