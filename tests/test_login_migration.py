# -*- coding: utf-8 -*-
"""No-account -> AniList login migration: local-ahead progress is pushed (never lowered), and the
favourites / ratings made while logged out are queued for the new account."""
from unittest.mock import MagicMock

import pytest

from resources.lib import anilist_login, api, auth, favorites, progress


@pytest.fixture(autouse=True)
def _clean_favorites():
    favorites._save({"items": {}, "queue": [], "pinned": {}, "ratings": {}})
    yield
    favorites._save({"items": {}, "queue": [], "pinned": {}, "ratings": {}})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api, "has_anilist_token", lambda: True)
    return api.AniListClient()


def _collection(entries):
    """entries: {anilist_id: progress} -> a MediaListCollection response."""
    return {"MediaListCollection": {"lists": [{"entries": [
        {"progress": prog, "updatedAt": 100,
         "media": {"id": aid, "idMal": aid, "episodes": 26}}
        for aid, prog in entries.items()
    ]}]}}


def _wire_post(client, monkeypatch, entries, calls):
    def fake_post(query, variables=None, use_cache=True):
        calls.append(query)
        if "Viewer" in query:
            return {"Viewer": {"id": 7}}
        if "MediaListCollection" in query:
            return _collection(entries)
        return None

    monkeypatch.setattr(client, "_post", fake_post)


class TestSyncPushesLocalAhead:
    def test_higher_local_progress_is_kept_and_pushed(self, client, monkeypatch):
        progress.mark_watched(21, 21, 10, total=26)          # local-only watch: progress 10
        calls = []
        _wire_post(client, monkeypatch, {21: 4}, calls)
        pushed = MagicMock(return_value=(True, "progress"))
        monkeypatch.setattr(client, "update_progress", pushed)
        client.sync_progress()
        pushed.assert_called_once_with(21, 10)
        assert progress.progress_of(21) == 10                 # the merge never lowers local

    def test_never_lowers_when_anilist_is_ahead(self, client, monkeypatch):
        progress.apply_anilist(21, 21, 3, total=26)           # mirrored from AniList
        calls = []
        _wire_post(client, monkeypatch, {21: 8}, calls)
        pushed = MagicMock(return_value=(True, "progress"))
        monkeypatch.setattr(client, "update_progress", pushed)
        client.sync_progress()
        pushed.assert_not_called()
        assert progress.progress_of(21) == 8

    def test_equal_progress_is_not_pushed(self, client, monkeypatch):
        progress.apply_anilist(21, 21, 6, total=26)
        calls = []
        _wire_post(client, monkeypatch, {21: 6}, calls)
        pushed = MagicMock(return_value=(True, "progress"))
        monkeypatch.setattr(client, "update_progress", pushed)
        client.sync_progress()
        pushed.assert_not_called()

    def test_missing_entry_with_local_marks_is_pushed(self, client, monkeypatch):
        progress.mark_watched(30, 30, 2, total=12)            # local-only, AniList has no entry
        calls = []
        _wire_post(client, monkeypatch, {}, calls)
        pushed = MagicMock(return_value=(True, "progress"))
        monkeypatch.setattr(client, "update_progress", pushed)
        client.sync_progress()
        pushed.assert_called_once_with(30, 2)

    def test_missing_entry_mirrored_from_anilist_is_not_recreated(self, client, monkeypatch):
        # Synced earlier (no local marks), then removed on AniList: must not be re-added.
        progress.apply_anilist(30, 30, 2, total=12)
        calls = []
        _wire_post(client, monkeypatch, {}, calls)
        pushed = MagicMock(return_value=(True, "progress"))
        monkeypatch.setattr(client, "update_progress", pushed)
        client.sync_progress()
        pushed.assert_not_called()

    def test_push_cap_is_ten_per_sync(self, client, monkeypatch):
        entries = {}
        for aid in range(100, 115):                           # 15 titles, all ahead
            progress.mark_watched(aid, aid, 5, total=12)
            entries[aid] = 1
        calls = []
        _wire_post(client, monkeypatch, entries, calls)
        pushed = MagicMock(return_value=(True, "progress"))
        monkeypatch.setattr(client, "update_progress", pushed)
        client.sync_progress()
        assert pushed.call_count == api._SYNC_PUSH_CAP == 10

    def test_no_pushes_and_no_extra_network_when_nothing_is_ahead(self, client, monkeypatch):
        progress.apply_anilist(21, 21, 6, total=26)
        calls = []
        _wire_post(client, monkeypatch, {21: 6}, calls)
        pushed = MagicMock(return_value=(True, "progress"))
        monkeypatch.setattr(client, "update_progress", pushed)
        client.sync_progress()
        pushed.assert_not_called()
        assert len(calls) == 2                                # Viewer + collection only


