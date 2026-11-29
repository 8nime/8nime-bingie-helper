# -*- coding: utf-8 -*-
"""Franchise keys and in-row grouping (resources/lib/row_grouping.py)."""
from contextlib import contextmanager
from unittest.mock import patch

from resources.lib import row_grouping

# anilist id -> (tvdb id, tvdb season)
_LOOKUP = {
    1: (100, 1),   # Gintama S1
    2: (100, 2),   # Gintama S2
    3: (100, 3),   # Gintama S3
    10: (200, 1),  # Vinland Saga S1
    11: (200, 2),  # Vinland Saga S2
    50: (300, 1),  # orphan: Fribb record without a season block, so not in tvdb_members
    60: (100, 0),  # movie that shares Gintama's TVDB series but is not a TV member
}


def _member(anilist, season, is_tv=True):
    return {"anilist": anilist, "mal": None, "season": season, "is_tv": is_tv,
            "tmdb_id": None, "tmdb_season": None}


_MEMBERS = {
    100: [_member(1, 1), _member(2, 2), _member(3, 3), _member(60, 0, is_tv=False)],
    200: [_member(10, 1), _member(11, 2)],
}


@contextmanager
def fake_season_map():
    with patch("resources.lib.season_map.lookup",
               side_effect=lambda anilist_id=None, mal_id=None: _LOOKUP.get(anilist_id, (None, None))), \
         patch("resources.lib.season_map.members",
               side_effect=lambda tvdb_id: _MEMBERS.get(int(tvdb_id), [])), \
         patch("resources.lib.season_map._idx_ready", return_value=True):
        yield


def _m(i):
    return {"id": i, "idMal": None}


def test_tv_seasons_share_a_franchise_key():
    with fake_season_map():
        assert row_grouping.franchise_key(_m(1)) == "tvdb:100"
        assert row_grouping.franchise_key(_m(2)) == "tvdb:100"
        assert row_grouping.franchise_key(_m(10)) == "tvdb:200"
        assert row_grouping.franchise_key(_m(11)) == "tvdb:200"


def test_orphans_movies_and_unmapped_are_never_grouped():
    with fake_season_map():
        assert row_grouping.franchise_key(_m(50)) == "anilist:50"   # orphan
        assert row_grouping.franchise_key(_m(60)) == "anilist:60"   # movie of tvdb 100
        assert row_grouping.franchise_key(_m(70)) == "anilist:70"   # unmapped
        assert row_grouping.franchise_key({"id": None}) is None
        kept, keys = row_grouping.group([_m(50), _m(60), _m(70)])
    assert [m["id"] for m in kept] == [50, 60, 70]
    assert keys == ["anilist:50", "anilist:60", "anilist:70"]


def test_group_keeps_first_occurrence_in_order():
    with fake_season_map():
        kept, keys = row_grouping.group([_m(2), _m(10), _m(1), _m(70), _m(11), _m(3)])
    assert [m["id"] for m in kept] == [2, 10, 70]
    assert keys == ["tvdb:100", "tvdb:200", "anilist:70"]


def test_group_respects_limit_after_collapsing():
    with fake_season_map():
        kept, _ = row_grouping.group([_m(1), _m(2), _m(3), _m(10), _m(70)], limit=3)
    assert [m["id"] for m in kept] == [1, 10, 70]


def test_group_drops_franchises_already_shown():
    with fake_season_map():
        kept, _ = row_grouping.group([_m(3), _m(10), _m(70)], exclude_keys={"tvdb:100"})
    assert [m["id"] for m in kept] == [10, 70]


def test_group_is_a_no_op_without_index():
    with patch("resources.lib.row_grouping.index_ready", return_value=False):
        kept, keys = row_grouping.group([_m(1), _m(2)])
    assert [m["id"] for m in kept] == [1, 2]
    assert keys == [None, None]


def test_keys_for_skips_unkeyable_entries():
    with fake_season_map():
        assert row_grouping.keys_for([_m(1), _m(2), _m(10), {"id": None}]) == {"tvdb:100", "tvdb:200"}
