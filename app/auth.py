"""Librarian session authentication (single shared passphrase)."""
from __future__ import annotations

import functools
import hmac

from flask import current_app, redirect, session, url_for


def check_passphrase(passphrase: str) -> bool:
    expected = current_app.config["LIBRARIAN_PASSWORD"]
    return hmac.compare_digest(str(passphrase), str(expected))


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_librarian"):
            return redirect(url_for("librarian.login", next=request_path()))
        return view(*args, **kwargs)

    return wrapped


def request_path() -> str:
    from flask import request

    target = request.path
    if request.query_string:
        target += "?" + request.query_string.decode("latin-1")
    # Only keep same-site relative paths; never echo an absolute URL.
    if not target.startswith("/"):
        return url_for("librarian.console")
    return target
