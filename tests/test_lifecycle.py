# -*- coding: utf-8 -*-
"""begin_call() must give a reused interpreter fresh-process semantics."""
from resources.lib import api, lifecycle, perf, progress, resume


def test_clears_in_process_caches():
    api._MEDIA_CACHE[1] = {"id": 1}
    api._FRANCHISE_CACHE[2] = {"x": 1}
    api._CACHE._memory["k"] = {"ts": 0, "data": {}}
    lifecycle.begin_call()
    assert api._MEDIA_CACHE == {} and api._FRANCHISE_CACHE == {}
    assert api._CACHE._memory == {}


def test_progress_and_resume_reread_from_disk():
    progress._CACHE = {"stale": {}}
    resume._CACHE = {"stale": {}}
    lifecycle.begin_call()
    assert progress._CACHE is None and resume._CACHE is None


def test_addon_handles_are_refreshed():
    from resources.lib import playback
    old = playback.ADDON
    lifecycle.begin_call()
    assert playback.ADDON is not old


def test_perf_window_restarts():
    perf.hit(); perf.net(0.5)
    lifecycle.begin_call()
    assert perf._stats == {"reqs": 0, "hits": 0, "stale": 0, "net": 0.0}


def test_http_session_is_shared_and_auth_follows_token(monkeypatch):
    monkeypatch.setattr(api, "get_anilist_token", lambda: "tok")
    a = api.AniListClient()
    assert a._session.headers["Authorization"] == "Bearer tok"
    monkeypatch.setattr(api, "get_anilist_token", lambda: "")
    b = api.AniListClient()
    assert b._session is a._session
    assert "Authorization" not in b._session.headers


def test_detail_fetch_seeds_medialist_cache(monkeypatch):
    """One Media request must also answer the follow-up MediaList read (no 2nd request)."""
    calls = []

    class Resp:
        status_code = 200
        headers = {}
        text = ""

        def __init__(self, data):
            self._d = data

        def json(self):
            return {"data": self._d}

    def fake_post(url, json=None, timeout=None):
        calls.append(json["query"])
        if "Viewer" in json["query"] and "Media(" not in json["query"]:
            return Resp({"Viewer": {"id": 7}})
        return Resp({"Media": {"id": 99, "idMal": 5, "mediaListEntry":
                               {"id": 3, "progress": 2, "status": "CURRENT", "score": 85}}})

    monkeypatch.setattr(api, "get_anilist_token", lambda: "tok")
    monkeypatch.setattr(api, "has_anilist_token", lambda: True)
    api._CACHE.clear_all()
    client = api.AniListClient()
    monkeypatch.setattr(client._session, "post", fake_post)
    monkeypatch.setattr(api, "_MIN_REQUEST_INTERVAL", 0)

    media = client.get_media(anilist_id=99)
    assert "mediaListEntry" not in media            # not leaked into the cached media
    n = len(calls)
    state = client.list_state(99)                    # served from the seeded cache slot
    assert len(calls) == n
    assert state["rating"] == "like"


def test_get_media_lean_prefers_cached_full_detail_else_one_small_request(monkeypatch):
    api._CACHE.clear_all()
    api._MEDIA_CACHE.clear()
    client = api.AniListClient()
    monkeypatch.setattr(api, "_MIN_REQUEST_INTERVAL", 0)
    queries = []

    class Resp:
        status_code = 200
        headers = {}
        text = ""

        def json(self):
            return {"data": {"Media": {"id": 1, "idMal": 21, "episodes": 1100}}}

    monkeypatch.setattr(client._session, "post",
                        lambda url, json=None, timeout=None: (queries.append(json["query"]), Resp())[1])
    # 1) nothing cached -> exactly one request, and it is the LEAN query (no cast/relations)
    media = client.get_media_lean(mal_id=21)
    assert media["episodes"] == 1100 and len(queries) == 1
    assert "characters" not in queries[0] and "relations" not in queries[0]
    # 2) the lean read must NOT poison the full-media cache the detail view reads
    assert 21 not in api._MEDIA_CACHE
    # 3) a cached full detail is reused (richer, free): no second request
    api._CACHE.set(api.MEDIA_DETAIL_QUERY, {"type": "ANIME", "idMal": 99},
                   {"Media": {"id": 2, "idMal": 99, "episodes": 12, "characters": {}}})
    assert client.get_media_lean(mal_id=99)["episodes"] == 12
    assert len(queries) == 1
