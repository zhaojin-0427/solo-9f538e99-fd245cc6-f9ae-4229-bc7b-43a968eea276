"""Application factory for the redacted-archive service."""
from __future__ import annotations

import logging
import os

from flask import Flask, jsonify, render_template

from . import storage as store
from .blueprints import librarian, reader
from .config import Config
from .renderer import RenderWorker, Renderer

log = logging.getLogger(__name__)


def create_app(config: Config | None = None, *, start_worker: bool = True) -> Flask:
    cfg = config or Config()
    cfg.ensure_dirs()

    app = Flask(__name__)
    app.config.from_object(cfg)
    app.config["MAX_CONTENT_LENGTH"] = cfg.MAX_CONTENT_LENGTH

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # -- persistence + rendering components -------------------------------
    storage = store.Storage(cfg.DB_PATH)
    storage.init_db()
    # Continue rendering pages that were mid-flight when the previous
    # process exited, so restarts never strand a page.
    orphaned = storage.reset_orphaned_renders()
    if orphaned:
        log.info("re-queued %d page(s) interrupted by restart", orphaned)

    renderer = Renderer(
        storage=storage,
        redacted_dir=cfg.REDACTED_DIR,
        tmp_dir=cfg.TMP_DIR,
        force_fail=cfg.RENDER_FORCE_FAIL,
    )
    worker = RenderWorker(storage, renderer, cfg.RENDER_POLL_INTERVAL)

    app.extensions["storage"] = storage
    app.extensions["renderer"] = renderer
    app.extensions["render_worker"] = worker

    app.register_blueprint(reader.bp)
    app.register_blueprint(librarian.bp)

    # -- error handlers -----------------------------------------------------
    @app.errorhandler(413)
    def too_large(_err):
        return render_template("error.html", code=413,
                               message="上传内容超过大小限制"), 413

    @app.errorhandler(404)
    def not_found(_err):
        return render_template("error.html", code=404,
                               message="页面不存在或尚未开放"), 404

    @app.errorhandler(400)
    def bad_request(err):
        return jsonify(error=str(err.description)), 400

    # One worker per process. docker-compose runs a single gunicorn worker,
    # which makes this sufficient and avoids competing renderers.
    if start_worker and os.environ.get("DISABLE_RENDER_WORKER") != "1":
        worker.start()

    return app
