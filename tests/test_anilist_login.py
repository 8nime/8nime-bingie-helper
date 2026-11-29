# -*- coding: utf-8 -*-
"""Tests for the helper-native AniList login orchestration (QR dialog + token)."""
import pytest

from resources.lib import anilist_login, api, auth


def _dialog_factory(proceed, token):
    class _Dlg:
        def __init__(self, *a, **k):
            self.proceed = proceed
            self.token = token

        def doModal(self):
            pass

    return _Dlg


class TestPromptLogin:
    def test_success_validates_and_saves(self, monkeypatch):
        monkeypatch.setattr(anilist_login, "AniListLoginDialog", _dialog_factory(True, "TKN"))
        monkeypatch.setattr(
            api, "validate_token",
            lambda t: {"id": 7, "name": "Neo"} if t == "TKN" else None,
        )
        saved = {}
        monkeypatch.setattr(auth, "set_anilist_token", lambda tok, name="": saved.update(token=tok, name=name))
        assert anilist_login.prompt_login() is True
        assert saved == {"token": "TKN", "name": "Neo"}

    def test_invalid_token_not_saved(self, monkeypatch):
        monkeypatch.setattr(anilist_login, "AniListLoginDialog", _dialog_factory(True, "BAD"))
        monkeypatch.setattr(api, "validate_token", lambda t: None)
        called = {}
        monkeypatch.setattr(auth, "set_anilist_token", lambda *a, **k: called.setdefault("saved", True))
        assert anilist_login.prompt_login() is False
        assert "saved" not in called

    def test_cancel_skips_validation_and_save(self, monkeypatch):
        monkeypatch.setattr(anilist_login, "AniListLoginDialog", _dialog_factory(False, ""))
        called = {}
        monkeypatch.setattr(api, "validate_token", lambda t: called.setdefault("validated", True))
        monkeypatch.setattr(auth, "set_anilist_token", lambda *a, **k: called.setdefault("saved", True))
        assert anilist_login.prompt_login() is False
        assert called == {}

    def test_whitespace_token_skips_validation(self, monkeypatch):
        monkeypatch.setattr(anilist_login, "AniListLoginDialog", _dialog_factory(True, "   "))
        called = {}
        monkeypatch.setattr(api, "validate_token", lambda t: called.setdefault("validated", True))
        assert anilist_login.prompt_login() is False
        assert called == {}


class TestLogout:
    def test_logout_when_logged_in(self, monkeypatch):
        monkeypatch.setattr(auth, "has_anilist_token", lambda: True)
        cleared = {}
        monkeypatch.setattr(auth, "clear_anilist_token", lambda: cleared.setdefault("done", True))
        assert anilist_login.logout() is True  # stub Dialog().yesno -> True
        assert cleared.get("done")

    def test_logout_when_not_logged_in(self, monkeypatch):
        monkeypatch.setattr(auth, "has_anilist_token", lambda: False)
        cleared = {}
        monkeypatch.setattr(auth, "clear_anilist_token", lambda: cleared.setdefault("done", True))
        assert anilist_login.logout() is False
        assert "done" not in cleared


class _Field:
    def __init__(self, text):
        self._text = text

    def getText(self):
        return self._text


def _make_dialog(monkeypatch, text):
    dlg = anilist_login.AniListLoginDialog("anilist_login.xml", "", "Default", "1080i")
    closed = {}
    monkeypatch.setattr(dlg, "getControl", lambda cid: _Field(text))
    monkeypatch.setattr(dlg, "close", lambda: closed.setdefault("closed", True))
    return dlg, closed


class TestDialogSubmit:
    def test_save_button_submits_token(self, monkeypatch):
        dlg, closed = _make_dialog(monkeypatch, "  TKN  ")
        dlg.onClick(1002)
        assert (dlg.proceed, dlg.token, closed) == (True, "TKN", {"closed": True})

    def test_ok_on_field_with_text_submits_like_save(self, monkeypatch):
        dlg, closed = _make_dialog(monkeypatch, "  TKN  ")
        dlg.onClick(1001)
        assert (dlg.proceed, dlg.token, closed) == (True, "TKN", {"closed": True})

    def test_ok_on_empty_field_does_not_submit(self, monkeypatch):
        dlg, closed = _make_dialog(monkeypatch, "   ")
        dlg.onClick(1001)
        assert dlg.proceed is False
        assert closed == {}

    def test_cancel_closes_without_proceeding(self, monkeypatch):
        dlg, closed = _make_dialog(monkeypatch, "TKN")
        dlg.onClick(1003)
        assert dlg.proceed is False
        assert closed == {"closed": True}


