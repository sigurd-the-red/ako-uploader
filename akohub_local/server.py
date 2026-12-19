"""HTTP server: the ``/api/v1`` JSON API (contract §6) and the HTML pages (§7)."""
from __future__ import annotations

import hmac
import json
import secrets
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, pages
from .store import Conflict, Store
from .validate import ValidationError, is_id, is_sha256, validate_lookup, validate_record

MAX_BODY = 16 * 1024 * 1024
DEFAULT_ORG = "local"


class HttpError(Exception):
    def __init__(self, status, message, details=None, headers=None):
        super().__init__(message)
        self.status, self.message, self.details, self.headers = status, message, details, headers or {}


def _reject_constant(name):
    raise ValueError(f"{name} is not valid JSON")


class AkoHubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, store: Store, token=None, quiet=False):
        self.store = store
        self.token = token
        self.quiet = quiet
        super().__init__(address, Handler)

    @property
    def url(self):
        host, port = self.server_address[:2]
        return f"http://{'localhost' if host in ('0.0.0.0', '::', '127.0.0.1') else host}:{port}"


class Handler(BaseHTTPRequestHandler):
    server_version = "AkoHubLocal/" + __version__
    sys_version = ""
    timeout = 60  # a client that stops sending does not hold a thread forever

    # ------------------------------------------------------------------ plumbing
    def log_message(self, fmt, *args):
        if not self.server.quiet:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, body: bytes, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, obj, headers=None):
        body = json.dumps(obj, ensure_ascii=False, indent=None).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", headers)

    def _html(self, status, text: str):
        nonce = secrets.token_urlsafe(16)
        body = text.replace(pages.NONCE_PLACEHOLDER, nonce).encode("utf-8")
        csp = (f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
               "img-src 'self' data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self._send(status, body, "text/html; charset=utf-8",
                   {"Content-Security-Policy": csp, "X-Frame-Options": "DENY"})

    def _read_json(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            raise HttpError(411, "chunked request bodies are not supported; send Content-Length",
                            headers={"Connection": "close"})
        length = self.headers.get("Content-Length")
        if length is None:
            raise HttpError(411, "Content-Length is required")
        try:
            length = int(length)
        except ValueError:
            raise HttpError(400, "invalid Content-Length") from None
        if length < 0:
            raise HttpError(400, "invalid Content-Length")
        if length > MAX_BODY:
            self.close_connection = True
            raise HttpError(413, f"request body exceeds {MAX_BODY} bytes", headers={"Connection": "close"})
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.close_connection = True
            raise HttpError(415, "Content-Type must be application/json", headers={"Connection": "close"})
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise HttpError(400, "incomplete request body")
        try:
            return json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError) as error:
            raise HttpError(400, f"invalid JSON: {str(error)[:200]}") from None

    # ------------------------------------------------------------------ dispatch
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def _dispatch(self, method):
        try:
            parts = urllib.parse.urlsplit(self.path)
            raw_segments = [s for s in parts.path.split("/") if s != ""]
            segments = [urllib.parse.unquote(s, errors="strict") for s in raw_segments]
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": "invalid request path"})
            return
        is_api = segments[:2] == ["api", "v1"]
        try:
            if is_api:
                self._api(method, segments[2:])
            else:
                self._page(method, segments, urllib.parse.parse_qs(parts.query))
        except HttpError as error:
            if is_api:
                body = {"error": error.message}
                if error.details:
                    body["details"] = error.details
                self._json(error.status, body, error.headers)
            else:
                self._html(error.status, pages.error_page(error.status, error.message))
        except Exception as error:  # noqa: BLE001 - never leak a traceback to the client
            sys.stderr.write(f"internal error on {method} {parts.path!r}: {error!r}\n")
            if is_api:
                self._json(500, {"error": "internal error"})
            else:
                self._html(500, pages.error_page(500, "internal error"))

    @staticmethod
    def _allow(method, allowed):
        if method == "HEAD" and "GET" in allowed:
            return
        if method not in allowed:
            raise HttpError(405, f"method {method} not allowed", headers={"Allow": ", ".join(allowed)})

    def _check_auth(self):
        token = self.server.token
        if not token:
            return
        header = self.headers.get("Authorization") or ""
        scheme, _, given = header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), token.encode()):
            raise HttpError(401, "missing or invalid bearer token",
                            headers={"WWW-Authenticate": 'Bearer realm="akohub-local"'})

    # ------------------------------------------------------------------ API (§6)
    def _api(self, method, seg):
        store = self.server.store
        if seg == ["health"]:
            self._allow(method, ("GET",))
            self._json(200, {"status": "ok", "version": __version__})
            return
        self._check_auth()
        if seg == ["data", "lookup"]:
            self._allow(method, ("POST",))
            try:
                hashes = validate_lookup(self._read_json())
            except ValidationError as error:
                raise HttpError(400, "invalid lookup", error.errors) from None
            self._json(200, {"found": store.lookup(hashes)})
        elif len(seg) == 2 and seg[0] == "data":
            self._allow(method, ("GET",))
            if not is_sha256(seg[1]):
                raise HttpError(400, "not a sha256 (64 lowercase hex characters)")
            obj = store.get_object(seg[1])
            if obj is None:
                raise HttpError(404, "unknown sha256")
            self._json(200, obj)
        elif seg == ["uploads"]:
            self._allow(method, ("POST",))
            record = self._read_json()
            org = self.headers.get("X-AkoHub-Organization") or DEFAULT_ORG
            if not is_id(org):
                raise HttpError(400, "invalid X-AkoHub-Organization header")
            try:
                validate_record(record)
            except ValidationError as error:
                raise HttpError(400, "invalid upload record", error.errors) from None
            try:
                status, body = store.ingest(record, org)
            except Conflict as error:
                raise HttpError(409, str(error)) from None
            self._json(status, body)
        elif len(seg) == 2 and seg[0] == "uploads":
            self._allow(method, ("GET",))
            record = store.get_upload(seg[1]) if is_id(seg[1]) else None
            if record is None:
                raise HttpError(404, "unknown upload_id")
            self._json(200, record)
        elif len(seg) == 2 and seg[0] == "runs":
            self._allow(method, ("GET",))
            run = store.get_run(seg[1]) if is_id(seg[1]) else None
            if run is None:
                raise HttpError(404, "unknown run_key")
            self._json(200, run)
        elif seg == ["stats"]:
            self._allow(method, ("GET",))
            self._json(200, store.stats())
        else:
            raise HttpError(404, "no such API endpoint")

    # ------------------------------------------------------------------ pages (§7)
    def _page(self, method, seg, query):
        self._allow(method, ("GET",))
        store = self.server.store
        text = None
        if not seg:
            text = pages.home(store.dashboard(), auth=bool(self.server.token))
        elif seg == ["explore"]:
            text = pages.explore(store.dashboard(recent=0)["workflows"])
        elif seg == ["search"]:
            q = (query.get("q") or [""])[0].strip()[:200]
            if is_sha256(q.lower()) and store.get_object(q.lower()) is not None:
                self._redirect("/data/" + q.lower())
                return
            text = pages.search(q, store.search(q) if q else None)
        elif len(seg) == 2 and seg[0] == "data" and is_sha256(seg[1]):
            obj = store.get_object(seg[1], with_context=True, ref_limit=pages.MAX_REFS)
            if obj is not None:
                text = pages.data_object(obj)
        elif len(seg) == 2 and seg[0] == "uploads" and is_id(seg[1]):
            where = store.upload_locator(seg[1])
            if where is not None:
                self._redirect(pages.run_href(where["org"], where["workflow_id"], where["run_key"])
                               + "#upload-" + urllib.parse.quote(seg[1], safe=""))
                return
        elif len(seg) == 3 and seg[0] == "o" and is_id(seg[1]) and is_id(seg[2]):
            try:
                page = max(1, int((query.get("page") or ["1"])[0]))
            except ValueError:
                page = 1
            wf = store.workflow(seg[1], seg[2], offset=(page - 1) * pages.RUNS_PER_PAGE,
                                limit=pages.RUNS_PER_PAGE + 1)
            if wf is not None:
                text = pages.workflow(wf, page)
        elif len(seg) == 5 and seg[0] == "o" and seg[3] == "runs" and all(is_id(s) for s in (seg[1], seg[2], seg[4])):
            run = store.get_run(seg[4], with_meta=True)
            if run is not None and (run["org"], run["workflow_id"]) == (seg[1], seg[2]):
                text = pages.run(run)
        if text is None:
            raise HttpError(404, "Not found")
        self._html(200, text)

    def _redirect(self, location):
        self._send(303, b"", "text/plain; charset=utf-8", {"Location": location})


def make_server(host: str, port: int, data_dir: str, token=None, quiet=False) -> AkoHubServer:
    return AkoHubServer((host, port), Store(data_dir), token=token, quiet=quiet)
