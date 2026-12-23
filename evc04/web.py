"""Password-protected web page and JSON API for the local network."""
import hashlib
import hmac
import json
import sqlite3
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATIC = Path(__file__).with_name("static")
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.png": ("icon.png", "image/png"),
}
SESSION_SECONDS = 180 * 86400
MAX_BODY = 1024


class Auth:
    def __init__(self, password, secret):
        self.password = password.encode()
        # Changing the password also ends all sessions.
        self.key = hashlib.sha256(secret.encode() + self.password).digest()
        self.login_lock = threading.Lock()

    def _sign(self, expiry):
        return hmac.new(self.key, expiry.encode(), hashlib.sha256).hexdigest()

    def login(self, password):
        with self.login_lock:  # one attempt at a time slows down guessing
            if hmac.compare_digest(password.encode(), self.password):
                expiry = str(int(time.time()) + SESSION_SECONDS)
                return f"{expiry}.{self._sign(expiry)}"
            time.sleep(1)
            return None

    def valid(self, token):
        expiry, _, signature = token.partition(".")
        return (expiry.isascii() and expiry.isdigit() and signature.isascii()
                and hmac.compare_digest(signature, self._sign(expiry))
                and int(expiry) > time.time())


def make_server(host, port, service, auth, recent_log):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10
        server_version = "evc04"
        sys_version = ""

        def log_message(self, *args):
            pass

        def _send(self, code, body=b"", kind="application/json", cookie=None):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            if cookie:
                self.send_header("Set-Cookie", f"session={cookie}; Path=/; HttpOnly; "
                                 f"SameSite=Strict; Max-Age={SESSION_SECONDS}")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self):
            try:
                cookie = SimpleCookie(self.headers.get("Cookie", "")).get("session")
            except CookieError:
                return False
            return cookie is not None and auth.valid(cookie.value)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in FILES:
                name, kind = FILES[path]
                self._send(200, (STATIC / name).read_bytes(), kind)
            elif path not in ("/api/status", "/api/log", "/api/sessions"):
                self._send(404, {"error": "not found"})
            elif not self._authorized():
                self._send(401, {"error": "login required"})
            elif path == "/api/status":
                self._send(200, service.get_status())
            elif path == "/api/log":
                self._send(200, list(recent_log.lines))
            else:
                try:
                    self._send(200, service.sessions.list())
                except sqlite3.Error:
                    self._send(500, {"error": "session log not available"})

        def do_POST(self):
            self.close_connection = True
            # Browsers cannot send this type from a foreign page without a
            # preflight request, which this server does not answer.
            if self.headers.get_content_type() != "application/json":
                return self._send(415, {"error": "JSON required"})
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 <= length <= MAX_BODY:
                    raise ValueError
                data = json.loads(self.rfile.read(length))
                field = {"/api/login": "password", "/api/mode": "mode"}.get(self.path)
                value = data[field] if field else ""
                if not isinstance(value, str):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self._send(400, {"error": "invalid request"})
            if self.path == "/api/login":
                token = auth.login(value)
                if token:
                    return self._send(200, {"ok": True}, cookie=token)
                return self._send(401, {"error": "wrong password"})
            if self.path != "/api/mode":
                return self._send(404, {"error": "not found"})
            if not self._authorized():
                return self._send(401, {"error": "login required"})
            try:
                service.set_mode(value)
            except ValueError as err:
                return self._send(400, {"error": str(err)})
            self._send(200, {"ok": True})

    return ThreadingHTTPServer((host, port), Handler)