class TestUpdateProgressOnlyAdvances:
    def _entry(self, client, monkeypatch, progress_on_anilist, mutations):
        def fake_post(query, variables=None, use_cache=True):
            if "Viewer" in query:
                return {"Viewer": {"id": 7}}
            if "SaveMediaListEntry" in query:
                mutations.append(variables)
                return {"SaveMediaListEntry": {"id": 1, "progress": variables.get("progress")}}
            return {"MediaList": {"id": 1, "status": "CURRENT", "progress": progress_on_anilist}}

        monkeypatch.setattr(client, "_post", fake_post)

    def test_lower_or_equal_progress_is_refused_without_a_write(self, client, monkeypatch):
        mutations = []
        self._entry(client, monkeypatch, 10, mutations)
        assert client.update_progress(21, 5) == (False, "no_advance")
        assert client.update_progress(21, 10) == (False, "no_advance")
        assert mutations == []

    def test_higher_progress_is_written(self, client, monkeypatch):
        mutations = []
        self._entry(client, monkeypatch, 4, mutations)
        monkeypatch.setattr(client, "get_media", lambda **k: {"episodes": 26})
        assert client.update_progress(21, 9) == (True, "progress")
        assert mutations[-1]["progress"] == 9


class TestMigrateLocalToAccount:
    def test_enqueues_one_fav_per_pinned_and_one_score_per_rating(self):
        favorites.pin(5, 40748)
        favorites.pin(6, 40749)
        favorites.keep_rating(7, "like")
        favorites.keep_rating(8, "dislike")
        assert favorites.enqueue_migration() == 4
        jobs = {(j["id"], j["op"]): j for j in favorites._load()["queue"]}
        assert jobs[(5, "fav")]["value"] is True and jobs[(5, "fav")]["mal_id"] == 40748
        assert jobs[(6, "fav")]["value"] is True
        assert jobs[(7, "score")]["value"] == 85.0
        assert jobs[(8, "score")]["value"] == 25.0
        assert len(favorites._load()["queue"]) == 4

    def test_is_idempotent(self):
        favorites.pin(5, 40748)
        favorites.keep_rating(7, "like")
        favorites.enqueue_migration()
        assert favorites.enqueue_migration() == 0
        assert len(favorites._load()["queue"]) == 2

    def test_keeps_retry_backoff_of_an_already_queued_job(self):
        favorites.pin(5, 40748)
        favorites.enqueue_migration()
        favorites.failed(favorites._load()["queue"][0], now=1000.0)
        favorites.enqueue_migration()
        job = favorites._load()["queue"][0]
        assert job["attempts"] == 1 and job["next"] > 1000.0

    def test_does_not_clear_pinned_or_ratings(self):
        favorites.pin(5, 40748)
        favorites.keep_rating(7, "like")
        favorites.enqueue_migration()
        assert favorites.pinned() == {5: 40748}
        assert favorites.local_rating(7) == "like"

    def test_client_method_is_noop_without_token_and_makes_no_network_call(self, monkeypatch):
        favorites.pin(5, 40748)
        client = api.AniListClient()
        client._post = MagicMock(side_effect=AssertionError("network"))
        monkeypatch.setattr(api, "has_anilist_token", lambda: False)
        assert client.migrate_local_to_account() == 0
        assert len(favorites._load()["queue"]) == 0

    def test_client_method_queues_and_clears_user_state_caches(self, monkeypatch):
        favorites.pin(5, 40748)
        monkeypatch.setattr(api, "has_anilist_token", lambda: True)
        cleared = MagicMock()
        monkeypatch.setattr(api, "clear_user_state_caches", cleared)
        client = api.AniListClient()
        client._post = MagicMock(side_effect=AssertionError("network"))
        assert client.migrate_local_to_account() == 1
        cleared.assert_called_once()


class TestLoginTriggersMigration:
    def test_successful_login_enqueues_before_sync(self, monkeypatch):
        class _Dlg:
            def __init__(self, *a, **k):
                self.proceed, self.token = True, "TKN"

            def doModal(self):
                pass

        order = []
        monkeypatch.setattr(anilist_login, "AniListLoginDialog", _Dlg)
        monkeypatch.setattr(api, "validate_token", lambda t: {"id": 7, "name": "Neo"})
        monkeypatch.setattr(auth, "set_anilist_token", lambda *a, **k: order.append("save"))
        monkeypatch.setattr(api.AniListClient, "migrate_local_to_account",
                            lambda self: order.append("migrate") or 0)
        monkeypatch.setattr(api.AniListClient, "sync_progress",
                            lambda self: order.append("sync") or 0)
        assert anilist_login.prompt_login() is True
        assert order == ["save", "migrate", "sync"]

    def test_failed_validation_does_not_migrate(self, monkeypatch):
        class _Dlg:
            def __init__(self, *a, **k):
                self.proceed, self.token = True, "BAD"

            def doModal(self):
                pass

        called = []
        monkeypatch.setattr(anilist_login, "AniListLoginDialog", _Dlg)
        monkeypatch.setattr(api, "validate_token", lambda t: None)
        monkeypatch.setattr(api.AniListClient, "migrate_local_to_account",
                            lambda self: called.append(1) or 0)
        assert anilist_login.prompt_login() is False
        assert called == []
