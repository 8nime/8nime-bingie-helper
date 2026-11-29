# -*- coding: utf-8 -*-
"""Local-first favourites: instant local state + a background queue that reconciles with AniList."""
from unittest.mock import MagicMock

import pytest

import service
from resources.lib import api, favorites


@pytest.fixture(autouse=True)
def _clean():
    favorites._save({"items": {}, "queue": [], "pinned": {}, "ratings": {}})
    yield
    favorites._save({"items": {}, "queue": [], "pinned": {}, "ratings": {}})


@pytest.fixture
def client(monkeypatch):
    c = api.AniListClient()
    c.has_token = MagicMock(return_value=True)
    c.get_media_lean = MagicMock(return_value={"id": 99, "idMal": 5, "format": "TV"})
    c._entry = MagicMock(return_value=None)
    c._post = MagicMock(side_effect=AssertionError("network on the UI path"))
    return c


class TestQueue:
    def test_last_write_wins_per_kind_and_reset_supersedes(self):
        favorites.set_favorite(99, 5, True); favorites.set_favorite(99, 5, False)
        favorites.set_rating(99, 5, "like", 85.0)
        q = favorites._load()["queue"]
        assert [(j["op"], j["value"]) for j in q] == [("fav", False), ("score", 85.0)]
        favorites.reset(99, 5)
        assert [j["op"] for j in favorites._load()["queue"]] == ["reset"]

    def test_failed_jobs_back_off_and_keep_the_local_state(self):
        favorites.set_favorite(99, 5, True)
        job = favorites.next_due()
        favorites.failed(job, now=1000.0)
        assert favorites.next_due(now=1000.0) is None                      # not due yet
        assert favorites.next_due(now=1000.0 + 31) is not None             # due after the first backoff
        assert favorites.local_favorite(99) is True                        # the local favourite stays

    def test_done_clears_the_override_only_when_nothing_else_is_queued(self):
        favorites.set_favorite(99, 5, True); favorites.set_rating(99, 5, "like", 85.0)
        favorites.done(favorites.next_due())
        assert favorites.local_favorite(99) is True                        # score job still pending
        favorites.done(favorites.next_due())
        assert favorites.local_favorite(99) is None and favorites.pending() == 0


class TestLocalFirstActions:
    def test_toggle_is_instant_and_never_touches_the_network(self, client):
        assert client.save_media_score(5, "favorites") == (True, "added")
        assert favorites.local_favorite(99) is True
        assert client.save_media_score(5, "favorites") == (True, "removed")
        assert favorites.local_favorite(99) is False

    def test_like_adds_to_favourites_and_dislike_removes(self, client):
        assert client.save_media_score(5, "like") == (True, "like")
        assert favorites.local_favorite(99) is True and favorites.local_rating(99) == "like"
        assert client.save_media_score(5, "dislike") == (True, "dislike")
        assert favorites.local_favorite(99) is False and favorites.local_rating(99) == "dislike"

    def test_list_state_shows_the_local_decision_over_anilists(self, client):
        client._server_list_state = MagicMock(return_value={"planning": False, "rating": ""})
        client.save_media_score(5, "like")
        assert client.list_state(99) == {"planning": True, "rating": "like"}

    def test_my_list_merges_local_adds_and_removals(self, client):
        client._list_entries = MagicMock(return_value=[{"media": {"id": 1}}, {"media": {"id": 2}}])
        client.get_media_many = MagicMock(return_value={77: {"id": 77}})
        favorites.set_favorite(2, 20, False)          # removed locally
        favorites.set_favorite(77, 770, True)         # added locally, not on AniList yet
        media, has_next = client.watchlist()
        assert [m["id"] for m in media] == [77, 1] and has_next is False

    def test_not_logged_in_stays_local(self, client):
        # No AniList account: the like is kept on this device only, nothing is queued or sent.
        client.has_token = MagicMock(return_value=False)
        assert client.save_media_score(5, "like") == (True, "like")
        assert favorites.local_rating(99) == "like"
        assert favorites.pending() == 0


class TestBackgroundSync:
    def test_service_sends_jobs_in_the_background_and_retries_failures(self, monkeypatch):
        favorites.set_favorite(99, 5, True)
        sent = []

        class C:
            def process_job(self, job):
                sent.append(job["op"]); return len(sent) > 1        # first attempt fails

        assert service.process_one_favorite(C()) is False           # failure -> backoff, local stays
        assert favorites.local_favorite(99) is True and favorites.next_due() is None
        monkeypatch.setattr(favorites.time, "time", lambda: 10 ** 10)   # time passes
        assert service.process_one_favorite(C()) is True             # retried and accepted
        assert favorites.pending() == 0 and favorites.local_favorite(99) is None
        assert service.process_one_favorite(C()) is None             # queue drained

    def test_process_job_adds_and_removes_planning_entries(self, client):
        # no entry -> PLANNING saved; then a PLANNING entry with progress 0 and score 0 -> deleted by entry id
        client._entry = MagicMock(side_effect=[None, {"id": 555, "status": "PLANNING", "progress": 0, "score": 0}])
        calls = []
        client._post = MagicMock(side_effect=lambda q, v=None, **k: (calls.append(v), {"SaveMediaListEntry": {"id": 1}, "DeleteMediaListEntry": {"deleted": True}})[1])
        assert client.process_job({"id": 99, "op": "fav", "value": True}) is True      # not on the list -> saved
        assert calls[-1] == {"mediaId": 99, "status": "PLANNING"}
        assert client.process_job({"id": 99, "op": "fav", "value": False}) is True     # PLANNING, untouched -> deleted by entry id
        assert calls[-1] == {"id": 555}

    def test_process_job_is_idempotent(self, client):
        client._post = MagicMock(return_value=None)        # any AniList write would be a failure here
        client._entry = MagicMock(return_value={"id": 555, "status": "PLANNING", "progress": 0, "score": 0})
        assert client.process_job({"id": 99, "op": "fav", "value": True}) is True      # already PLANNING: nothing sent
        client._entry = MagicMock(return_value=None)
        assert client.process_job({"id": 99, "op": "fav", "value": False}) is True     # already absent: nothing sent
        client._post.assert_not_called()
