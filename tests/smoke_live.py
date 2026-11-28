"""End-to-end smoke test against a real HTTP server process.

Verifies, over the wire (not the in-process test client):
  1. login + RGB PNG / word-JSON upload, masking, publish, auto render;
  2. reader image differs from the original and contains black pixels;
  3. whole-word search, including post-redaction removal;
  4. supplemental mask withdraws the page on the same request, then re-renders;
  5. a forced render failure leaves the page un-served while another page works,
     and a process restart + retry brings it back;
  6. exactly one redacted image per page on disk, no temp leftovers.

Run:  .venv/bin/python tests/smoke_live.py
"""
from __future__ import annotations

import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path("/tmp/redacted-archive-smoke") / uuid.uuid4().hex[:8]
PORT = 8123
BASE = f"http://127.0.0.1:{PORT}"
PASSWORD = "smoke-pass"


# -- tiny multipart helper (no third-party deps) ------------------------------
def multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    boundary = "----smoke" + uuid.uuid4().hex
    body = io.BytesIO()
    for name, value in fields.items():
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.write(str(value).encode() + b"\r\n")
    for name, (filename, content, ctype) in files.items():
        body.write(f"--{boundary}\r\n".encode())
        body.write(
            f'Content-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\n'.encode()
        )
        body.write(f"Content-Type: {ctype}\r\n\r\n".encode())
        body.write(content + b"\r\n")
    body.write(f"--{boundary}--\r\n".encode())
    return body.getvalue(), f"multipart/form-data; boundary={boundary}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Returning None makes urllib surface the 3xx as an HTTPError so we can
    # capture Set-Cookie headers instead of losing them on the followed hop.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


class Client:
    def __init__(self):
        self.cookies: dict[str, str] = {}

    def request(self, method: str, path: str, data=None, headers=None):
        req = urllib.request.Request(BASE + path, data=data, method=method)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        for k, v in self.cookies.items():
            req.add_header("Cookie", f"{k}={v}")
        try:
            resp = _OPENER.open(req, timeout=10)
            status, payload = resp.status, resp.read()
            set_cookie = resp.headers.get_all("Set-Cookie") or []
            resp_headers = dict(resp.headers)
        except urllib.error.HTTPError as exc:
            status, payload = exc.code, exc.read()
            set_cookie = exc.headers.get_all("Set-Cookie") or []
            resp_headers = dict(exc.headers)
        for raw in set_cookie:
            key, _, value = raw.split(";", 1)[0].partition("=")
            self.cookies[key.strip()] = value.strip()
        return status, payload, resp_headers

    def get(self, path):
        return self.request("GET", path)

    def post_form(self, path, fields, files):
        body, ctype = multipart(fields, files)
        return self.request("POST", path, body, {"Content-Type": ctype})

    def post_json(self, path, obj):
        return self.request(
            "POST", path, json.dumps(obj).encode(),
            {"Content-Type": "application/json"},
        )


