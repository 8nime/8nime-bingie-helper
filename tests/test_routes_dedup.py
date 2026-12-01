# -*- coding: utf-8 -*-
"""Home rows hide titles already shown by a higher-priority row:
Continue Watching, My List, Airing, Last Season, Trending, Popular, Top Rated, Upcoming."""
from unittest.mock import patch

import pytest

from resources.lib.routes import RouteHandler

# Each row's AniList result (by sort/season identity); ids overlap on purpose.
POOLS = {
    "airing": [1, 2, 3, 4, 5, 6],
    "last": [3, 7, 8, 9],
    "trending": [2, 7, 10, 11, 12],
    "popular": [1, 10, 13, 14],
    "top": [13, 15, 4, 16],
}


def _handler(params, tmp_path, pools):
    h = RouteHandler(1, dict(params, widget="true", limit="4"))

    def browse(variables, trending=False):
        per = variables["perpage"]
        if trending:
            ids = pools["trending"]
        elif variables.get("sort") == ["SCORE_DESC"]:
            ids = pools["top"]
        elif variables.get("season") and variables["season"] == h._season_vars("prev")[0] and h._season_vars("prev") != h._season_vars("this"):
            ids = pools["last"]
        elif variables.get("season"):
            ids = pools["airing"]
        else:
            ids = pools["popular"]
        return [{"id": i} for i in ids[:per]], False

    h.client.browse = browse
    return h


def _shown(h, info):
    out = []
    with patch("resources.lib.routes.build_items", side_effect=lambda media: out.extend(m["id"] for m in media) or []):
        getattr(h, info)()
    return out


def test_priority_chain(tmp_path):
    with patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        airing = _shown(_handler({"info": "trakt_userlist", "list_slug": "latest-tv-shows"}, tmp_path, POOLS), "trakt_userlist")
        trending = _shown(_handler({"info": "trakt_trending"}, tmp_path, POOLS), "trakt_trending")
        popular = _shown(_handler({"info": "trakt_userlist", "list_slug": "all-time-popular-tv"}, tmp_path, POOLS), "trakt_userlist")
    assert airing == [1, 2, 3, 4]
    assert not set(trending) & set(airing)
    assert not set(popular) & (set(airing) | set(trending))
    assert trending == [10, 11, 12] and popular == [13, 14]


def test_registry_rows_win(tmp_path):
    with patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        RouteHandler._publish_row("nextup", [{"id": 1}, {"id": 2}])
        airing = _shown(_handler({"info": "trakt_userlist", "list_slug": "latest-tv-shows"}, tmp_path, POOLS), "trakt_userlist")
    assert airing[:2] == [3, 4] and 1 not in airing and 2 not in airing


def test_opt_out_and_paging(tmp_path):
    with patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        RouteHandler._publish_row("nextup", [{"id": 1}])
        off = _shown(_handler({"info": "trakt_userlist", "list_slug": "latest-tv-shows", "dedup": "false"}, tmp_path, POOLS), "trakt_userlist")
    assert off == [1, 2, 3, 4]


# --- Franchise grouping in the ranked rows ------------------------------------------------
from contextlib import contextmanager  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402

from resources.lib import perf, row_grouping  # noqa: E402
from tests.test_row_grouping import counting_season_map, fake_season_map  # noqa: E402
from resources.lib import season_map, store  # noqa: E402


def _grouped_handler(params, pools):
    return _handler(params, None, pools)


def _top_only(**extra):
    """Pools where every higher-priority row is empty, so the Top Rated row stands alone."""
    return dict(POOLS, airing=[], last=[], trending=[], popular=[], **extra)


def _gshown(h, info):
    return _shown(h, info)


def test_top_rated_row_collapses_franchise_and_refills(tmp_path):
    # Gintama (1,2,3) and Vinland (10,11) repeat; 70/71 are unrelated. Without grouping the
    # first 4 raw entries would be [1,2,3,10]; grouped it must fill to 4 from the over-fetch.
    pools = _top_only(top=[1, 2, 10, 3, 11, 70, 71, 72])
    with fake_season_map(), patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        shown = _gshown(_grouped_handler({"info": "trakt_userlist", "list_slug": "imdb-top-rated-tv-shows"}, pools),
                        "trakt_userlist")
    assert shown == [1, 10, 70, 71]


def test_cross_row_franchise_exclusion(tmp_path):
    # Airing shows Gintama S1 (1); Trending's Gintama S2 (2) must not repeat in Trending.
    pools = dict(POOLS, airing=[1, 4, 5, 6], last=[3, 7, 8, 9], trending=[2, 7, 10, 8])
    with fake_season_map(), patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        trending = _gshown(_grouped_handler({"info": "trakt_trending"}, pools), "trakt_trending")
    assert 2 not in trending and 3 not in trending
    assert trending == [10]


