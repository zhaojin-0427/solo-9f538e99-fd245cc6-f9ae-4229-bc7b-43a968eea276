"""Application configuration.

All operational parameters can be overridden through environment variables so
the same image runs both under ``docker compose`` and in local tests.
"""
from __future__ import annotations

import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


class Config:
    # --- secrets / auth -------------------------------------------------
    # Shared librarian passphrase. A default is kept only so the stack is
    # bootable without configuration; docker-compose.yml always injects one.
    LIBRARIAN_PASSWORD: str = os.environ.get("LIBRARIAN_PASSWORD", "change-me")
    SECRET_KEY: str = os.environ.get("SECRET_KEY", "dev-insecure-secret-key")

    # --- storage ---------------------------------------------------------
    DATA_DIR: Path = Path(os.environ.get("DATA_DIR", str(Path.cwd() / "data")))
    DB_PATH: Path = DATA_DIR / "archive.sqlite3"
    REDACTED_DIR: Path = DATA_DIR / "redacted"
    TMP_DIR: Path = DATA_DIR / "tmp"

    # --- upload limits ---------------------------------------------------
    MAX_IMAGE_DIMENSION: int = _int("MAX_IMAGE_DIMENSION", 4096)
    MAX_CONTENT_LENGTH: int = _int("MAX_CONTENT_LENGTH", 64 * 1024 * 1024)  # 64 MiB
    MAX_WORDS_PER_PAGE: int = _int("MAX_WORDS_PER_PAGE", 20000)
    MAX_MASKS_PER_PAGE: int = _int("MAX_MASKS_PER_PAGE", 1000)

    # --- background rendering -------------------------------------------
    RENDER_POLL_INTERVAL: float = float(os.environ.get("RENDER_POLL_INTERVAL", "1.0"))

    # When set to "1", the rendering pipeline raises instead of writing an
    # image. Used by the test-suite to exercise render-failure handling; it is
    # never enabled by default and should not be set in real deployments.
    RENDER_FORCE_FAIL: bool = os.environ.get("RENDER_FORCE_FAIL", "") == "1"

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    def ensure_dirs(self) -> None:
        for directory in (self.DATA_DIR, self.REDACTED_DIR, self.TMP_DIR):
            directory.mkdir(parents=True, exist_ok=True)
