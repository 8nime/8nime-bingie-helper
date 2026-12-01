# -*- coding: utf-8 -*-
"""Franchise keys and in-row grouping (resources/lib/row_grouping.py)."""
import os
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from resources.lib import row_grouping, season_map, store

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


# --- Persistent franchise-key cache ------------------------------------------------------

@pytest.fixture(autouse=True)
def _fresh_process():
    """Every test starts with an empty in-memory key cache (a new 'plugin process')."""
    row_grouping._reset_for_process()
    yield
    row_grouping._reset_for_process()


@pytest.fixture
def index_dir(tmp_path, monkeypatch):
    """A ready sharded index on disk (its ready marker is the cache stamp source) and a profile
    dir holding franchise_keys.json. season_map lookups are still faked by fake_season_map()."""
    idx = tmp_path / "season_map_idx"
    idx.mkdir()
    (idx / "ready.json").write_text('{"format": 3}')
    monkeypatch.setattr(season_map, "_idx_dir", lambda: str(idx))
    monkeypatch.setattr(season_map, "_cache_path", lambda: str(tmp_path / "season_map.json"))
    profile = tmp_path / "profile"
    monkeypatch.setattr(store, "profile_dir", lambda: str(profile))
    return idx


@contextmanager
def counting_season_map():
    """fake_season_map() that counts every season_map.lookup / members call."""
    calls = {"n": 0}

    def lookup(anilist_id=None, mal_id=None):
        calls["n"] += 1
        return _LOOKUP.get(anilist_id, (None, None))

    def members(tvdb_id):
        calls["n"] += 1
        return _MEMBERS.get(int(tvdb_id), [])

    with patch("resources.lib.season_map.lookup", side_effect=lookup), \
         patch("resources.lib.season_map.members", side_effect=members), \
         patch("resources.lib.season_map._idx_ready", return_value=True):
        yield calls


def _ids(media):
    return [m["id"] for m in media]


def test_warm_key_cache_makes_no_season_map_calls(index_dir):
    media = [_m(i) for i in (1, 2, 10, 11, 70)]
    with counting_season_map() as calls:
        cold, _ = row_grouping.group(media)
        assert calls["n"] > 0
        row_grouping._reset_for_process()        # next plugin call: only the JSON file survives
        calls["n"] = 0
        warm, keys = row_grouping.group(media)
        assert calls["n"] == 0
        assert row_grouping.keys_for(media) == {"tvdb:100", "tvdb:200", "anilist:70"}
        assert calls["n"] == 0
    assert _ids(cold) == _ids(warm) == [1, 10, 70]
    assert keys == ["tvdb:100", "tvdb:200", "anilist:70"]


def test_rewritten_season_map_invalidates_cached_keys(index_dir):
    with counting_season_map():
        row_grouping.group([_m(1), _m(10)])
    ready = index_dir / "ready.json"                       # the index was rebuilt
    st = ready.stat()
    os.utime(ready, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))
    row_grouping._reset_for_process()
    with counting_season_map() as calls:
        _kept, keys = row_grouping.group([_m(1), _m(10)])
    assert calls["n"] > 0
    assert keys == ["tvdb:100", "tvdb:200"]


def test_cache_file_with_another_stamp_is_ignored(index_dir):
    path = store.store_path("franchise_keys.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write('{"stamp": "some-old-map", "keys": {"1": "tvdb:999"}}')
    with counting_season_map() as calls:
        _kept, keys = row_grouping.group([_m(1)])
    assert keys == ["tvdb:100"]
    assert calls["n"] > 0


def test_stamp_needs_a_ready_index(index_dir):
    assert row_grouping._stamp() is not None
    (index_dir / "ready.json").unlink()
    assert row_grouping._stamp() is None


def test_nothing_is_cached_without_a_ready_index(index_dir):
    (index_dir / "ready.json").unlink()                    # index missing: stamp is None
    with counting_season_map():
        kept, keys = row_grouping.group([_m(1), _m(2), _m(70)])
        assert row_grouping.franchise_key(_m(10)) == "tvdb:200"
    assert _ids(kept) == [1, 70] and keys == ["tvdb:100", "anilist:70"]
    assert not os.path.exists(store.store_path("franchise_keys.json"))
    assert row_grouping._mem is None


def test_one_flush_per_grouping_call(index_dir):
    writes = []
    real_write = store.atomic_write_json

    def spy(path, data):
        writes.append(path)
        real_write(path, data)

    media = [_m(i) for i in (1, 2, 10, 11, 70)]
    with patch("resources.lib.store.atomic_write_json", side_effect=spy), counting_season_map():
        row_grouping.group(media)                          # cold: one write
        assert len(writes) == 1
        row_grouping.group(media)                          # warm: nothing new, no write
        assert len(writes) == 1
        row_grouping.group([_m(3), _m(50)])                # new keys: one write
        assert len(writes) == 2
        with row_grouping.batch():                         # nested calls share one flush
            row_grouping.group([_m(60)])
            row_grouping.keys_for([_m(61)])
            row_grouping.group([_m(62)])
        assert len(writes) == 3