def test_registry_franchise_keys_exclude_across_rows(tmp_path):
    with fake_season_map(), patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        RouteHandler._publish_row("nextup", [{"id": 2}])   # Gintama S2 is up next
        airing = _gshown(_grouped_handler({"info": "trakt_userlist", "list_slug": "latest-tv-shows"}, POOLS),
                         "trakt_userlist")
    assert 1 not in airing and 2 not in airing
    assert airing == [4, 5, 6]


def test_old_rows_json_without_keys_still_loads(tmp_path):
    path = os.path.join(str(tmp_path), "rows.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"nextup": [2], "mylist": [3]}, fh)
    with fake_season_map(), patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        ids, keys = RouteHandler._registry()
        airing = _gshown(_grouped_handler({"info": "trakt_userlist", "list_slug": "latest-tv-shows"}, POOLS),
                         "trakt_userlist")
    assert ids == {2, 3} and keys == set()
    # Ids still exclude (2 and 3 are not in the airing pool), but no franchise keys were stored,
    # so Gintama S1 (1) is shown: the old file carries no franchise information.
    assert airing == [1, 4, 5, 6]


def test_mylist_publishes_keys_but_is_not_grouped(tmp_path):
    with fake_season_map(), patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        h = _grouped_handler({"info": "trakt_favorites"}, POOLS)
        h.client.watchlist = lambda page, per_page: ([{"id": 1}, {"id": 2}, {"id": 10}], False)
        mylist = _gshown(h, "trakt_favorites")
        ids, keys = RouteHandler._registry()
    assert mylist == [1, 2, 10]
    assert ids == {1, 2, 10}
    assert keys == {"tvdb:100", "tvdb:200"}


def test_paged_search_and_dedup_false_are_untouched(tmp_path):
    pools = _top_only(top=[1, 2, 10, 3, 11, 70])
    with fake_season_map(), patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        paged = _gshown(_grouped_handler({"info": "trakt_userlist", "list_slug": "imdb-top-rated-tv-shows",
                                          "page": "2"}, pools), "trakt_userlist")
        off = _gshown(_grouped_handler({"info": "trakt_userlist", "list_slug": "imdb-top-rated-tv-shows",
                                        "dedup": "false"}, pools), "trakt_userlist")
        movies = _gshown(_grouped_handler({"info": "trakt_userlist", "list_slug": "imdb-top-rated-movies",
                                           "tmdb_type": "movie"}, pools), "trakt_userlist")
    assert paged == [1, 2, 10, 3]    # paged views are never grouped or de-duplicated
    assert off == [1, 2, 10, 3]      # dedup=false: raw ordering, no collapse
    assert movies == [1, 2, 10, 3]   # movie rows never group franchises


def test_group_perf_phase_recorded(tmp_path):
    perf.begin()
    with fake_season_map(), patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        _gshown(_grouped_handler({"info": "trakt_userlist", "list_slug": "imdb-top-rated-tv-shows"}, POOLS),
                "trakt_userlist")
    assert "group" in perf._phases


def test_no_index_means_no_grouping(tmp_path):
    pools = _top_only(top=[1, 2, 10, 3])
    with patch("resources.lib.row_grouping.index_ready", return_value=False), \
         patch("resources.lib.store.profile_dir", return_value=str(tmp_path)):
        shown = _gshown(_grouped_handler({"info": "trakt_userlist", "list_slug": "imdb-top-rated-tv-shows"}, pools),
                        "trakt_userlist")
    assert shown == [1, 2, 10, 3]


@pytest.fixture(autouse=True)
def _fresh_process():
    """Each test starts without the in-memory franchise-key cache (a new 'plugin process')."""
    row_grouping._reset_for_process()
    yield
    row_grouping._reset_for_process()


def test_warm_key_cache_ranked_row_makes_no_season_map_calls(tmp_path, monkeypatch):
    # The Trending row de-duplicates against Airing and Last Season, so its exclusion walk
    # keys every higher-row title. After one call the franchise-key file holds them all, and
    # the next (fresh-process) call must not touch the season map at all.
    idx = tmp_path / "season_map_idx"
    idx.mkdir()
    (idx / "ready.json").write_text('{"format": 3}')
    monkeypatch.setattr(season_map, "_idx_dir", lambda: str(idx))
    monkeypatch.setattr(season_map, "_cache_path", lambda: str(tmp_path / "season_map.json"))
    pools = dict(POOLS, airing=[1, 4, 5, 6], last=[3, 7, 8, 9], trending=[2, 7, 10, 8])
    with counting_season_map() as calls, \
         patch("resources.lib.store.profile_dir", return_value=str(tmp_path / "profile")):
        cold = _gshown(_grouped_handler({"info": "trakt_trending"}, pools), "trakt_trending")
        assert calls["n"] > 0
        row_grouping._reset_for_process()
        calls["n"] = 0
        warm = _gshown(_grouped_handler({"info": "trakt_trending"}, pools), "trakt_trending")
        assert calls["n"] == 0
    assert cold == warm == [10]
