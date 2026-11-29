# -*- coding: utf-8 -*-
"""Tests for the auto-advance tracker: Otaku play-URL parsing, the Player callbacks, and
the per-episode tracker body (service._track_episode). No Kodi: the xbmc stub provides
the playback timeline and playlist (see tests/kodi_stubs/xbmc.py)."""
import threading

import pytest
import xbmc

import service
from resources.lib import progress, resume

OTAKU_PLAY = "plugin://plugin.video.otaku/play/40748/5"


@pytest.fixture(autouse=True)
def _playlist_isolation(monkeypatch):
    xbmc._set_playlist([], -1)
    xbmc._set_playback([])
    # Tracker threads run synchronously in these tests: no real POLL_SECS waits.
    monkeypatch.setattr(resume, "POLL_SECS", 0)
    yield
    xbmc._set_playlist([], -1)
    xbmc._set_playback([])


class TestParseOtakuPlayUrl:
    @pytest.mark.parametrize("url", [
        # Playlist items built by player.build_playlist -> control.xbmc_add_dir -> addon_url.
        "plugin://plugin.video.otaku/play/40748/5",
        # Same route with the query string the Play route / RunPlugin paths carry.
        "plugin://plugin.video.otaku/play/40748/5?source_select=true&rating=x",
        # WatchlistFlavorBase "next episode" items use the same `play/<mal>/<ep>` form.
        "plugin://plugin.video.otaku/play/40748/12",
    ])
    def test_parses_play_shapes(self, url):
        mal, ep = service.parse_otaku_play_url(url)
        assert mal == 40748
        assert ep in (5, 12)

    def test_parses_mal_and_episode_exactly(self):
        assert service.parse_otaku_play_url(OTAKU_PLAY) == (40748, 5)

    @pytest.mark.parametrize("url", [
        None,
        "",
        "http://example.invalid/stream.mp4",                          # resolved stream, not a plugin URL
        "plugin://plugin.video.youtube/play/?video_id=abc123",         # trailers
        "plugin://plugin.video.otaku/playback_options/40748/5",        # context menu route
        "plugin://plugin.video.otaku/marked_as_watched/40748/5",
        "plugin://plugin.video.otaku/watchlist_to_ep/123/4",
        "plugin://plugin.video.otaku/play/40748",                      # missing episode
        "plugin://plugin.video.otaku/play/40748/5/extra",
        "plugin://plugin.video.otaku/play/40748/x",
        "plugin://plugin.video.otaku/play/40748/0",                    # episodes start at 1
        "plugin://plugin.video.otaku/play_movie/40748/",
    ])
    def test_rejects_non_episode_urls(self, url):
        assert service.parse_otaku_play_url(url) is None


class TestAutoPlayTrackerCallbacks:
    def _tracker(self, monkeypatch):
        tracker = service.AutoPlayTracker()
        started = []
        monkeypatch.setattr(tracker, "_start_tracking", lambda m, e, p: started.append((m, e, p)))
        return tracker, started

    def test_position_zero_is_never_tracked(self, monkeypatch):
        # Slot 0 is the babysitter's episode: even a valid Otaku URL there is ignored.
        xbmc._set_playlist([OTAKU_PLAY], 0)
        tracker, started = self._tracker(monkeypatch)
        tracker.onAVStarted()
        assert started == []

    def test_non_otaku_path_is_ignored(self, monkeypatch):
        xbmc._set_playlist(["http://x/a.mp4", "http://x/b.mp4", "http://x/c.mp4"], 2)
        tracker, started = self._tracker(monkeypatch)
        tracker.onAVStarted()
        assert started == []

    def test_auto_advanced_otaku_slot_is_tracked(self, monkeypatch):
        xbmc._set_playlist(["plugin://plugin.video.otaku/play/40748/4", OTAKU_PLAY], 1)
        tracker, started = self._tracker(monkeypatch)
        tracker.onAVStarted()
        assert started == [(40748, 5, 1)]

    def test_unexpected_playlist_error_is_swallowed(self, monkeypatch):
        class Broken:
            def __init__(self, *a):
                raise RuntimeError("no playlist")

        monkeypatch.setattr(xbmc, "PlayList", Broken)
        tracker, started = self._tracker(monkeypatch)
        tracker.onAVStarted()  # must not raise on the Player callback thread
        assert started == []

    def test_stop_and_end_wake_running_trackers(self, monkeypatch):
        tracker, _ = self._tracker(monkeypatch)
        waker = threading.Event()
        tracker._wakers.add(waker)
        tracker.onPlayBackStopped()
        assert waker.is_set()
        waker.clear()
        tracker.onPlayBackEnded()
        assert waker.is_set()


