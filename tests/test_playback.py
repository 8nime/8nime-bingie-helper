# -*- coding: utf-8 -*-
"""Playback provider selection / routing tests."""
from unittest.mock import patch

from resources.lib import playback


class TestProviderIds:
    def test_fanimef_real_id(self):
        # Regression: was plugin.video.fanime_f (nonexistent) and dead-ended.
        assert playback.PLUGIN_IDS[playback.PLAYBACK_FANIME_F] == "plugin.video.fanimef"

    def test_watchnixtoons2_id(self):
        assert playback.PLUGIN_IDS[playback.PLAYBACK_WATCHNIXTOONS2] == "plugin.video.watchnixtoons2"

    def test_otaku_id(self):
        assert playback.PLUGIN_IDS[playback.PLAYBACK_OTAKU] == "plugin.video.otaku"


class TestDefaultProvider:
    def test_empty_setting_defaults_to_otaku(self):
        with patch.object(playback.ADDON, "getSetting", return_value=""):
            assert playback.get_playback_key() == playback.PLAYBACK_OTAKU
            assert playback.get_playback_plugin() == "plugin.video.otaku"

    def test_invalid_setting_falls_back_to_otaku(self):
        with patch.object(playback.ADDON, "getSetting", return_value="bogus"):
            assert playback.get_playback_key() == playback.PLAYBACK_OTAKU

    def test_otaku_testing_uses_otaku_routes(self):
        assert playback.PLUGIN_IDS[playback.PLAYBACK_OTAKU_TESTING] == "plugin.video.otaku.testing"
        with patch.object(playback.ADDON, "getSetting", return_value="otaku_testing"):
            assert playback.play_episode_path(21, 3) == "plugin://plugin.video.otaku.testing/play/21/3"
            assert playback.play_movie_path({"idMal": 199}) == "plugin://plugin.video.otaku.testing/play_movie/199/"

    def test_explicit_setting_wins(self):
        with patch.object(playback.ADDON, "getSetting", return_value="fanime_f"):
            assert playback.get_playback_key() == playback.PLAYBACK_FANIME_F
            assert playback.get_playback_plugin() == "plugin.video.fanimef"


class TestFanimeSearchRoute:
    def test_route_is_keyboard_search(self):
        # fanimef has no query param; mode=8 needs a non-empty url or it falls to
        # the main menu, and mode=search crashed it (int("search")).
        assert playback._fanime_search("Some Title") == (
            "plugin://plugin.video.fanimef/?mode=8&url=search"
        )


class TestPlayMoviePath:
    def test_otaku_movie_uses_play_movie_route(self):
        with patch.object(playback.ADDON, "getSetting", return_value="otaku"):
            path = playback.play_movie_path({"idMal": 199}, title="Spirited Away")
        assert path == "plugin://plugin.video.otaku/play_movie/199/"


class TestEpisodeUnaired:
    """Unaired titles/episodes must not resolve to an Otaku URL (dead Play)."""

    def test_not_yet_released_is_unaired(self):
        assert playback.episode_unaired({"status": "NOT_YET_RELEASED"}) is True
        assert playback.episode_unaired({"status": "NOT_YET_RELEASED"}, 1) is True

    def test_releasing_episode_before_next_airing_is_aired(self):
        media = {"status": "RELEASING", "nextAiringEpisode": {"episode": 8, "airingAt": 2_000_000_000}}
        assert playback.episode_unaired(media, 7, now=1_000_000_000) is False

    def test_next_episode_in_future_is_unaired(self):
        media = {"status": "RELEASING", "nextAiringEpisode": {"episode": 1, "airingAt": 2_000_000_000}}
        assert playback.episode_unaired(media, 1, now=1_000_000_000) is True

    def test_stale_airing_time_is_treated_as_aired(self):
        media = {"status": "RELEASING", "nextAiringEpisode": {"episode": 1, "airingAt": 1_000_000_000}}
        assert playback.episode_unaired(media, 1, now=2_000_000_000) is False

    def test_no_episode_on_releasing_title_is_not_unaired(self):
        media = {"status": "RELEASING", "nextAiringEpisode": {"episode": 1, "airingAt": 2_000_000_000}}
        assert playback.episode_unaired(media, None, now=1_000_000_000) is False

    def test_missing_media_is_not_unaired(self):
        assert playback.episode_unaired(None, 1) is False

    def test_next_airing_at(self):
        assert playback.next_airing_at({"nextAiringEpisode": {"airingAt": 123}}) == 123
        assert playback.next_airing_at({"nextAiringEpisode": None}) is None
        assert playback.next_airing_at({}) is None


class TestResolvePlayPathUnaired:
    def test_unaired_episode_resolves_to_none(self):
        media = {"idMal": 59193, "status": "NOT_YET_RELEASED", "format": "TV"}
        with patch.object(playback.ADDON, "getSetting", return_value="otaku"):
            assert playback.resolve_play_path(media=media, mal_id=59193, episode=1) is None

    def test_unaired_movie_resolves_to_none(self):
        media = {"idMal": 199, "status": "NOT_YET_RELEASED", "format": "MOVIE"}
        with patch.object(playback.ADDON, "getSetting", return_value="otaku"):
            assert playback.resolve_play_path(media=media, mal_id=199, is_movie=True) is None

    def test_aired_episode_still_resolves_to_otaku(self):
        media = {"idMal": 40748, "status": "RELEASING",
                 "nextAiringEpisode": {"episode": 8, "airingAt": 2_000_000_000}}
        with patch.object(playback.ADDON, "getSetting", return_value="otaku"):
            with patch.object(playback.time, "time", return_value=1_000_000_000):
                path = playback.resolve_play_path(media=media, mal_id=40748, episode=7)
        assert path == "plugin://plugin.video.otaku/play/40748/7"