class TestDialogFocusXml:
    """The D-pad route 1001 -> Save -> Cancel must exist in the skin XML."""

    @staticmethod
    def _controls():
        import os
        import xml.etree.ElementTree as ET
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "resources", "skins", "Default", "1080i", "anilist_login.xml",
        )
        root = ET.parse(path).getroot()
        out = {}
        for el in root.iter("control"):
            if el.get("id"):
                out[el.get("id")] = el
        return out

    def _nav(self, cid, tag):
        el = self._controls()[cid].find(tag)
        return el.text if el is not None else None

    def test_field_moves_down_to_save(self):
        assert self._nav("1001", "ondown") == "1002"

    def test_save_and_cancel_navigation(self):
        assert self._nav("1002", "onup") == "1001"
        assert self._nav("1003", "onup") == "1001"
        assert self._nav("1002", "onright") == "1003"
        assert self._nav("1003", "onleft") == "1002"


class _FakePairingServer:
    """Stands in for pairing.PairingServer: optionally delivers a token, records stop()."""

    def __init__(self, token=None, url="http://192.168.1.5:8641/CODE", start_error=None):
        self._token = token
        self._url = url
        self._start_error = start_error
        self.stop_calls = 0
        self.stopped = False
        self.started = False

    def start(self):
        if self._start_error is not None:
            raise self._start_error
        self.started = True
        return self

    @property
    def url(self):
        return self._url

    def wait_for_token(self, timeout=None):
        if self._token is not None:
            return self._token
        return None

    def stop(self):
        self.stop_calls += 1
        self.stopped = True


def _install_pairing(monkeypatch, server):
    monkeypatch.setattr(anilist_login.pairing, "PairingServer", lambda **kw: server)
    monkeypatch.setattr(anilist_login.pairing, "make_qr_png", lambda url: None)


def _simulate_kodi_modal(monkeypatch):
    """Base doModal runs onInit, then waits for the pairing watcher (as Kodi's modal loop would)."""
    import xbmcgui

    def _modal(self):
        self.onInit()
        if self._pair_thread is not None:
            self._pair_thread.join(2)

    monkeypatch.setattr(xbmcgui.WindowXMLDialog, "doModal", _modal)


class _ApiStub:
    def __init__(self):
        self.calls = []