class TestTrackEpisode:
    def test_auto_advanced_episode_is_finalized_under_its_own_episode(self, monkeypatch):
        monkeypatch.setattr(service, "_anilist_for_mal", lambda mal: 101922)
        # Playing slot 1 (episode 5); the next slot starts at the 3rd frame.
        xbmc._set_playback([(100, 1400, 1), (200, 1400, 1), (3, 1400, 2)])
        result = service._track_episode(40748, 5, 1, threading.Event())
        assert result == (101922, "advanced")
        point = resume.get(101922)
        assert point["ep"] == 5 and point["pos"] == 200

    def test_finished_episode_is_marked_watched(self, monkeypatch):
        monkeypatch.setattr(service, "_anilist_for_mal", lambda mal: 101922)
        xbmc._set_playback([(1300, 1400, 1), (1390, 1400, 1)])
        service._track_episode(40748, 5, 1, threading.Event())
        assert progress.is_watched(101922, 5) is True
        assert resume.get(101922) is None

    def test_session_token_is_written_for_the_episode(self, monkeypatch):
        monkeypatch.setattr(service, "_anilist_for_mal", lambda mal: 101922)
        xbmc._set_playback([(100, 1400, 1), (200, 1400, 1)])
        service._track_episode(40748, 5, 1, threading.Event())
        assert resume._read_session().startswith("101922:5:")

    def test_superseded_tracker_does_not_clobber(self, monkeypatch):
        monkeypatch.setattr(service, "_anilist_for_mal", lambda mal: 101922)
        resume.set_point(101922, 4, 500.0, 1400.0)
        xbmc._set_playback([(100, 1400, 1), (200, 1400, 1)])
        monkeypatch.setattr(resume, "_read_session", lambda: "a-newer-play")
        assert service._track_episode(40748, 5, 1, threading.Event()) is None
        assert resume.get(101922)["pos"] == 500.0

    def test_unsampled_advance_keeps_existing_resume_point(self, monkeypatch):
        # Kodi moved on before the first sample (slow lookup): nothing may be cleared.
        monkeypatch.setattr(service, "_anilist_for_mal", lambda mal: 101922)
        resume.set_point(101922, 4, 500.0, 1400.0)
        xbmc._set_playback([(3, 1400, 2)])
        assert service._track_episode(40748, 5, 1, threading.Event()) is None
        assert resume.get(101922)["pos"] == 500.0

    def test_unknown_show_records_nothing(self, monkeypatch):
        monkeypatch.setattr(service, "_anilist_for_mal", lambda mal: None)
        xbmc._set_playback([(100, 1400, 1), (200, 1400, 1)])
        assert service._track_episode(40748, 5, 1, threading.Event()) is None
        assert resume.get(101922) is None


class TestAnilistForMal:
    def test_local_progress_store_wins_without_network(self, monkeypatch):
        progress.mark_watched(555, 40748, 1)

        class NoNetwork:
            def __init__(self):
                raise AssertionError("must not touch AniList when the local store knows the show")

        monkeypatch.setattr(service, "AniListClient", NoNetwork)
        assert service._anilist_for_mal(40748) == 555

    def test_falls_back_to_one_lean_lookup(self, monkeypatch):
        class FakeClient:
            def get_media_lean(self, mal_id=None):
                assert mal_id == 99999
                return {"id": 777}

        monkeypatch.setattr(service, "AniListClient", FakeClient)
        assert service._anilist_for_mal(99999) == 777

    def test_lookup_failure_returns_none(self, monkeypatch):
        class Boom:
            def get_media_lean(self, mal_id=None):
                raise RuntimeError("offline")

        monkeypatch.setattr(service, "AniListClient", Boom)
        assert service._anilist_for_mal(99999) is None


class TestPlayingMatches:
    def _labels(self, monkeypatch, labels):
        monkeypatch.setattr(service.xbmc, "getInfoLabel", lambda k: labels.get(k, ""), raising=False)

    def test_matching_plugin_path(self, monkeypatch):
        self._labels(monkeypatch, {"Player.Filenameandpath": "plugin://plugin.video.otaku/play/40748/5"})
        assert service._playing_matches((40748, 5)) is True

    def test_other_plugin_path_is_rejected(self, monkeypatch):
        self._labels(monkeypatch, {"Player.Filenameandpath": "plugin://plugin.video.youtube/play/?video_id=x"})
        assert service._playing_matches((40748, 5)) is False

    def test_stale_episode_label_is_rejected(self, monkeypatch):
        self._labels(monkeypatch, {"Player.Filenameandpath": "https://cdn/x.m3u8", "VideoPlayer.Episode": "2"})
        assert service._playing_matches((40748, 5)) is False

    def test_unknown_is_allowed(self, monkeypatch):
        self._labels(monkeypatch, {})
        assert service._playing_matches((40748, 5)) is True
