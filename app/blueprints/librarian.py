"""Librarian-facing blueprint: upload, redaction, publication, retries."""
from __future__ import annotations

import hashlib
import io

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from PIL import Image

from .. import storage as store
from ..auth import check_passphrase, login_required
from ..validation import ValidationError, validate_image, validate_mask, validate_words

bp = Blueprint("librarian", __name__, url_prefix="/librarian")


def _storage() -> store.Storage:
    return current_app.extensions["storage"]


def _renderer():
    return current_app.extensions["renderer"]


# -- auth --------------------------------------------------------------------
@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        passphrase = request.form.get("passphrase", "")
        if check_passphrase(passphrase):
            session.clear()
            session["is_librarian"] = True
            target = request.args.get("next") or url_for("librarian.console")
            if not target.startswith("/"):
                target = url_for("librarian.console")
            return redirect(target)
        flash("口令不正确", "error")
    return render_template("librarian/login.html")


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("librarian.login"))


# -- console ------------------------------------------------------------------
@bp.get("/")
@login_required
def console():
    pages = _storage().list_pages()
    return render_template("librarian/console.html", pages=pages)


# -- upload -------------------------------------------------------------------
@bp.post("/pages")
@login_required
def upload_page():
    storage = _storage()
    cfg = current_app.config
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("页面名称不能为空", "error")
        return redirect(url_for("librarian.console"))

    image_file = request.files.get("image")
    words_file = request.files.get("words")
    if image_file is None or words_file is None:
        flash("必须同时上传 PNG 图像和词框 JSON", "error")
        return redirect(url_for("librarian.console"))

    image_bytes = image_file.read()
    words_bytes = words_file.read()

    # Everything is validated before any database write happens.
    img = None
    try:
        img, width, height = validate_image(
            image_bytes, cfg["MAX_IMAGE_DIMENSION"]
        )
        words = validate_words(
            words_bytes, width, height, cfg["MAX_WORDS_PER_PAGE"]
        )
        if storage.page_exists(name):
            flash(f"页面名称 {name!r} 已存在", "error")
            return redirect(url_for("librarian.console"))
        page_id = storage.insert_page(
            name=name,
            width=width,
            height=height,
            image_blob=image_bytes,
            image_sha256=hashlib.sha256(image_bytes).hexdigest(),
            words=words,
        )
    except ValidationError as exc:
        flash(f"上传被拒绝：{exc}", "error")
        return redirect(url_for("librarian.console"))
    finally:
        if img is not None:
            img.close()

    flash(f"页面已收录（id={page_id}，{len(words)} 个词），状态：草稿", "ok")
    return redirect(url_for("librarian.review_page", page_id=page_id))


# -- review / masking ----------------------------------------------------------
@bp.get("/pages/<int:page_id>")
@login_required
def review_page(page_id: int):
    storage = _storage()
    page = storage.get_page(page_id)
    if page is None:
        abort(404)
    masks = [
        {"id": m["id"], "x": m["x"], "y": m["y"], "w": m["w"], "h": m["h"]}
        for m in storage.list_masks(page_id)
    ]
    return render_template(
        "librarian/review.html",
        page=page,
        masks=masks,
        mask_limit=current_app.config["MAX_MASKS_PER_PAGE"],
    )


@bp.get("/pages/<int:page_id>/original")
@login_required
def original_image(page_id: int):
    # The unredacted original is served only inside an authenticated
    # librarian session; readers have no route that reaches this BLOB.
    page = _storage().get_page(page_id)
    if page is None:
        abort(404)
    return send_file(
        io.BytesIO(page["image_blob"]),
        mimetype="image/png",
        download_name=f"{page['name']}-original.png",
    )


@bp.get("/api/pages/<int:page_id>/words")
@login_required
def api_words(page_id: int):
    storage = _storage()
    page = storage.get_page(page_id)
    if page is None:
        abort(404)
    words = [
        {
            "index": w["word_index"],
            "text": w["text"],
            "box": {"x": w["x"], "y": w["y"], "w": w["w"], "h": w["h"]},
            "visible": bool(w["visible"]),
        }
        for w in storage.page_words(page_id)
    ]
    masks = [
        {"id": m["id"], "x": m["x"], "y": m["y"], "w": m["w"], "h": m["h"]}
        for m in storage.list_masks(page_id)
    ]
    return jsonify(
        page={
            "id": page["id"],
            "name": page["name"],
            "width": page["width"],
            "height": page["height"],
            "status": page["status"],
            "render_error": page["render_error"],
        },
        words=words,
        masks=masks,
    )


@bp.post("/api/pages/<int:page_id>/masks")
@login_required
def api_add_mask(page_id: int):
    storage = _storage()
    page = storage.get_page(page_id)
    if page is None:
        abort(404)
    payload = request.get_json(silent=True)
    try:
        box = validate_mask(
            payload,
            width=page["width"],
            height=page["height"],
            max_masks=current_app.config["MAX_MASKS_PER_PAGE"],
            existing_count=len(storage.list_masks(page_id)),
        )
    except ValidationError as exc:
        return jsonify(error=str(exc)), 400

    result = storage.add_mask(page_id, box)
    if result["status"] != store.DRAFT:
        # Supplemental mask accepted: withdraw the old redacted image in the
        # same breath. The page is already out of the published search set
        # (status flipped inside add_mask), so old links and search results
        # both stop resolving immediately.
        _renderer().remove_redacted(page_id)
    return jsonify(
        ok=True,
        mask_id=result["mask_id"],
        status=result["status"],
        generation=result["generation"],
    )


@bp.post("/pages/<int:page_id>/publish")
@login_required
def publish_page(page_id: int):
    storage = _storage()
    page = storage.get_page(page_id)
    if page is None:
        abort(404)
    try:
        storage.schedule_publish(page_id)
    except ValueError as exc:
        flash(f"无法发布：{exc}", "error")
        return redirect(url_for("librarian.review_page", page_id=page_id))
    flash("页面已进入出图队列，渲染完成后自动开放", "ok")
    return redirect(url_for("librarian.review_page", page_id=page_id))


@bp.post("/pages/<int:page_id>/retry")
@login_required
def retry_page(page_id: int):
    storage = _storage()
    page = storage.get_page(page_id)
    if page is None:
        abort(404)
    try:
        storage.schedule_retry(page_id)
    except ValueError as exc:
        flash(f"无法重试：{exc}", "error")
        return redirect(url_for("librarian.review_page", page_id=page_id))
    # A previous failed render never wrote a served file, but delete
    # defensively in case one was left behind by an interrupted process.
    _renderer().remove_redacted(page_id)
    flash("页面已重新加入出图队列", "ok")
    return redirect(url_for("librarian.review_page", page_id=page_id))