class TestPhonePairing:
    def test_phone_token_completes_login_end_to_end(self, monkeypatch):
        server = _FakePairingServer(token="PHONE_TOKEN")
        _install_pairing(monkeypatch, server)
        _simulate_kodi_modal(monkeypatch)
        monkeypatch.setattr(api, "validate_token",
                            lambda t: {"id": 1, "name": "Neo"} if t == "PHONE_TOKEN" else None)
        saved = {}
        monkeypatch.setattr(auth, "set_anilist_token", lambda tok, name="": saved.update(token=tok, name=name))

        class _NoopClient:
            def migrate_local_to_account(self):
                pass

            def sync_progress(self):
                pass

        monkeypatch.setattr(api, "AniListClient", _NoopClient)
        assert anilist_login.prompt_login() is True
        assert saved == {"token": "PHONE_TOKEN", "name": "Neo"}
        assert server.started and server.stop_calls == 1

    def test_pairing_sets_url_properties_and_stops_on_cancel(self, monkeypatch):
        server = _FakePairingServer(token=None)
        _install_pairing(monkeypatch, server)
        dlg = anilist_login.AniListLoginDialog("anilist_login.xml", "", "Default", "1080i")
        props = {}
        monkeypatch.setattr(dlg, "setProperty", lambda k, v: props.setdefault(k, v))
        monkeypatch.setattr(dlg, "setFocusId", lambda cid: None)
        closed = {}
        monkeypatch.setattr(dlg, "close", lambda: closed.setdefault("closed", True))
        dlg.onInit()
        assert props["pair_url"] == "http://192.168.1.5:8641/CODE"
        assert "qr_code" in props
        dlg.onClick(1003)  # Cancel
        dlg._stop_pairing()
        assert dlg.proceed is False
        assert server.stop_calls >= 1
        assert closed == {"closed": True}

    def test_qr_png_replaces_static_image_when_generated(self, monkeypatch):
        server = _FakePairingServer(token=None)
        monkeypatch.setattr(anilist_login.pairing, "PairingServer", lambda **kw: server)
        monkeypatch.setattr(anilist_login.pairing, "make_qr_png", lambda url: "/tmp/qr.png")
        dlg = anilist_login.AniListLoginDialog("anilist_login.xml", "", "Default", "1080i")
        props = {}
        monkeypatch.setattr(dlg, "setProperty", lambda k, v: props.__setitem__(k, v))
        monkeypatch.setattr(dlg, "setFocusId", lambda cid: None)
        dlg.onInit()
        assert props["qr_code"] == "/tmp/qr.png"
        dlg._stop_pairing()

    def test_server_start_failure_keeps_dialog_working(self, monkeypatch):
        server = _FakePairingServer(start_error=OSError("no ports"))
        _install_pairing(monkeypatch, server)
        dlg = anilist_login.AniListLoginDialog("anilist_login.xml", "", "Default", "1080i")
        props = {}
        monkeypatch.setattr(dlg, "setProperty", lambda k, v: props.__setitem__(k, v))
        monkeypatch.setattr(dlg, "setFocusId", lambda cid: None)
        closed = {}
        monkeypatch.setattr(dlg, "close", lambda: closed.setdefault("closed", True))
        monkeypatch.setattr(dlg, "getControl", lambda cid: _Field("  TKN  "))
        dlg.onInit()
        assert "pair_url" not in props
        assert props["qr_code"] == anilist_login._QR_IMAGE
        dlg.onClick(1002)
        assert (dlg.proceed, dlg.token, closed) == (True, "TKN", {"closed": True})

    def test_pairing_constructor_exception_keeps_dialog_working(self, monkeypatch):
        def _boom(**kw):
            raise RuntimeError("nope")

        monkeypatch.setattr(anilist_login.pairing, "PairingServer", _boom)
        dlg = anilist_login.AniListLoginDialog("anilist_login.xml", "", "Default", "1080i")
        monkeypatch.setattr(dlg, "setProperty", lambda k, v: None)
        monkeypatch.setattr(dlg, "setFocusId", lambda cid: None)
        dlg.onInit()
        assert dlg._pairing is None

    def test_server_stopped_on_exception_in_modal(self, monkeypatch):
        import xbmcgui
        server = _FakePairingServer(token=None)
        _install_pairing(monkeypatch, server)

        def _boom(self):
            self.onInit()
            raise RuntimeError("modal failed")

        monkeypatch.setattr(xbmcgui.WindowXMLDialog, "doModal", _boom)
        dlg = anilist_login.AniListLoginDialog("anilist_login.xml", "", "Default", "1080i")
        monkeypatch.setattr(dlg, "setProperty", lambda k, v: None)
        monkeypatch.setattr(dlg, "setFocusId", lambda cid: None)
        with pytest.raises(RuntimeError):
            dlg.doModal()
        assert server.stop_calls == 1

    def test_expired_pairing_shows_notice(self, monkeypatch):
        server = _FakePairingServer(token=None)
        server.stopped = True  # lifetime ended without a token
        dlg = anilist_login.AniListLoginDialog("anilist_login.xml", "", "Default", "1080i")
        props = {}
        monkeypatch.setattr(dlg, "setProperty", lambda k, v: props.__setitem__(k, v))
        import threading
        dlg._watch_pairing(server, threading.Event())
        assert "expired" in props.get("pair_url", "").lower()
        assert dlg.proceed is False

    def test_xml_has_pairing_labels_and_keeps_controls(self):
        import os
        import xml.etree.ElementTree as ET
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "resources", "skins", "Default", "1080i", "anilist_login.xml",
        )
        root = ET.parse(path).getroot()
        texts = [el.text or "" for el in root.iter("label")]
        assert any("Scan with your phone to log in" in t for t in texts)
        assert any("or paste a token below" in t for t in texts)
        assert any("Window().Property(pair_url)" in t for t in texts)
        assert any("Window().Property(qr_code)" in t for t in [el.text or "" for el in root.iter("texture")])
        ids = {el.get("id") for el in root.iter("control") if el.get("id")}
        assert {"1001", "1002", "1003"} <= ids
