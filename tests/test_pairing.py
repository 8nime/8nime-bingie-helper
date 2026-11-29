# -*- coding: utf-8 -*-
"""Tests for the phone pairing server (loopback sockets only, no Kodi)."""
import socket
import sys
import time
import types
import urllib.error
import urllib.parse
import urllib.request

import pytest

from resources.lib import pairing

AUTH_URL = "https://armkai.example.test/api/anilist"
GOOD_TOKEN = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0" + "uV.w-x_y~z+/=" * 3  # 80 chars, allowed set


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _port_is_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


@pytest.fixture
def make_server():
    servers = []

    def _make(**kwargs):
        base = _free_port()
        kwargs.setdefault("ports", range(base, base + 5))
        kwargs.setdefault("host", "127.0.0.1")
        kwargs.setdefault("ip", "127.0.0.1")
        server = pairing.PairingServer(auth_url=AUTH_URL, **kwargs)
        servers.append(server)
        return server.start()

    yield _make
    for server in servers:
        server.stop()


def _request(method, url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _post_token(server, token, path=None):
    body = urllib.parse.urlencode({"token": token}).encode("utf-8")
    url = "http://127.0.0.1:%d%s" % (server.port, path or "/" + server.code)
    return _request("POST", url, data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Content-Length": str(len(body)),
    })


def _get(server, path=None):
    return _request("GET", "http://127.0.0.1:%d%s" % (server.port, path or "/" + server.code))


class TestLifecycle:
    def test_start_binds_and_url_contains_code(self, make_server):
        server = make_server()
        assert server.port in range(server.port, server.port + 5)
        assert server.url == "http://127.0.0.1:%d/%s" % (server.port, server.code)
        assert len(server.code) >= 8
        assert not _port_is_free(server.port)

    def test_stop_releases_port_and_is_idempotent(self, make_server):
        server = make_server()
        port = server.port
        server.stop()
        assert server.stopped
        assert _port_is_free(port)
        server.stop()  # second call must not raise or hang
        assert _port_is_free(port)

    def test_context_manager_releases_port(self):
        base = _free_port()
        with pairing.PairingServer(auth_url=AUTH_URL, ports=range(base, base + 3),
                                   host="127.0.0.1", ip="127.0.0.1").start() as server:
            port = server.port
        assert _port_is_free(port)

    def test_first_free_port_is_used(self):
        base = _free_port()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", base))
            blocker.listen(1)
            server = pairing.PairingServer(auth_url=AUTH_URL, ports=range(base, base + 3),
                                           host="127.0.0.1", ip="127.0.0.1").start()
            try:
                assert server.port == base + 1
            finally:
                server.stop()

    def test_no_free_port_raises(self):
        base = _free_port()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", base))
            blocker.listen(1)
            server = pairing.PairingServer(auth_url=AUTH_URL, ports=range(base, base + 1),
                                           host="127.0.0.1", ip="127.0.0.1")
            with pytest.raises(OSError):
                server.start()

    def test_url_is_none_without_lan_address(self, monkeypatch):
        monkeypatch.setattr(pairing, "lan_ip", lambda: None)
        base = _free_port()
        server = pairing.PairingServer(auth_url=AUTH_URL, ports=range(base, base + 3), host="127.0.0.1")
        server.start()
        try:
            assert server.url is None
        finally:
            server.stop()

    def test_lifetime_auto_shutdown_releases_port(self):
        base = _free_port()
        server = pairing.PairingServer(auth_url=AUTH_URL, lifetime=0.2, ports=range(base, base + 3),
                                       host="127.0.0.1", ip="127.0.0.1").start()
        port = server.port
        assert server.wait_for_token(timeout=5) is None
        assert server.stopped
        assert _port_is_free(port)


class TestPages:
    def test_get_with_right_code_serves_page(self, make_server):
        server = make_server()
        status, body = _get(server)
        assert status == 200
        assert "Get my token" in body
        assert 'href="%s"' % AUTH_URL in body
        assert "<form" in body and 'name="token"' in body
        assert "http://" not in body.replace(AUTH_URL, "")  # no external assets

    def test_get_with_wrong_code_is_404(self, make_server):
        server = make_server()
        status, body = _get(server, path="/not-the-code")
        assert status == 404
        assert "Get my token" not in body

    def test_root_and_prefix_paths_are_404(self, make_server):
        server = make_server()
        assert _get(server, path="/")[0] == 404
        assert _get(server, path="/" + server.code + "x")[0] == 404

    def test_page_headers_protect_the_code(self, make_server):
        server = make_server()
        req = urllib.request.Request("http://127.0.0.1:%d/%s" % (server.port, server.code))
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.headers["Referrer-Policy"] == "no-referrer"
            assert resp.headers["Cache-Control"] == "no-store"


