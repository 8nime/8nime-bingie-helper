# -*- coding: utf-8 -*-
"""'Try another source': one-shot provider override, availability filter, play route
pass-through, and the play_alt action (single-provider notice, picker, cancel, unaired)."""
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import pytest

import default as default_mod
from resources.lib import identity, info_routes, playback
from resources.lib.info_routes import InfoHandler
from tests.kodi_stubs import xbmcgui, xbmcplugin


def _setting(value):
    return patch.object(playback.ADDON, "getSetting", return_value=value)


class TestProviderOverride:
    def test_override_wins_over_setting_for_that_call(self):
        with _setting("otaku"):
            assert playback.get_playback_key("watchnixtoons2") == playback.PLAYBACK_WATCHNIXTOONS2
            assert playback.get_playback_plugin("watchnixtoons2") == "plugin.video.watchnixtoons2"
            # The setting itself is untouched: a call without override still uses otaku.
            assert playback.get_playback_key() == playback.PLAYBACK_OTAKU

    def test_wnt2_alias_resolves_to_canonical_id(self):
        with _setting("otaku"):
            assert playback.get_playback_key("wnt2") == playback.PLAYBACK_WATCHNIXTOONS2

    def test_unknown_override_falls_back_to_setting(self):
        with _setting("fanime_f"):
            assert playback.get_playback_key("bogus") == playback.PLAYBACK_FANIME_F
            assert playback.get_playback_key("") == playback.PLAYBACK_FANIME_F

    def test_unknown_override_with_empty_setting_falls_back_to_default(self):
        with _setting(""):
            assert playback.get_playback_key("nope") == playback.PLAYBACK_OTAKU

    def test_play_episode_path_honours_override(self):
        with _setting("otaku"):
            path = playback.play_episode_path(
                21, 3, title="One Piece", provider="otaku_testing")
            assert path == "plugin://plugin.video.otaku.testing/play/21/3"
            wnt2 = playback.play_episode_path(21, 3, title="One Piece", provider="wnt2")
            assert wnt2.startswith("plugin://plugin.video.watchnixtoons2/")
            assert "searchType=series" in wnt2

    def test_play_movie_path_honours_override(self):
        with _setting("otaku"):
            path = playback.play_movie_path({"idMal": 199}, title="Spirited Away", provider="wnt2")
            assert path.startswith("plugin://plugin.video.watchnixtoons2/")
            assert "searchType=movies" in path

    def test_resolve_play_path_override_and_setting_unchanged(self):
        with _setting("otaku"):
            media = {"idMal": 21, "title": {"romaji": "One Piece"}, "format": "TV"}
            assert playback.resolve_play_path(media=media, episode=3, provider="fanime_f") == (
                "plugin://plugin.video.fanimef/?mode=8&url=search")
            assert playback.resolve_play_path(media=media, episode=3) == (
                "plugin://plugin.video.otaku/play/21/3")

    def test_resolve_play_path_unknown_override_uses_setting(self):
        with _setting("otaku"):
            assert playback.resolve_play_path(mal_id=21, episode=3, provider="bogus") == (
                "plugin://plugin.video.otaku/play/21/3")

    def test_helper_play_url_carries_provider(self):
        url = playback.helper_play_url(21, episode=3, provider="wnt2")
        assert dict(parse_qsl(urlsplit(url).query)) == {
            "info": "play", "mal_id": "21", "episode": "3", "provider": "wnt2"}

    def test_helper_play_url_without_provider_has_no_param(self):
        assert "provider" not in playback.helper_play_url(21, episode=3)