def wait_port(up: bool = True, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        sock = socket.socket()
        sock.settimeout(0.3)
        connected = sock.connect_ex(("127.0.0.1", PORT)) == 0
        sock.close()
        if connected == up:
            return
        time.sleep(0.2)
    raise RuntimeError(f"port {PORT} did not reach state up={up}")


def wait_status(cli: Client, page_id: int, wanted: str, timeout: float = 20.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        status, payload, _ = cli.get(f"/librarian/api/pages/{page_id}/words")
        if status == 200:
            last = json.loads(payload)["page"]["status"]
            if last == wanted:
                return
        time.sleep(0.3)
    raise AssertionError(f"page {page_id} stuck at {last}, wanted {wanted}")


def make_png(color=(180, 190, 200)):
    buf = io.BytesIO()
    Image.new("RGB", (200, 120), color).save(buf, format="PNG")
    return buf.getvalue()


def make_words():
    return json.dumps({
        "words": [
            {"text": "London", "box": {"x": 10, "y": 10, "w": 40, "h": 14}},
            {"text": "secret", "box": {"x": 10, "y": 40, "w": 50, "h": 16}},
            {"text": "London", "box": {"x": 80, "y": 80, "w": 40, "h": 14}},
        ]
    }).encode()


def start_server(force_fail: bool = False):
    env = os.environ.copy()
    env.update({
        "DATA_DIR": str(DATA_DIR),
        "LIBRARIAN_PASSWORD": PASSWORD,
        "SECRET_KEY": "smoke-secret",
        "RENDER_POLL_INTERVAL": "0.2",
        "RENDER_FORCE_FAIL": "1" if force_fail else "",
    })
    code = (
        "from wsgi import app; "
        "app.run(host='127.0.0.1', port=%d, threaded=True, use_reloader=False)" % PORT
    )
    log = open(DATA_DIR / "server.log", "ab")
    proc = subprocess.Popen(
        [sys.executable, "-c", code], cwd=ROOT, env=env,
        stdout=log, stderr=subprocess.STDOUT,
    )
    wait_port(True)
    return proc


def stop_server(proc):
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=10)
    wait_port(False)


def main() -> int:
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    DATA_DIR.mkdir(parents=True)
    failures: list[str] = []

    def check(cond, label):
        print(("  ok  " if cond else " FAIL ") + label)
        if not cond:
            failures.append(label)

    try:
        print("[1] start server, login, upload + publish page 1")
        proc = start_server()
        cli = Client()
        status, _, _ = cli.request(
            "POST", "/librarian/login",
            urllib.parse.urlencode({"passphrase": PASSWORD}).encode(),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        check(status == 302, "librarian login redirects")

        original_png = make_png()
        status, _, headers = cli.post_form(
            "/librarian/pages",
            {"name": "smoke-letter-1"},
            {"image": ("p.png", original_png, "image/png"),
             "words": ("w.json", make_words(), "application/json")},
        )
        check(status == 302, "upload accepted")
        page1 = 1

        status, body, _ = cli.post_json(
            f"/librarian/api/pages/{page1}/masks",
            {"x": 12, "y": 42, "w": 30, "h": 10},  # over "secret"
        )
        check(status == 200 and json.loads(body)["status"] == "draft",
              "mask accepted on draft")

        status, _, _ = cli.request("POST", f"/librarian/pages/{page1}/publish")
        check(status == 302, "publish queued")
        wait_status(cli, page1, "published")

        print("[2] reader view of page 1")
        status, body, headers = cli.get(f"/pages/{page1}/image")
        check(status == 200, "reader image 200")
        check(headers.get("Cache-Control", "").startswith("no-store"),
              "reader image is no-store")
        check(body != original_png, "served image differs from upload")
        with Image.open(io.BytesIO(body)) as img:
            check(img.getpixel((20, 45)) == (0, 0, 0), "mask pixels are black")
            check(img.getpixel((2, 2)) != (0, 0, 0), "unmasked pixels unchanged")
        search = json.loads(cli.get("/api/search?q=secret")[1])["results"]
        check(search == [], "masked whole word gone from search")
        london = json.loads(cli.get("/api/search?q=london")[1])["results"]
        check(len(london) == 2, "unmasked words still searchable")

        print("[3] upload + publish page 2 (failure-isolation baseline)")
        status, _, _ = cli.post_form(
            "/librarian/pages",
            {"name": "smoke-letter-2"},
            {"image": ("p.png", make_png(color=(160, 170, 180)), "image/png"),
             "words": ("w.json", make_words(), "application/json")},
        )
        check(status == 302, "second upload accepted")
        page2 = 2
        cli.request("POST", f"/librarian/pages/{page2}/publish")
        wait_status(cli, page2, "published")

        print("[4] supplemental mask -> instant withdrawal, forced failure")
        status, body, _ = cli.post_json(
            f"/librarian/api/pages/{page1}/masks",
            {"x": 80, "y": 80, "w": 20, "h": 8},  # nicks the second London
        )
        check(json.loads(body)["status"] == "pending",
              "supplemental mask re-queues page")
        check(cli.get(f"/pages/{page1}/image")[0] == 404,
              "old image link 404 immediately")
        check(cli.get(f"/pages/{page1}")[0] == 404,
              "reader page withdrawn immediately")
        london_pending = json.loads(cli.get("/api/search?q=london")[1])["results"]
        check(all(r["page_id"] == page2 for r in london_pending)
              and len(london_pending) == 2,
              "withdrawn page leaves search, other pages remain")

        # Restart with forced failures to simulate a broken render pipeline.
        stop_server(proc)
        proc = start_server(force_fail=True)
        wait_status(cli, page1, "failed")
        check(cli.get(f"/pages/{page1}/image")[0] == 404,
              "failed page stays un-served")
        check(cli.get(f"/pages/{page2}/image")[0] == 200,
              "other page still served during failure")
        london = json.loads(cli.get("/api/search?q=london")[1])["results"]
        check(len(london) == 2 and all(r["page_id"] == page2 for r in london),
              "other page still searchable during failure")
        page1_info = json.loads(cli.get(f"/librarian/api/pages/{page1}/words")[1])
        check("forced render failure" in (page1_info["page"]["render_error"] or ""),
              "failure reason recorded")

        print("[5] restart healthy, retry render")
        stop_server(proc)
        proc = start_server(force_fail=False)
        status, _, _ = cli.request("POST", f"/librarian/pages/{page1}/retry")
        check(status == 302, "retry accepted")
        wait_status(cli, page1, "published")
        check(cli.get(f"/pages/{page1}/image")[0] == 200,
              "page back online after retry")
        london = json.loads(cli.get("/api/search?q=london")[1])["results"]
        page1_london = [r for r in london if r["page_id"] == page1]
        check(len(page1_london) == 1 and len(london) == 3,
              "supplemental mask removed the extra whole word on page 1")
        secret = json.loads(cli.get("/api/search?q=secret")[1])["results"]
        check(all(r["page_id"] == page2 for r in secret) and len(secret) == 1,
              "earlier mask still hidden, other page unaffected")

        print("[6] on-disk invariants")
        redacted = DATA_DIR / "redacted"
        tmp = DATA_DIR / "tmp"
        files = sorted(p.name for p in redacted.glob("*.png"))
        check(files == [f"{page1}.png", f"{page2}.png"],
              f"exactly one redacted file per page: {files}")
        check(list(tmp.iterdir()) == [], "no temp files left behind")
        pngs = sorted(p.relative_to(DATA_DIR) for p in DATA_DIR.rglob("*.png"))
        check(all(str(p).startswith("redacted/") for p in pngs),
              "no original image copies on disk")
    finally:
        try:
            stop_server(proc)
        except Exception:
            pass

    print()
    if failures:
        print(f"SMOKE FAILED: {len(failures)} check(s)")
        for f in failures:
            print(" -", f)
        return 1
    print("SMOKE OK: all end-to-end checks passed")
    return 0


if __name__ == "__main__":
    import urllib.parse  # noqa: E402

    sys.exit(main())
