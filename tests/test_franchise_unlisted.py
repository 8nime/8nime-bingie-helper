# -*- coding: utf-8 -*-
"""A series whose original run Fribb maps without a season block (Gintama) must not start at
Season 5, and must not lose its original entry."""
from unittest.mock import patch

from resources.lib import franchise


def _media(mal, year, fmt="TV", status="FINISHED", eps=12):
    return {"id": mal, "idMal": mal, "format": fmt, "status": status, "episodes": eps,
            "startDate": {"year": year, "month": 1}, "title": {"romaji": "t%d" % mal}}


class _Client:
    def __init__(self, media):
        self.media = media

    def get_media(self, mal_id=None, anilist_id=None):
        return self.media.get(mal_id)

    def get_franchise_media(self, mal_id):
        return None


def _group(season, media):
    cour = franchise._cour_dict(media, season)
    return {"season": season, "mal_id": media["idMal"], "media": media,
            "episodes": cour["episodes"], "cours": [cour], "tmdb_id": None, "tmdb_season": None}


def test_original_run_takes_season_one():
    later = _media(9969, 2011)
    result = [_group(5, later)]
    client = _Client({918: _media(918, 2006, eps=201), 7472: _media(7472, 2010, fmt="MOVIE")})
    with patch.object(franchise.season_map, "unlisted", return_value=[(None, 918), (None, 7472)]):
        out = franchise._prepend_unlisted(client, 79895, result)
    assert [g["season"] for g in out] == [1, 5]
    assert out[0]["mal_id"] == 918 and out[0]["episodes"] == 201


def test_untouched_when_listing_starts_at_one():
    result = [_group(1, _media(1, 2010))]
    with patch.object(franchise.season_map, "unlisted") as unlisted:
        assert franchise._prepend_unlisted(_Client({}), 1, result) is result
    unlisted.assert_not_called()


def test_later_unlisted_entry_is_not_prepended():
    result = [_group(5, _media(9969, 2011))]
    client = _Client({1: _media(1, 2015)})
    with patch.object(franchise.season_map, "unlisted", return_value=[(None, 1)]):
        assert franchise._prepend_unlisted(client, 1, result) == result
