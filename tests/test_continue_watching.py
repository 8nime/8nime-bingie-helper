# -*- coding: utf-8 -*-
"""Continue Watching cleanup + scoped title refresh.

Covers: list status from the one progress sync request (dropped/paused shows leave the row),
caught-up airing shows, the hide/unhide store (hidden.py) and its hide_continue action, and
clearing only one title's cache entries instead of everything. No network.
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

import default as default_mod
import resources.lib.api as api_module
import resources.lib.hidden as hidden
import resources.lib.identity as identity
from resources.lib import progress, resume
from resources.lib.cache import ApiCache
from resources.lib import cache as cache_module


@pytest.fixture(autouse=True)
def _isolate_stores(tmp_path, monkeypatch):
    monkeypatch.setattr(hidden, "_store_path", lambda: os.path.join(str(tmp_path), "hidden.json"))
    monkeypatch.setattr(api_module, "_list_status_path",
                        lambda: os.path.join(str(tmp_path), "list_status.json"))
    api_module._MEDIA_CACHE.clear()
    api_module._FRANCHISE_CACHE.clear()
    yield
    api_module._MEDIA_CACHE.clear()
    api_module._FRANCHISE_CACHE.clear()


@pytest.fixture
def client():
    return api_module.AniListClient()


def _media(mal, eps, next_ep=None):
    media = {"id": mal * 10, "idMal": mal, "episodes": eps, "title": {"english": "T%d" % mal}}
    if next_ep is not None:
        media["nextAiringEpisode"] = {"episode": next_ep}
    return media


def _serve(client, monkeypatch, media_by_anilist):
    monkeypatch.setattr(client, "get_media_many",
                        lambda ids: {int(i): media_by_anilist[int(i)]
                                     for i in ids if int(i) in media_by_anilist})


# ---------------------------------------------------------------------------
# Progress sync: list status comes back in the same request
# ---------------------------------------------------------------------------
class TestProgressSyncStatus:
    def test_sync_query_requests_entry_status(self):
        entries = api_module.PROGRESS_SYNC_QUERY.split("entries {", 1)[1].split("media", 1)[0]
        assert "status" in entries

    def test_sync_makes_one_collection_request_and_stores_status(self, client, monkeypatch):
        monkeypatch.setattr(api_module, "has_anilist_token", lambda: True)
        calls = []

        def fake_post(query, variables=None, use_cache=True):
            calls.append(query)
            if "Viewer" in query:
                return {"Viewer": {"id": 7}}
            return {"MediaListCollection": {"lists": [{"entries": [
                {"progress": 4, "status": "DROPPED", "updatedAt": 1,
                 "media": {"id": 70, "idMal": 7, "episodes": 26}},
                {"progress": 2, "status": "CURRENT", "updatedAt": 2,
                 "media": {"id": 80, "idMal": 8, "episodes": 12}},
            ]}]}}

        monkeypatch.setattr(client, "_post", fake_post)
        assert client.sync_progress() == 2
        assert len([q for q in calls if "Viewer" not in q]) == 1
        assert api_module._list_statuses() == {70: "DROPPED", 80: "CURRENT"}
        assert progress.progress_of(70) == 4  # the progress record itself is unchanged

    def test_played_episode_records_current_status(self, client, monkeypatch):
        monkeypatch.setattr(client, "has_token", lambda: True)
        monkeypatch.setattr(client, "_entry", lambda media_id: {"progress": 2, "status": "DROPPED"})
        monkeypatch.setattr(client, "get_media", lambda anilist_id=None, mal_id=None: {"episodes": 26})
        monkeypatch.setattr(client, "_post", lambda q, v=None, **kw: {"SaveMediaListEntry": {"id": 1}})
        ok, _ = client.update_progress(70, 3)
        assert ok is True
        assert api_module._list_statuses()[70] == "CURRENT"


# ---------------------------------------------------------------------------
# next_up: status filter, caught-up airing shows, hidden titles
# ---------------------------------------------------------------------------
class TestNextUpStatus:
    @pytest.mark.parametrize("status", ["DROPPED", "PAUSED", "COMPLETED", "PLANNING"])
    def test_excluded_statuses_leave_the_row(self, client, monkeypatch, status):
        progress.apply_anilist(70, 7, 4, total=26, updated_at=200)
        api_module._save_list_statuses({70: status})
        _serve(client, monkeypatch, {70: _media(7, 26)})
        assert client.next_up() == []

    @pytest.mark.parametrize("status", ["CURRENT", "REPEATING"])
    def test_current_and_repeating_stay(self, client, monkeypatch, status):
        progress.apply_anilist(70, 7, 4, total=26, updated_at=200)
        api_module._save_list_statuses({70: status})
        _serve(client, monkeypatch, {70: _media(7, 26)})
        assert [m["idMal"] for m in client.next_up()] == [7]

    def test_no_status_is_kept_for_backward_compatibility(self, client, monkeypatch):
        progress.apply_anilist(70, 7, 4, total=26, updated_at=200)  # no status file at all
        _serve(client, monkeypatch, {70: _media(7, 26)})
        assert [m["idMal"] for m in client.next_up()] == [7]

    def test_dropped_resume_point_is_excluded(self, client, monkeypatch):
        resume.set_point(303, 5, 600.0, 1400.0)
        api_module._save_list_statuses({303: "DROPPED"})
        _serve(client, monkeypatch, {303: _media(33, 24)})
        assert client.next_up() == []


class TestNextUpCaughtUp:
    def test_airing_show_with_nothing_new_is_dropped(self, client, monkeypatch):
        # Episodes 1..12 aired, episode 13 is next: progress 12 leaves nothing to watch.
        progress.apply_anilist(70, 7, 12, total=0, updated_at=200)
        _serve(client, monkeypatch, {70: _media(7, None, next_ep=13)})
        assert client.next_up() == []

    def test_airing_show_with_a_new_episode_stays(self, client, monkeypatch):
        progress.apply_anilist(70, 7, 11, total=0, updated_at=200)
        _serve(client, monkeypatch, {70: _media(7, None, next_ep=13)})
        assert [m["idMal"] for m in client.next_up()] == [7]

    def test_unknown_episode_count_is_not_treated_as_caught_up(self, client, monkeypatch):
        progress.apply_anilist(70, 7, 3, total=0, updated_at=200)
        _serve(client, monkeypatch, {70: _media(7, None)})
        assert [m["idMal"] for m in client.next_up()] == [7]

    def test_aired_count_helper(self):
        assert api_module._aired_episode_count(_media(1, 26, next_ep=13)) == 12
        assert api_module._aired_episode_count(_media(1, 26)) == 26
        assert api_module._aired_episode_count({}) == 0


# ---------------------------------------------------------------------------
# Hide / unhide store
# ---------------------------------------------------------------------------
class TestHiddenStore:
    def test_hide_then_is_hidden(self):
        hidden.hide(70, 4)
        assert hidden.is_hidden(70, 4) is True
        assert hidden.is_hidden(70, 3) is True

    def test_comes_back_when_progress_grows(self):
        hidden.hide(70, 4)
        assert hidden.is_hidden(70, 5) is False

    def test_unknown_title_is_not_hidden(self):
        assert hidden.is_hidden(99, 10) is False
        assert hidden.is_hidden(None, 10) is False

    def test_unhide_removes_mark(self):
        hidden.hide(70, 4)
        assert hidden.unhide(70) is True
        assert hidden.is_hidden(70, 1) is False
        assert hidden.unhide(70) is False

    def test_persists_on_disk(self):
        hidden.hide(70, 4)
        assert hidden._load() == {"70": {"progress": 4, "ts": hidden._load()["70"]["ts"]}}

    def test_bad_progress_value_is_treated_as_zero(self):
        hidden.hide(70, "junk")
        assert hidden.is_hidden(70, 0) is True
        assert hidden.is_hidden(70, 1) is False


class TestNextUpHidden:
    def test_hidden_title_is_excluded(self, client, monkeypatch):
        progress.apply_anilist(70, 7, 4, total=26, updated_at=200)
        hidden.hide(70, 4)
        _serve(client, monkeypatch, {70: _media(7, 26)})
        assert client.next_up() == []

    def test_hidden_title_returns_after_watching_more(self, client, monkeypatch):
        progress.apply_anilist(70, 7, 4, total=26, updated_at=200)
        hidden.hide(70, 4)
        progress.apply_anilist(70, 7, 5, total=26, updated_at=300)
        _serve(client, monkeypatch, {70: _media(7, 26)})
        assert [m["idMal"] for m in client.next_up()] == [7]

    def test_continue_progress_uses_store_then_resume(self):
        progress.apply_anilist(70, 7, 4, total=26, updated_at=200)
        resume.set_point(303, 5, 600.0, 1400.0)
        assert api_module.continue_progress(70) == 4
        assert api_module.continue_progress(303) == 4
        assert api_module.continue_progress(999) == 0


# ---------------------------------------------------------------------------
# default.py: hide action + scoped refresh
# ---------------------------------------------------------------------------
class _FakeClient:
    def __init__(self, media=None):
        self._media = media

    def get_media_lean(self, mal_id=None, anilist_id=None):
        return self._media

    def resolve_mal_id(self, params):
        return None


class TestHideContinueAction:
    def test_dispatch(self, monkeypatch):
        called = {}
        monkeypatch.setattr(default_mod, "hide_continue", lambda args: called.update(args))
        monkeypatch.setattr(sys, "argv", ["default.py", "action=hide_continue", "mal_id=7"])
        default_mod.main()
        assert called.get("mal_id") == "7"

    def test_hides_title_and_defers_reload(self, monkeypatch):
        progress.apply_anilist(70, 7, 4, total=26, updated_at=200)
        monkeypatch.setattr(default_mod, "AniListClient", lambda: _FakeClient({"id": 70}))
        built = []
        monkeypatch.setattr(default_mod.xbmc, "executebuiltin", lambda cmd: built.append(cmd))
        default_mod.hide_continue({"mal_id": "7"})
        assert hidden.is_hidden(70, 4) is True
        assert any("AlarmClock(8nime_reload" in c and "action=bump_reload" in c for c in built)

    def test_unresolvable_title_does_nothing(self, monkeypatch):
        monkeypatch.setattr(default_mod, "AniListClient", lambda: _FakeClient(None))
        built = []
        monkeypatch.setattr(default_mod.xbmc, "executebuiltin", lambda cmd: built.append(cmd))
        default_mod.hide_continue({"tmdb_id": "not-a-number"})
        assert built == []


class TestScopedRefresh:
    @pytest.fixture
    def spies(self, monkeypatch):
        calls = {"title": [], "all": 0, "reload": 0}
        monkeypatch.setattr(default_mod, "clear_title_caches",
                            lambda mal_id=None, anilist_id=None: calls["title"].append((mal_id, anilist_id)))
        monkeypatch.setattr(default_mod, "clear_all_caches",
                            lambda expired_only=False: calls.__setitem__("all", calls["all"] + 1))
        monkeypatch.setattr(default_mod, "bump_widget_reload",
                            lambda: calls.__setitem__("reload", calls["reload"] + 1))
        monkeypatch.setattr(default_mod.xbmc, "executebuiltin", lambda cmd: None)
        return calls

    def test_refresh_details_for_a_title_clears_only_that_title(self, spies):
        default_mod.refresh_details({"mal_id": "7"})
        assert spies["title"] == [(7, None)]
        assert spies["all"] == 0

    def test_surrogate_tmdb_id_resolves_offline(self, spies):
        surrogate = identity.encode_surrogate("mal", 40748)
        default_mod.sync_trakt_rating({"sync_type": "cache_refresh", "tmdb_id": str(surrogate)})
        assert spies["title"] == [(40748, None)]
        assert spies["all"] == 0

    def test_no_title_falls_back_to_clearing_everything(self, spies):
        default_mod.refresh_details({})
        assert spies["title"] == []
        assert spies["all"] == 1
        assert spies["reload"] == 1


# ---------------------------------------------------------------------------
# Cache: entries are matched by their saved query variables
# ---------------------------------------------------------------------------
@pytest.fixture
def disk_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, "CACHE_DIR", str(tmp_path / "cache") + os.sep)
    cache = ApiCache()
    monkeypatch.setattr(api_module, "_CACHE", cache)
    return cache


class TestClearMatching:
    def test_removes_only_matching_entries(self, disk_cache):
        disk_cache.set("DETAIL", {"type": "ANIME", "idMal": 7}, {"Media": {"id": 70}})
        disk_cache.set("DETAIL", {"type": "ANIME", "idMal": 9}, {"Media": {"id": 90}})
        disk_cache.set("BROWSE", {"page": 1}, {"Page": {}})
        removed = disk_cache.clear_matching(lambda v: v.get("idMal") == 7)
        assert removed == 1
        assert disk_cache.get("DETAIL", {"type": "ANIME", "idMal": 7}) is None
        assert disk_cache.get("DETAIL", {"type": "ANIME", "idMal": 9}) == {"Media": {"id": 90}}
        assert disk_cache.get("BROWSE", {"page": 1}) == {"Page": {}}

    def test_large_entry_is_matched_by_its_head(self, disk_cache):
        big = {"Media": {"description": "x" * 50000}}
        disk_cache.set("DETAIL", {"type": "ANIME", "idMal": 7}, big)
        assert disk_cache.clear_matching(lambda v: v.get("idMal") == 7) == 1
        assert not os.listdir(cache_module.CACHE_DIR) or all(
            not n.endswith(".json") for n in os.listdir(cache_module.CACHE_DIR))

    def test_entries_without_saved_variables_are_left_alone(self, disk_cache, tmp_path):
        legacy = os.path.join(cache_module.CACHE_DIR, "legacy.json")
        with open(legacy, "w", encoding="utf-8") as handle:
            handle.write('{"ts": 1.0, "data": {"Media": {"id": 70}}}')
        assert disk_cache.clear_matching(lambda v: True) == 0
        assert os.path.exists(legacy)


class TestClearTitleCaches:
    def _seed(self, cache):
        cache.set("DETAIL", {"type": "ANIME", "idMal": 7}, {"Media": {"id": 70}})
        cache.set("LEAN", {"type": "ANIME", "idMal": 7}, {"Media": {"id": 70}})
        cache.set("DETAIL_BY_ID", {"type": "ANIME", "id": 70}, {"Media": {"id": 70}})
        cache.set("PROGRESS_ENTRY", {"userId": 1, "mediaId": 70}, {"MediaList": {"progress": 4}})
        cache.set("DETAIL", {"type": "ANIME", "idMal": 9}, {"Media": {"id": 90}})
        cache.set("BROWSE", {"page": 1, "perpage": 50}, {"Page": {}})
        api_module._MEDIA_CACHE[7] = {"id": 70, "idMal": 7}
        api_module._MEDIA_CACHE[9] = {"id": 90, "idMal": 9}
        api_module._FRANCHISE_CACHE[7] = {"members": []}

    def _assert_only_title_seven_gone(self, cache):
        assert cache.get("DETAIL", {"type": "ANIME", "idMal": 7}) is None
        assert cache.get("LEAN", {"type": "ANIME", "idMal": 7}) is None
        assert cache.get("DETAIL_BY_ID", {"type": "ANIME", "id": 70}) is None
        assert cache.get("PROGRESS_ENTRY", {"userId": 1, "mediaId": 70}) is None
        assert cache.get("DETAIL", {"type": "ANIME", "idMal": 9}) == {"Media": {"id": 90}}
        assert cache.get("BROWSE", {"page": 1, "perpage": 50}) == {"Page": {}}
        assert 7 not in api_module._MEDIA_CACHE and 7 not in api_module._FRANCHISE_CACHE
        assert 9 in api_module._MEDIA_CACHE

    def test_by_mal_id_clears_the_whole_title(self, disk_cache):
        self._seed(disk_cache)
        api_module.clear_title_caches(mal_id=7)
        self._assert_only_title_seven_gone(disk_cache)

    def test_by_anilist_id_resolves_mal_locally(self, disk_cache):
        self._seed(disk_cache)
        api_module.clear_title_caches(anilist_id=70)
        self._assert_only_title_seven_gone(disk_cache)

    def test_mal_only_resolves_anilist_from_progress_store(self, disk_cache):
        # Media not in process memory: the anilist id comes from the progress record.
        self._seed(disk_cache)
        api_module._MEDIA_CACHE.clear()
        progress.apply_anilist(70, 7, 4, total=26, updated_at=200)
        api_module.clear_title_caches(mal_id=7)
        assert disk_cache.get("PROGRESS_ENTRY", {"userId": 1, "mediaId": 70}) is None
        assert disk_cache.get("BROWSE", {"page": 1, "perpage": 50}) == {"Page": {}}

    def test_no_ids_is_a_noop(self, disk_cache):
        self._seed(disk_cache)
        assert api_module.clear_title_caches() == 0
        assert disk_cache.get("BROWSE", {"page": 1, "perpage": 50}) == {"Page": {}}

    def test_batch_entry_containing_the_title_is_dropped(self, disk_cache):
        disk_cache.set("MEDIA_BATCH", {"ids": [70, 80], "perpage": 2}, {"Page": {"media": []}})
        disk_cache.set("MEDIA_BATCH", {"ids": [90], "perpage": 1}, {"Page": {"media": []}})
        api_module.clear_title_caches(anilist_id=70)
        assert disk_cache.get("MEDIA_BATCH", {"ids": [70, 80], "perpage": 2}) is None
        assert disk_cache.get("MEDIA_BATCH", {"ids": [90], "perpage": 1}) == {"Page": {"media": []}}
