# -*- coding: utf-8 -*-
"""Tests for the helper-native AniList login orchestration (QR dialog + token)."""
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