class TestAvailableProviders:
    def test_filters_by_addon_enabled_and_keeps_stable_order(self):
        enabled = {"plugin.video.fanimef", "plugin.video.otaku"}

        def cond(expr):
            return any(f"System.AddonIsEnabled({a})" == expr for a in enabled)

        with patch.object(playback.xbmc, "getCondVisibility", side_effect=cond) as check:
            out = playback.available_providers()
        assert out == [
            (playback.PLAYBACK_OTAKU, "Otaku"),
            (playback.PLAYBACK_FANIME_F, "FANime F"),
        ]
        checked = [c.args[0] for c in check.call_args_list]
        assert "System.AddonIsEnabled(plugin.video.otaku.testing)" in checked

    def test_none_installed_is_empty(self):
        with patch.object(playback.xbmc, "getCondVisibility", return_value=False):
            assert playback.available_providers() == []

    def test_order_is_fixed_regardless_of_check_order(self):
        with patch.object(playback.xbmc, "getCondVisibility", return_value=True):
            ids = [k for k, _ in playback.available_providers()]
        assert ids == [playback.PLAYBACK_OTAKU, playback.PLAYBACK_WATCHNIXTOONS2,
                       playback.PLAYBACK_FANIME_F, playback.PLAYBACK_OTAKU_TESTING]


class _RouteClient:
    def __init__(self, media):
        self._media = media

    def get_media(self, mal_id=None, anilist_id=None):
        return self._media

    def get_media_lean(self, mal_id=None, anilist_id=None):
        return self._media


MEDIA = {
    "idMal": 21, "id": 21001, "format": "TV", "episodes": 12, "status": "FINISHED",
    "title": {"romaji": "One Piece", "english": "One Piece"},
}


class TestPlayRouteProvider:
    def _run(self, monkeypatch, params, setting="otaku"):
        captured = {}
        real = playback.resolve_play_path

        def spy(**kw):
            captured.update(kw)
            return real(**kw)

        monkeypatch.setattr(info_routes, "resolve_play_path", spy)
        monkeypatch.setattr(info_routes, "log_missing_plugin", lambda *a, **kw: None)
        monkeypatch.setattr(xbmcplugin, "setResolvedUrl", lambda *a, **kw: None, raising=False)
        launched = []
        monkeypatch.setattr(info_routes.xbmc, "executebuiltin", lambda cmd: launched.append(cmd))
        h = InfoHandler(1, params)
        h.client = _RouteClient(dict(MEDIA))
        h._wnt2_play_item = lambda *a, **kw: None  # force the search-handoff branch
        with _setting(setting):
            h.play()
        return captured, launched

    def test_provider_param_passed_to_resolver(self, monkeypatch):
        captured, launched = self._run(monkeypatch, {
            "info": "play", "mal_id": "21", "episode": "3", "provider": "wnt2"})
        assert captured["provider"] == "wnt2"
        # WNT2 is a search handoff: the route opens its search, not the Otaku play URL.
        assert launched and "plugin.video.watchnixtoons2" in launched[0]

    def test_no_provider_param_passes_none(self, monkeypatch):
        captured, launched = self._run(monkeypatch, {
            "info": "play", "mal_id": "21", "episode": "3"}, setting="otaku")
        assert captured["provider"] is None
        # Otaku resolves via setResolvedUrl; no search window is opened (the only
        # executebuiltin is the resume bookkeeping from _record_watched).
        assert not [c for c in launched if "ActivateWindow" in c]

    def test_unknown_provider_param_is_ignored_for_setting(self, monkeypatch):
        captured, _ = self._run(monkeypatch, {
            "info": "play", "mal_id": "21", "episode": "3", "provider": "bogus"}, setting="otaku")
        assert captured["provider"] == "bogus"
        assert playback.resolve_play_path(mal_id=21, episode=3, provider="bogus") == (
            "plugin://plugin.video.otaku/play/21/3")


class _Dialog:
    notifications = []
    options = []
    choice = 0

    def notification(self, heading, message, icon="", time=5000, sound=True):
        _Dialog.notifications.append(message)

    def select(self, heading, options, **kwargs):
        _Dialog.options = list(options)
        return _Dialog.choice


