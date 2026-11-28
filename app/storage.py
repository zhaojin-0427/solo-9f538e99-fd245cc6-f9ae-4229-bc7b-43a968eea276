"""SQLite persistence layer.

Schema overview
---------------
``pages``  : one row per scanned page. The original uploaded RGB PNG is kept
             here as a BLOB. It is *data* (not a served image file); the only
             image file on disk is the redacted copy under
             ``DATA_DIR/redacted`` that readers may receive.
``words``  : word boxes from the uploaded OCR JSON, with a ``visible`` flag
             flipped to 0 by the renderer when a mask intersects the box.
``masks``  : librarian-drawn redaction rectangles (append-only).

Page status machine::

    draft --publish--> pending --claim--> rendering --ok--> published
                                   \\--error--> failed --retry--> pending
    published/failed/rendering --add-mask--> pending   (old redacted file is
                                                        deleted immediately)

Only ``published`` pages are ever offered to readers, which is what makes a
supplemental mask take effect instantly even before the new image exists.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

# Statuses -------------------------------------------------------------------
DRAFT = "draft"
PENDING = "pending"
RENDERING = "rendering"
PUBLISHED = "published"
FAILED = "failed"
VALID_STATUSES = (DRAFT, PENDING, RENDERING, PUBLISHED, FAILED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL UNIQUE,
    width             INTEGER NOT NULL,
    height            INTEGER NOT NULL,
    image_blob        BLOB NOT NULL,
    image_sha256      TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'draft'
                          CHECK (status IN ('draft','pending','rendering',
                                            'published','failed')),
    render_generation INTEGER NOT NULL DEFAULT 0,
    render_error      TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS words (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id    INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    word_index INTEGER NOT NULL,
    text       TEXT NOT NULL,
    x          INTEGER NOT NULL,
    y          INTEGER NOT NULL,
    w          INTEGER NOT NULL,
    h          INTEGER NOT NULL,
    visible    INTEGER NOT NULL DEFAULT 1,
    UNIQUE (page_id, word_index)
);

CREATE INDEX IF NOT EXISTS idx_words_page ON words(page_id);
CREATE INDEX IF NOT EXISTS idx_words_text ON words(lower(text));

CREATE TABLE IF NOT EXISTS masks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id    INTEGER NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    x          INTEGER NOT NULL,
    y          INTEGER NOT NULL,
    w          INTEGER NOT NULL,
    h          INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_masks_page ON masks(page_id);
"""

_lock = threading.RLock()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _rollback(conn: sqlite3.Connection) -> None:
    """Roll back without raising when SQLite already aborted the transaction.

    With ``isolation_level=None`` a statement that fails (e.g. a CHECK or
    explicit raise inside BEGIN IMMEDIATE) leaves no active transaction, so a
    plain ROLLBACK would itself raise OperationalError.
    """
    try:
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError:
        pass


