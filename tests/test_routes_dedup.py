# -*- coding: utf-8 -*-
"""Home rows hide titles already shown by a higher-priority row:
Continue Watching, My List, Airing, Last Season, Trending, Popular, Top Rated, Upcoming."""
from unittest.mock import patch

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