@pytest.fixture
def dialog(monkeypatch):
    _Dialog.notifications = []
    _Dialog.options = []
    _Dialog.choice = 0
    monkeypatch.setattr(xbmcgui, "Dialog", _Dialog)
    launched = []
    monkeypatch.setattr(default_mod.xbmc, "executebuiltin", lambda cmd: launched.append(cmd))
    monkeypatch.setattr(default_mod, "AniListClient", lambda: _RouteClient(dict(MEDIA)))
    monkeypatch.setattr(identity, "resolve_mal_id", lambda args, client: 21)
    return launched


class TestPlayAlt:
    def test_single_provider_shows_notification_not_dialog(self, dialog, monkeypatch):
        monkeypatch.setattr(playback, "available_providers", lambda: [("otaku", "Otaku")])
        with _setting("otaku"):
            default_mod.play_alt({"tmdb_id": "1", "tmdb_type": "tv"})
        assert dialog == []
        assert _Dialog.options == []
        assert any("no other source" in m for m in _Dialog.notifications)

    def test_no_provider_installed_notifies(self, dialog, monkeypatch):
        monkeypatch.setattr(playback, "available_providers", lambda: [])
        default_mod.play_alt({"tmdb_id": "1"})
        assert dialog == []
        assert _Dialog.notifications

    def test_picker_marks_current_and_plays_chosen_provider(self, dialog, monkeypatch):
        monkeypatch.setattr(playback, "available_providers", lambda: [
            ("otaku", "Otaku"), ("fanime_f", "FANime F")])
        _Dialog.choice = 1
        with _setting("otaku"):
            default_mod.play_alt({"tmdb_id": "1", "tmdb_type": "tv"})
        assert _Dialog.options == ["Otaku (current)", "FANime F"]
        assert len(dialog) == 1
        cmd = dialog[0]
        assert cmd.startswith('PlayMedia("plugin://plugin.video.8nime.bingie.helper/')
        query = dict(parse_qsl(urlsplit(cmd[len('PlayMedia("'):-2]).query))
        # Episode 1: nothing watched, so the same pick as the Play button.
        assert query == {"info": "play", "mal_id": "21", "episode": "1", "provider": "fanime_f"}

    def test_cancel_does_nothing(self, dialog, monkeypatch):
        monkeypatch.setattr(playback, "available_providers", lambda: [
            ("otaku", "Otaku"), ("fanime_f", "FANime F")])
        _Dialog.choice = -1
        default_mod.play_alt({"tmdb_id": "1"})
        assert dialog == []

    def test_movie_plays_movie_url_without_episode(self, dialog, monkeypatch):
        monkeypatch.setattr(playback, "available_providers", lambda: [
            ("otaku", "Otaku"), ("watchnixtoons2", "WatchNixToons2")])
        _Dialog.choice = 1
        monkeypatch.setattr(default_mod, "AniListClient", lambda: _RouteClient(
            {"idMal": 21, "id": 9, "format": "MOVIE", "title": {"romaji": "Film"}}))
        default_mod.play_alt({"tmdb_id": "1", "tmdb_type": "movie"})
        query = dict(parse_qsl(urlsplit(dialog[0][len('PlayMedia("'):-2]).query))
        assert query.get("tmdb_type") == "movie"
        assert "episode" not in query
        assert query["provider"] == "watchnixtoons2"

    def test_unaired_title_notifies_and_skips_picker(self, dialog, monkeypatch):
        monkeypatch.setattr(default_mod, "AniListClient", lambda: _RouteClient({
            "idMal": 21, "id": 9, "format": "TV", "episodes": None, "status": "NOT_YET_RELEASED"}))
        monkeypatch.setattr(playback, "available_providers", lambda: pytest.fail("no picker when unaired"))
        default_mod.play_alt({"tmdb_id": "1"})
        assert dialog == []
        assert any("not aired" in m for m in _Dialog.notifications)

    def test_action_is_dispatched_from_main(self, monkeypatch):
        called = {}
        monkeypatch.setattr(default_mod, "play_alt", lambda args: called.update(args))
        monkeypatch.setattr(default_mod.sys, "argv", ["default.py", "action=play_alt", "tmdb_id=900101922"])
        default_mod.main()
        assert called.get("tmdb_id") == "900101922"
