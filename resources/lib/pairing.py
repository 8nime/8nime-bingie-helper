# -*- coding: utf-8 -*-
"""Phone pairing for the AniList login dialog.

While the login dialog is open, a tiny HTTP server runs on the Shield. The TV
shows a QR code for ``http://<lan-ip>:<port>/<code>``; the phone opens that page,
the user fetches a token from the auth proxy, pastes it, and the server hands it
back to the dialog. Standard library only.

Safety rules: the server binds only for the lifetime of one dialog, the random
code is part of the path (anything else is a bare 404), a token is accepted once,
request bodies are size limited, sockets time out, and neither the token nor the
code is ever logged or echoed back.
"""
import html
import ipaddress
import re
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT_RANGE = range(8641, 8661)
LIFETIME_SECONDS = 600
SOCKET_TIMEOUT = 10
MAX_BODY_BYTES = 8192
TOKEN_MIN_LEN = 40
TOKEN_MAX_LEN = 4096
MAX_BAD_ATTEMPTS = 20

_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/=-]{%d,%d}" % (TOKEN_MIN_LEN, TOKEN_MAX_LEN))

_MSG_BAD_TOKEN = (
    "That doesn't look like a complete AniList token. Copy the whole token from "
    "AniList and paste it again."
)
_MSG_RESEND = "Something went wrong with that request. Paste the token and press Send again."
_MSG_TOO_BIG = "That is too much text. Copy only the token and press Send again."
_MSG_LOCKED = "Too many attempts. Reopen the login screen on your TV to try again."

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex">
<title>Log in to AniList</title>
<style>
:root { color-scheme: dark; --bg:#0d0f12; --panel:#171a1f; --text:#f2f4f7; --muted:#a7afbb; --accent:#3db39e; --accent-ink:#04110e; --err:#ff8a80; --ok:#7fd6a8; }
* { box-sizing: border-box; }
html, body { margin: 0; background: var(--bg); color: var(--text); font: 17px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
body { min-height: 100vh; }
main { max-width: 480px; margin: 0 auto; padding: 24px 16px 48px; }
h1 { font-size: 26px; margin: 8px 0 16px; }
ol { padding-left: 0; list-style: none; margin: 0 0 24px; counter-reset: step; }
li { counter-increment: step; position: relative; padding: 12px 0 12px 48px; color: var(--muted); }
li::before { content: counter(step); position: absolute; left: 0; top: 10px; width: 34px; height: 34px; border-radius: 50%; background: var(--panel); color: var(--text); font-weight: 700; text-align: center; line-height: 34px; }
li strong { color: var(--text); }
.btn { display: block; width: 100%; min-height: 60px; line-height: 60px; padding: 0 16px; margin: 8px 0 24px; border: 0; border-radius: 12px; background: var(--accent); color: var(--accent-ink); font: inherit; font-weight: 700; font-size: 19px; text-align: center; text-decoration: none; cursor: pointer; }
.panel { background: var(--panel); border-radius: 12px; padding: 16px; }
label { display: block; font-weight: 600; margin-bottom: 8px; }
textarea { display: block; width: 100%; min-height: 150px; padding: 12px; border: 1px solid #2c323b; border-radius: 10px; background: #0f1115; color: var(--text); font: 16px/1.4 ui-monospace, Menlo, Consolas, monospace; word-break: break-all; resize: vertical; margin-bottom: 16px; }
textarea:focus { outline: 2px solid var(--accent); border-color: transparent; }
.notice { padding: 12px 14px; border-radius: 10px; margin: 0 0 16px; }
.err { background: #3a1d1d; color: var(--err); }
.ok { background: #14301f; color: var(--ok); font-size: 19px; }
.muted { color: var(--muted); }
</style>
</head>
<body>
<main>
%BODY%
</main>
</body>
</html>
"""

_FORM_PAGE = """<h1>Log in to AniList</h1>
<ol>
  <li>Tap <strong>Get my token</strong>. AniList opens in a new tab.</li>
  <li>Authorise on AniList and copy the token it shows you.</li>
  <li>Come back here, paste the token below, then press <strong>Send</strong>.</li>
</ol>
<a class="btn" href="%AUTH_URL%" target="_blank" rel="noopener noreferrer">Get my token</a>
%NOTICE%
<form class="panel" method="post" action="">
  <label for="token">Your token</label>
  <textarea id="token" name="token" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" required></textarea>
  <button class="btn" type="submit">Send</button>
</form>
"""

_DONE_PAGE = """<h1>Log in to AniList</h1>
<p class="notice ok" role="status">Connected. You can look at your TV now.</p>
<p class="muted">You can close this page.</p>
"""


def _page(body):
    return _PAGE.replace("%BODY%", body).encode("utf-8")


def _form_body(auth_url, notice=""):
    return _FORM_PAGE.replace("%AUTH_URL%", html.escape(auth_url, quote=True)).replace("%NOTICE%", notice)


def _notice(message):
    return '<p class="notice err" role="alert">%s</p>' % html.escape(message, quote=True)


def _usable_ip(value):
    try:
        ip = ipaddress.ip_address(str(value).strip())
    except ValueError:
        return None
    if ip.version != 4 or ip.is_loopback or ip.is_unspecified or ip.is_link_local:
        return None
    return str(ip)


def lan_ip():
    """Best-effort LAN IPv4 of this device, or None."""
    try:
        import xbmc
        ip = _usable_ip(xbmc.getIPAddress())
        if ip:
            return ip
    except Exception:
        pass
    sock = None
    try:
        # UDP connect sends no packets; it only selects the outgoing interface.
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("10.255.255.255", 1))
        return _usable_ip(sock.getsockname()[0])
    except OSError:
        return None
    finally:
        if sock is not None:
            sock.close()


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Default handler prints tracebacks to stderr; keep request data out of it.
        pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "8nimePairing"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def log_message(self, format, *args):  # noqa: A002 - signature from base class
        # The request line contains the secret code: never write it anywhere.
        pass

    @property
    def _owner(self):
        return self.server.owner

    def _send(self, status, body, content_type="text/html; charset=utf-8"):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
            )
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass

    def _not_found(self):
        self._send(404, b"Not found", "text/plain; charset=utf-8")

    def _form_page(self, status, notice_text=None):
        notice = _notice(notice_text) if notice_text else ""
        self._send(status, _page(_form_body(self._owner.auth_url, notice)))

    def do_GET(self):
        owner = self._owner
        if not owner._path_matches(self.path) or owner._is_locked():
            return self._not_found()
        self._form_page(200)

    def do_POST(self):
        owner = self._owner
        if not owner._path_matches(self.path) or owner._is_locked():
            return self._not_found()
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 0:
            return self._form_page(400, _MSG_RESEND)
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            return self._send(413, _page(_form_body(owner.auth_url, _notice(_MSG_TOO_BIG))))
        raw = self.rfile.read(length)
        try:
            form = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=16)
        except (UnicodeDecodeError, ValueError):
            return self._form_page(400, _MSG_RESEND)
        token = (form.get("token") or [""])[0].strip()

        outcome = owner._offer(token)
        if outcome == "accepted":
            # Answer the phone first, then hand the token to the dialog, so the
            # dialog closing and the server stopping cannot cut this response.
            self._send(200, _page(_DONE_PAGE))
            owner._deliver()
        elif outcome == "locked":
            self._not_found()
        else:
            self._form_page(400, _MSG_BAD_TOKEN)

    def do_HEAD(self):
        self.do_GET()


class PairingServer:
    """One-shot pairing endpoint. Use start(), read ``url``, poll ``wait_for_token``, then stop()."""

    def __init__(self, auth_url, lifetime=LIFETIME_SECONDS, socket_timeout=SOCKET_TIMEOUT,
                 ports=PORT_RANGE, host="0.0.0.0", ip=None):
        self.auth_url = auth_url
        self.code = secrets.token_urlsafe(6)
        self._lifetime = lifetime
        self._socket_timeout = socket_timeout
        self._ports = ports
        self._host = host
        self._ip_override = ip
        self.port = None
        self.ip = None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._token = None
        self._pending = None
        self._locked = False
        self._bad_attempts = 0
        self._stopped = False
        self._started = False
        self._httpd = None
        self._thread = None
        self._timer = None

    # --- lifecycle -------------------------------------------------------
    def start(self):
        if self._started:
            raise RuntimeError("pairing server already started")
        self._started = True
        handler = type("_BoundHandler", (_Handler,), {"timeout": self._socket_timeout})
        httpd = None
        last_error = None
        for port in self._ports:
            try:
                httpd = _Server((self._host, port), handler)
            except OSError as exc:
                last_error = exc
                continue
            self.port = port
            break
        if httpd is None:
            raise OSError("no free pairing port (%s)" % (last_error,))
        httpd.owner = self
        self._httpd = httpd
        self.ip = self._ip_override or lan_ip()
        self._thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.2},
            name="8nime-pairing", daemon=True,
        )
        self._thread.start()
        self._timer = threading.Timer(self._lifetime, self.stop)
        self._timer.daemon = True
        self._timer.start()
        return self

    @property
    def url(self):
        """Pairing URL for the phone, or None when no LAN address is known."""
        if not self.ip or self.port is None:
            return None
        return "http://%s:%d/%s" % (self.ip, self.port, self.code)

    @property
    def stopped(self):
        return self._stopped

    def stop(self):
        """Shut the server down and release the port. Safe to call repeatedly."""
        with self._cond:
            if self._stopped:
                return
            self._stopped = True
            httpd, thread, timer = self._httpd, self._thread, self._timer
        if timer is not None:
            timer.cancel()
        if httpd is not None:
            try:
                if thread is not None and thread.is_alive():
                    httpd.shutdown()
            finally:
                httpd.server_close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        # Wake waiters only once the port is released, so they never see "stopped" early.
        with self._cond:
            self._cond.notify_all()

    def wait_for_token(self, timeout=None):
        """Block until a token arrives, the server stops, or timeout. Returns token or None."""
        with self._cond:
            self._cond.wait_for(lambda: self._token is not None or self._stopped, timeout)
            return self._token

    def get_token(self):
        with self._lock:
            return self._token

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.stop()
        return False

    # --- internals used by the request handler --------------------------
    def _path_matches(self, path):
        request_path = urlsplit(path).path
        return secrets.compare_digest(request_path.encode("utf-8"), ("/" + self.code).encode("utf-8"))

    def _is_locked(self):
        with self._lock:
            return self._locked or self._stopped

    def _offer(self, token):
        """Validate a posted token. Returns 'accepted', 'bad' or 'locked'."""
        with self._lock:
            if self._locked or self._stopped:
                return "locked"
            if _TOKEN_RE.fullmatch(token):
                # Mark used under the lock so two simultaneous posts cannot both win.
                # The token is published to waiters only after the response is sent.
                self._locked = True
                self._pending = token
                return "accepted"
            self._bad_attempts += 1
            if self._bad_attempts >= MAX_BAD_ATTEMPTS:
                self._locked = True
            return "bad"

    def _deliver(self):
        with self._cond:
            self._token = self._pending
            self._cond.notify_all()


def make_qr_png(url):
    """Write a QR PNG for ``url`` into special://temp and return its path, or None.

    Uses the optional script.module.pyqrcode (pure Python PNG writer, no PIL).
    A missing module or any failure just returns None, and the caller keeps the
    static QR image."""
    try:
        import pyqrcode
    except ImportError:
        return None
    try:
        import xbmcvfs
        path = xbmcvfs.translatePath("special://temp/8nime_pair_%s.png" % secrets.token_hex(4))
        pyqrcode.create(url, error="M").png(path, scale=12, quiet_zone=2)
        return path
    except Exception:
        return None
