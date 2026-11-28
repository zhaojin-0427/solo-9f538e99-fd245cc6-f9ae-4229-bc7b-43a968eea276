"""Shared pytest fixtures: an app backed by a throwaway DATA_DIR."""
from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

# Make the project importable when pytest is invoked from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app  # noqa: E402
from app.config import Config  # noqa: E402


class TestConfig(Config):
    LIBRARIAN_PASSWORD = "test-pass"
    SECRET_KEY = "test-secret"
    RENDER_POLL_INTERVAL = 0.05


def make_png(width: int = 120, height: int = 80, color=(200, 210, 220)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_words() -> bytes:
    payload = {
        "words": [
            {"text": "London", "box": {"x": 5, "y": 5, "w": 30, "h": 10}},
            {"text": "1887", "box": {"x": 40, "y": 5, "w": 20, "h": 10}},
            {"text": "secret", "box": {"x": 5, "y": 30, "w": 40, "h": 12}},
            {"text": "London", "box": {"x": 60, "y": 40, "w": 30, "h": 10}},
        ]
    }
    return json.dumps(payload).encode("utf-8")


@pytest.fixture
def cfg(tmp_path):
    config = TestConfig()
    config.DATA_DIR = tmp_path / "data"
    config.DB_PATH = config.DATA_DIR / "archive.sqlite3"
    config.REDACTED_DIR = config.DATA_DIR / "redacted"
    config.TMP_DIR = config.DATA_DIR / "tmp"
    config.RENDER_FORCE_FAIL = False
    return config


@pytest.fixture
def app(cfg):
    application = create_app(cfg, start_worker=False)
    yield application
    worker = application.extensions.get("render_worker")
    if worker is not None:
        worker.stop()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def storage(app):
    return app.extensions["storage"]


@pytest.fixture
def renderer(app):
    return app.extensions["renderer"]


@pytest.fixture
def login(client):
    def _login(password: str = "test-pass"):
        return client.post(
            "/librarian/login",
            data={"passphrase": password},
            follow_redirects=False,
        )

    return _login


@pytest.fixture
def upload_page(client, login):
    def _upload(name: str = "letter-1", image: bytes | None = None,
                words: bytes | None = None):
        login()
        return client.post(
            "/librarian/pages",
            data={
                "name": name,
                "image": (io.BytesIO(image or make_png()), "page.png"),
                "words": (io.BytesIO(words or make_words()), "words.json"),
            },
            content_type="multipart/form-data",
            follow_redirects=False,
        )

    return _upload


def wait_for_status(storage, page_id: int, target: str, timeout: float = 5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        page = storage.get_page(page_id)
        if page["status"] == target:
            return page
        time.sleep(0.05)
    raise AssertionError(
        f"page {page_id} did not reach {target}; "
        f"current={storage.get_page(page_id)['status']}"
    )


def drain(app):
    """Synchronously run whatever is queued on the render worker."""
    app.extensions["render_worker"].drain_once()