class Storage:
    """Thin wrapper around a single SQLite database file."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    # -- connection management ---------------------------------------------
    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None,  # explicit BEGIN/COMMIT
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        with _lock, self.connect() as conn:
            conn.executescript(SCHEMA)

    # -- pages --------------------------------------------------------------
    def insert_page(
        self,
        name: str,
        width: int,
        height: int,
        image_blob: bytes,
        image_sha256: str,
        words: Iterable[dict[str, Any]],
    ) -> int:
        """Insert a page and its words. Caller has validated everything."""
        now = utcnow()
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """INSERT INTO pages (name, width, height, image_blob,
                                          image_sha256, status, created_at,
                                          updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (name, width, height, image_blob, image_sha256,
                     DRAFT, now, now),
                )
                page_id = int(cur.lastrowid)
                conn.executemany(
                    """INSERT INTO words (page_id, word_index, text, x, y, w, h)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (page_id, i, w["text"], w["x"], w["y"], w["w"], w["h"])
                        for i, w in enumerate(words)
                    ],
                )
                conn.execute("COMMIT")
            except Exception:
                _rollback(conn)
                raise
        return page_id

    def get_page(self, page_id: int) -> Optional[sqlite3.Row]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM pages WHERE id=?", (page_id,)).fetchone()
        return row

    def page_exists(self, name: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM pages WHERE name=?", (name,)
            ).fetchone()
        return row is not None

    def list_pages(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute("SELECT * FROM pages ORDER BY name COLLATE NOCASE, id")
            )

    def list_published_pages(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    "SELECT * FROM pages WHERE status=? ORDER BY name COLLATE NOCASE",
                    (PUBLISHED,),
                )
            )

    # -- masks ---------------------------------------------------------------
    def add_mask(self, page_id: int, box: dict[str, int]) -> dict[str, Any]:
        """Append a mask and (re)schedule rendering unless the page is a draft.

        Returns a dict with the new ``status`` and ``generation`` so the caller
        can immediately remove the stale redacted file when needed.
        """
        now = utcnow()
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                page = conn.execute(
                    "SELECT status FROM pages WHERE id=?", (page_id,)
                ).fetchone()
                if page is None:
                    _rollback(conn)
                    raise KeyError(page_id)
                cur = conn.execute(
                    """INSERT INTO masks (page_id, x, y, w, h, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (page_id, box["x"], box["y"], box["w"], box["h"], now),
                )
                mask_id = int(cur.lastrowid)
                if page["status"] == DRAFT:
                    new_status = DRAFT
                    conn.execute(
                        "UPDATE pages SET updated_at=? WHERE id=?", (now, page_id)
                    )
                else:
                    # Acceptance of a supplemental mask withdraws the page
                    # immediately; render_generation invalidates any render
                    # already in flight that used an older mask snapshot.
                    new_status = PENDING
                    conn.execute(
                        """UPDATE pages
                              SET status=?, render_generation=render_generation+1,
                                  render_error=NULL, updated_at=?
                            WHERE id=?""",
                        (PENDING, now, page_id),
                    )
                row = conn.execute(
                    "SELECT render_generation FROM pages WHERE id=?", (page_id,)
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                _rollback(conn)
                raise
        return {
            "mask_id": mask_id,
            "status": new_status,
            "generation": row["render_generation"],
        }

    def list_masks(self, page_id: int) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(
                conn.execute(
                    "SELECT * FROM masks WHERE page_id=? ORDER BY id", (page_id,)
                )
            )

    # -- render queue / status transitions -----------------------------------
    def reset_orphaned_renders(self) -> int:
        """At startup, pages left in ``rendering`` by a crashed process are
        put back in the queue so rendering resumes after a restart."""
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE pages SET status=? WHERE status=?",
                    (PENDING, RENDERING),
                )
                conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                _rollback(conn)
                raise

    def claim_next_pending(self) -> Optional[sqlite3.Row]:
        """Atomically move one ``pending`` page to ``rendering``."""
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT id FROM pages WHERE status=? ORDER BY id LIMIT 1",
                    (PENDING,),
                ).fetchone()
                if row is None:
                    _rollback(conn)
                    return None
                conn.execute(
                    "UPDATE pages SET status=?, updated_at=? WHERE id=?",
                    (RENDERING, utcnow(), row["id"]),
                )
                conn.execute("COMMIT")
            except Exception:
                _rollback(conn)
                raise
        return self.get_page(row["id"])

    def mark_published(self, page_id: int, generation: int) -> bool:
        """Complete a render. Fails (returns False) if the page was
        re-scheduled while rendering, so a stale image never goes live."""
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """UPDATE pages
                          SET status=?, render_error=NULL, updated_at=?
                        WHERE id=? AND status=? AND render_generation=?""",
                    (PUBLISHED, utcnow(), page_id, RENDERING, generation),
                )
                ok = cur.rowcount == 1
                conn.execute("COMMIT")
                return ok
            except Exception:
                _rollback(conn)
                raise

    def mark_failed(self, page_id: int, generation: int, error: str) -> bool:
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """UPDATE pages
                          SET status=?, render_error=?, updated_at=?
                        WHERE id=? AND status=? AND render_generation=?""",
                    (FAILED, error[:2000], utcnow(), page_id,
                     RENDERING, generation),
                )
                ok = cur.rowcount == 1
                conn.execute("COMMIT")
                return ok
            except Exception:
                _rollback(conn)
                raise

    def schedule_publish(self, page_id: int) -> None:
        """Librarian publishes a draft page: both image and words exist
        (enforced at upload), so it enters the render queue."""
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM pages WHERE id=?", (page_id,)
                ).fetchone()
                if row is None:
                    _rollback(conn)
                    raise KeyError(page_id)
                if row["status"] != DRAFT:
                    _rollback(conn)
                    raise ValueError(f"page {page_id} is not draft (={row['status']})")
                conn.execute(
                    """UPDATE pages SET status=?,
                                        render_generation=render_generation+1,
                                        render_error=NULL, updated_at=?
                        WHERE id=?""",
                    (PENDING, utcnow(), page_id),
                )
                conn.execute("COMMIT")
            except Exception:
                _rollback(conn)
                raise

    def schedule_retry(self, page_id: int) -> None:
        """Re-queue a failed page (e.g. after a failed supplemental render)."""
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM pages WHERE id=?", (page_id,)
                ).fetchone()
                if row is None:
                    _rollback(conn)
                    raise KeyError(page_id)
                if row["status"] != FAILED:
                    _rollback(conn)
                    raise ValueError(
                        f"page {page_id} is not failed (={row['status']})"
                    )
                conn.execute(
                    """UPDATE pages SET status=?,
                                        render_generation=render_generation+1,
                                        render_error=NULL, updated_at=?
                        WHERE id=?""",
                    (PENDING, utcnow(), page_id),
                )
                conn.execute("COMMIT")
            except Exception:
                _rollback(conn)
                raise

    # -- words / search -------------------------------------------------------
    def page_words(self, page_id: int, visible_only: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM words WHERE page_id=?"
        if visible_only:
            sql += " AND visible=1"
        sql += " ORDER BY word_index"
        with self.connect() as conn:
            return list(conn.execute(sql, (page_id,)))
    def hide_words(self, page_id: int, word_ids: Iterable[int]) -> int:
        ids = list(word_ids)
        if not ids:
            return 0
        with _lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Chunk to stay within SQLite variable limits on huge pages.
                total = 0
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    cur = conn.execute(
                        f"UPDATE words SET visible=0 WHERE id IN ({placeholders})",
                        chunk,
                    )
                    total += cur.rowcount
                conn.execute("COMMIT")
                return total
            except Exception:
                _rollback(conn)
                raise

    def search(self, term: str) -> list[sqlite3.Row]:
        """Find visible whole-word matches on published pages only."""
        term = term.strip()
        if not term:
            return []
        with self.connect() as conn:
            return list(
                conn.execute(
                    """SELECT w.id AS word_id, w.word_index, w.text, w.x, w.y,
                              w.w, w.h, p.id AS page_id, p.name AS page_name,
                              p.width, p.height
                         FROM words w
                         JOIN pages p ON p.id = w.page_id
                        WHERE p.status = ?
                          AND w.visible = 1
                          AND lower(w.text) = lower(?)
                        ORDER BY p.name COLLATE NOCASE, w.word_index""",
                    (PUBLISHED, term),
                )
            )
