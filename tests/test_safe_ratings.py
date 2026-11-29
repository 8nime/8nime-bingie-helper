# -*- coding: utf-8 -*-
"""The add-on never demotes or deletes a user's real AniList entries.

Favourites / likes / dislikes / resets may only ADD a PLANNING entry for a title the user has no
entry for, or clear what the add-on itself put there (PLANNING, progress 0). Anything else is held
locally (favorites.py: pinned list + ratings).
"""
from unittest.mock import MagicMock

import pytest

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
    c.get_media_many = MagicMock(return_value={})
    c._entry = MagicMock(return_value=None)
    c._list_entries = MagicMock(return_value=[])
    c._post = MagicMock(side_effect=AssertionError("unexpected AniList write"))
    return c


def _no_writes(client):
    """Swap in a recorder that fails the test if any AniList call is made."""
    client._post = MagicMock(return_value=None)
    return client._post


class TestFavouriteNeverDemotes:
    @pytest.mark.parametrize("status", ["CURRENT", "COMPLETED"])
    def test_favouriting_an_existing_entry_pins_it_without_a_write(self, client, status):
        client._entry = MagicMock(return_value={"id": 555, "status": status, "progress": 3, "score": 0})
        post = _no_writes(client)
        assert client.process_job({"id": 99, "op": "fav", "value": True, "mal_id": 5}) is True
        post.assert_not_called()                     # never a status write (no PLANNING)
        assert favorites.is_pinned(99) and favorites.pinned() == {99: 5}

    @pytest.mark.parametrize("status", ["CURRENT", "COMPLETED"])
    def test_unfavouriting_an_existing_entry_never_deletes(self, client, status):
        favorites.pin(99, 5)
        client._entry = MagicMock(return_value={"id": 555, "status": status, "progress": 3, "score": 80})
        post = _no_writes(client)
        assert client.process_job({"id": 99, "op": "fav", "value": False}) is True
        post.assert_not_called()
        assert not favorites.is_pinned(99)


class TestResetNeverDeletesWatched:
    def test_reset_completed_with_score_only_clears_the_score(self, client):
        client._entry = MagicMock(return_value={"id": 555, "status": "COMPLETED", "progress": 12, "score": 80})
        post = _no_writes(client)
        post.return_value = {"SaveMediaListEntry": {"id": 555, "score": 0}}
        assert client.process_job({"id": 99, "op": "reset"}) is True
        post.assert_called_once()
        query, variables = post.call_args[0]
        assert "SaveMediaListEntry" in query and "score: 0" in query
        assert "DeleteMediaListEntry" not in query
        assert "status" not in query                 # status and progress are left alone
        assert variables == {"mediaId": 99}

    def test_reset_planning_with_no_progress_deletes(self, client):
        client._entry = MagicMock(return_value={"id": 555, "status": "PLANNING", "progress": 0, "score": 0})
        post = _no_writes(client)
        post.return_value = {"DeleteMediaListEntry": {"deleted": True}}
        assert client.process_job({"id": 99, "op": "reset"}) is True
        post.assert_called_once()
        assert "DeleteMediaListEntry" in post.call_args[0][0]
        assert post.call_args[0][1] == {"id": 555}


class TestLikeWithoutAnEntry:
    def test_like_sends_no_mutation_and_stores_a_local_rating(self, client):
        # save_media_score must not touch AniList at all (the _post mock raises if it does)
        assert client.save_media_score(5, "like") == (True, "like")
        assert favorites.local_rating(99) == "like"
        assert favorites.pending() == 2              # queued for the background sync only

    def test_score_job_without_an_entry_keeps_the_rating_locally(self, client):
        post = _no_writes(client)
        assert client.process_job({"id": 99, "op": "score", "value": 85.0}) is True
        post.assert_not_called()
        assert favorites.pinned() == {}              # no My List membership implied
        assert favorites._load()["ratings"] == {"99": "like"}


class TestNoAccountMode:
    def test_favourite_without_token_pins_locally_and_queues_nothing(self, client):
        client.has_token = MagicMock(return_value=False)
        assert client.save_media_score(5, "favorites") == (True, "added")
        assert favorites.is_pinned(99)
        assert favorites.pending() == 0


class TestWatchlistShowsPinned:
    def test_pinned_titles_not_on_the_server_list_are_included(self, client):
        favorites.pin(77, 770)
        client.get_media_many = MagicMock(return_value={77: {"id": 77, "title": {"romaji": "Pinned"}}})
        media, has_next = client.watchlist()
        assert [m["id"] for m in media] == [77]
        assert has_next is False
        assert client.get_media_many.call_args[0][0] == [77]