class TestTokenPost:
    def test_valid_token_accepted_once(self, make_server):
        server = make_server()
        status, body = _post_token(server, GOOD_TOKEN)
        assert status == 200
        assert "Connected" in body
        assert server.wait_for_token(timeout=2) == GOOD_TOKEN
        assert server.get_token() == GOOD_TOKEN
        # Single use: a second post (valid or not) is refused.
        assert _post_token(server, GOOD_TOKEN)[0] == 404
        assert _post_token(server, "B" * 60)[0] == 404
        assert _get(server)[0] == 404

    def test_token_is_stripped(self, make_server):
        server = make_server()
        assert _post_token(server, "  " + GOOD_TOKEN + "\n")[0] == 200
        assert server.wait_for_token(timeout=2) == GOOD_TOKEN

    @pytest.mark.parametrize("token", [
        "short-token",                 # under 40 characters
        "x" * 39,
        "a b" * 30,                    # space inside
        "<script>alert(1)</script>" + "a" * 40,
        "tokén" + "a" * 60,       # non ASCII
        "",
    ])
    def test_invalid_tokens_rejected_400(self, make_server, token):
        server = make_server()
        status, body = _post_token(server, token)
        assert status == 400
        assert "<script>" not in body
        assert server.get_token() is None

    def test_overlong_token_rejected(self, make_server):
        server = make_server()
        status, _ = _post_token(server, "a" * (pairing.TOKEN_MAX_LEN + 1))
        assert status == 400
        assert server.get_token() is None

    def test_oversized_body_rejected_413(self, make_server):
        server = make_server()
        body = urllib.parse.urlencode({"token": "a" * 9000}).encode("utf-8")
        status, _ = _request("POST", "http://127.0.0.1:%d/%s" % (server.port, server.code), data=body,
                             headers={"Content-Length": str(len(body))})
        assert status == 413
        assert server.get_token() is None

    def test_missing_field_rejected(self, make_server):
        server = make_server()
        status, _ = _request("POST", "http://127.0.0.1:%d/%s" % (server.port, server.code),
                             data=b"other=1", headers={"Content-Length": "7"})
        assert status == 400

    def test_still_running_after_bad_input(self, make_server):
        server = make_server()
        assert _post_token(server, "nope")[0] == 400
        assert _post_token(server, GOOD_TOKEN)[0] == 200
        assert server.wait_for_token(timeout=2) == GOOD_TOKEN

    def test_too_many_bad_attempts_locks_pairing(self, make_server, monkeypatch):
        monkeypatch.setattr(pairing, "MAX_BAD_ATTEMPTS", 3)
        server = make_server()
        for _ in range(3):
            assert _post_token(server, "bad")[0] == 400
        assert _post_token(server, GOOD_TOKEN)[0] == 404
        assert server.get_token() is None

    def test_wait_for_token_times_out_without_token(self, make_server):
        server = make_server()
        started = time.monotonic()
        assert server.wait_for_token(timeout=0.2) is None
        assert time.monotonic() - started < 3
        assert not server.stopped

    def test_idle_connection_is_dropped_by_socket_timeout(self, make_server):
        server = make_server(socket_timeout=0.3)
        with socket.create_connection(("127.0.0.1", server.port), timeout=5) as sock:
            # Send nothing: the server must give up on the connection itself.
            assert sock.recv(1) == b""
        assert _get(server)[0] == 200  # and keeps serving others


class TestSecrecy:
    def test_token_and_code_never_logged(self, make_server, monkeypatch, capsys):
        import xbmc
        logged = []
        monkeypatch.setattr(xbmc, "log", lambda msg, level=0: logged.append(str(msg)))
        server = make_server()
        code = server.code
        _get(server)
        _post_token(server, "junk<" + "q" * 10)
        assert _post_token(server, GOOD_TOKEN)[0] == 200
        _get(server, path="/wrong-code")
        captured = capsys.readouterr()
        output = "".join(logged) + captured.out + captured.err
        assert GOOD_TOKEN not in output
        assert code not in output
        assert "junk" not in output

    def test_bad_token_not_echoed(self, make_server):
        server = make_server()
        status, body = _post_token(server, "<b>evil-" + "z" * 50 + "</b>")
        assert status == 400
        assert "evil-" not in body


class TestHelpers:
    def test_lan_ip_prefers_kodi_api(self, monkeypatch):
        fake_xbmc = types.ModuleType("xbmc")
        fake_xbmc.getIPAddress = lambda: "192.168.1.20"
        monkeypatch.setitem(sys.modules, "xbmc", fake_xbmc)
        assert pairing.lan_ip() == "192.168.1.20"

    def test_lan_ip_rejects_unspecified_kodi_value(self, monkeypatch):
        fake_xbmc = types.ModuleType("xbmc")
        fake_xbmc.getIPAddress = lambda: "0.0.0.0"
        monkeypatch.setitem(sys.modules, "xbmc", fake_xbmc)
        ip = pairing.lan_ip()
        assert ip is None or (ip != "0.0.0.0" and not ip.startswith("127."))

    def test_lan_ip_udp_fallback_returns_usable_or_none(self, monkeypatch):
        monkeypatch.delitem(sys.modules, "xbmc", raising=False)
        monkeypatch.setitem(sys.modules, "xbmc", types.ModuleType("xbmc"))  # no getIPAddress
        ip = pairing.lan_ip()
        assert ip is None or (ip.count(".") == 3 and not ip.startswith(("0.", "127.")))

    def test_qr_without_module_returns_none(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "pyqrcode", None)  # forces ImportError
        assert pairing.make_qr_png("http://192.168.1.2:8641/abc") is None

    def test_qr_writes_png_with_module(self, monkeypatch, tmp_path):
        calls = {}

        class _Code:
            def png(self, path, scale=1, quiet_zone=4, **_):
                calls["path"] = path
                open(path, "wb").write(b"\x89PNG")

        fake = types.ModuleType("pyqrcode")
        fake.create = lambda url, error="H": calls.update(url=url, error=error) or _Code()
        fake_vfs = types.ModuleType("xbmcvfs")
        fake_vfs.translatePath = lambda p: str(tmp_path / p.split("/")[-1])
        monkeypatch.setitem(sys.modules, "pyqrcode", fake)
        monkeypatch.setitem(sys.modules, "xbmcvfs", fake_vfs)
        path = pairing.make_qr_png("http://192.168.1.2:8641/abc")
        assert path and path.endswith(".png")
        assert calls["url"] == "http://192.168.1.2:8641/abc"
        assert open(path, "rb").read() == b"\x89PNG"
