# -*- coding: utf-8 -*-
"""begin_call() must give a reused interpreter fresh-process semantics."""
import pytest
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


def test_flatten_seasons_is_read_once_per_process_not_per_item(monkeypatch):
    """Per-item Addon() construction cost ~9ms each on a Shield; it must be memoised."""
    from resources.lib import playback
    calls = {"n": 0}
    monkeypatch.setattr(playback, "_read_flatten_seasons", lambda: (calls.__setitem__("n", calls["n"] + 1), True)[1])
    playback.reset_flatten_seasons_cache()
    paths = [playback.browse_show_path(m) for m in range(1, 21)]
    assert calls["n"] == 1
    assert all("info=flatseasons" in p for p in paths)
    playback.reset_flatten_seasons_cache()          # lifecycle.begin_call() does this between calls
    playback.browse_show_path(1)
    assert calls["n"] == 2



class TestPrecomputedTmdbId:
    """Browse items carry their resolved tmdb_id so warm calls never load the season map."""

    def _page(self):
        return {"Page": {"media": [{"id": 101, "idMal": 5}, {"id": 102, "idMal": 6}, {"id": 103, "idMal": None}]}}

    def test_fetch_annotates_items_with_a_mal_id(self, monkeypatch):
        from resources.lib import identity
        monkeypatch.setattr(identity, "to_tmdb_id", lambda anilist_id=None, mal_id=None: 777 if mal_id == 5 else None)
        page = self._page()
        api._annotate_tmdb_ids(page)
        m = page["Page"]["media"]
        assert m[0]["_tmdb"] == "777"        # real mapped id
        assert m[1]["_tmdb"] == "6"          # unmapped -> falls back to the mal id string, like _tmdb_id_str
        assert "_tmdb" not in m[2]           # no mal id -> build_item skips it anyway

    def test_build_item_uses_the_precomputed_id_without_touching_the_map(self, monkeypatch):
        from resources.lib import identity, listitems
        monkeypatch.setattr(identity, "to_tmdb_id", lambda **k: (_ for _ in ()).throw(AssertionError("season map touched")))
        li = listitems.build_item({"id": 101, "idMal": 5, "format": "TV", "episodes": 12, "_tmdb": "777",
                                   "title": {"romaji": "T"}, "coverImage": {"large": "http://x/p.jpg"}})
        assert li.getProperty("tmdb_id") == "777"

    def test_items_without_the_annotation_still_resolve_via_the_lookup(self, monkeypatch):
        from resources.lib import identity, listitems
        monkeypatch.setattr(identity, "to_tmdb_id", lambda anilist_id=None, mal_id=None: 4242)
        li = listitems.build_item({"id": 101, "idMal": 5, "format": "TV", "episodes": 12,
                                   "title": {"romaji": "T"}, "coverImage": {"large": "http://x/p.jpg"}})
        assert li.getProperty("tmdb_id") == "4242"

    def test_browse_stores_the_annotation_in_the_cache(self, monkeypatch):
        from resources.lib import identity
        monkeypatch.setattr(identity, "to_tmdb_id", lambda anilist_id=None, mal_id=None: 31337)
        api._CACHE.clear_all()
        client = api.AniListClient()
        monkeypatch.setattr(api, "_MIN_REQUEST_INTERVAL", 0)

        class Resp:
            status_code = 200
            headers = {}
            text = ""

            def json(self):
                return {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "media": [{"id": 1, "idMal": 9}]}}}

        monkeypatch.setattr(client._session, "post", lambda *a, **k: Resp())
        media, _ = client.browse({"type": "ANIME", "page": 1, "perpage": 20})
        assert media[0]["_tmdb"] == "31337"
        again, _ = client.browse({"type": "ANIME", "page": 1, "perpage": 20})     # served from cache
        assert again[0]["_tmdb"] == "31337"


class TestStaleWhileRevalidate:
    """Expired content is shown immediately and refreshed by the boot service; the viewer's own
    state and mutations are never served stale."""

    Q = "query { Page { media { id } } }"

    def _client(self, monkeypatch, ttl=3600):
        api._CACHE.clear_all()
        api._CACHE._memory.clear()
        api._CACHE.ttl = ttl
        client = api.AniListClient()
        monkeypatch.setattr(api, "_MIN_REQUEST_INTERVAL", 0)

        class Net:
            calls = 0

            def post(self, *a, **k):
                Net.calls += 1
                raise RuntimeError("offline")      # _post falls back to the stale copy on failure

        client._net = Net
        client._session = Net()
        return client

    def teardown_method(self):
        api._CACHE.ttl = 3600
        api._CACHE.clear_all()

    def test_expired_entry_is_served_immediately_and_a_refresh_is_queued(self, monkeypatch):
        client = self._client(monkeypatch)
        api._CACHE.set(self.Q, {"p": 1}, {"Page": {"media": [{"id": 1}]}})
        api._CACHE.ttl = 0                                   # now "expired"
        assert client._post(self.Q, {"p": 1}) == {"Page": {"media": [{"id": 1}]}}   # no network
        assert client._net.calls == 0
        jobs = api._CACHE.take_refresh_jobs(5)
        assert len(jobs) == 1 and jobs[0]["q"] == self.Q and jobs[0]["v"] == {"p": 1}
        assert api._CACHE.take_refresh_jobs(5) == []         # taken exactly once

    def test_the_same_query_is_queued_only_once(self, monkeypatch):
        client = self._client(monkeypatch)
        api._CACHE.set(self.Q, {}, {"x": 1}); api._CACHE.ttl = 0
        client._post(self.Q, {}); client._post(self.Q, {})
        assert len(api._CACHE.take_refresh_jobs(5)) == 1

    def test_viewer_state_and_mutations_are_never_served_stale(self, monkeypatch):
        client = self._client(monkeypatch)
        for q in ("query { MediaList(userId: 1) { id } }", "query { Viewer { id } }",
                  "mutation { SaveMediaListEntry(mediaId: 1) { id } }"):
            api._CACHE.set(q, {}, {"data": 1}); api._CACHE.ttl = 0
            before = client._net.calls
            client._post(q, {})
            assert client._net.calls > before, q               # it went to the network, not the stale copy
            api._CACHE.ttl = 3600
        assert api._CACHE.take_refresh_jobs(5) == []

    def test_too_old_entries_are_not_served(self, monkeypatch):
        client = self._client(monkeypatch)
        api._CACHE.set(self.Q, {}, {"x": 1}); api._CACHE.ttl = 0
        api._CACHE._memory[api._CACHE._key(self.Q, {})]["ts"] -= 4 * 24 * 3600   # 4 days old
        client._post(self.Q, {})
        assert client._net.calls >= 1                          # too old: network attempted, not served stale

    def test_refresh_job_refetches_stores_and_reports_change(self, monkeypatch):
        client = self._client(monkeypatch)
        api._CACHE.set(self.Q, {}, {"Page": {"media": [{"id": 1, "idMal": 5}]}}); api._CACHE.ttl = 0
        monkeypatch.setattr(client, "_post", lambda q, v=None, **k: (_ for _ in ()).throw(AssertionError) if not k.get("force_refresh") else {"Page": {"media": [{"id": 2}]}})
        assert client.refresh_job({"q": self.Q, "v": {}, "hook": None}) is True      # data differs -> changed
        monkeypatch.setattr(client, "_post", lambda q, v=None, **k: {"Page": {"media": [{"id": 1, "idMal": 5}]}})
        assert client.refresh_job({"q": self.Q, "v": {}, "hook": None}) is False     # same data -> unchanged

    def test_service_processes_one_job_per_call_and_reports_change(self, monkeypatch):
        import service
        api._CACHE.clear_all()
        api._CACHE.queue_refresh("query { A }", {}); api._CACHE.queue_refresh("query { B }", {})

        class FakeClient:
            seen = []

            def refresh_job(self, job):
                self.seen.append(job["q"]); return True

        c = FakeClient()
        assert service.process_one_refresh(c) is True and len(c.seen) == 1
        assert service.process_one_refresh(c) is True and len(c.seen) == 2
        assert service.process_one_refresh(c) is None         # queue drained


def test_browse_items_seed_the_lean_media_cache_so_play_next_needs_no_request(monkeypatch):
    from resources.lib import identity
    monkeypatch.setattr(identity, "to_tmdb_id", lambda anilist_id=None, mal_id=None: 1)
    api._CACHE.clear_all()
    api._MEDIA_CACHE.clear()
    page = {"Page": {"media": [{"id": 11, "idMal": 5, "episodes": 170, "title": {"romaji": "BC"}}]}}
    api._annotate_tmdb_ids(page)
    client = api.AniListClient()

    class Boom:
        def post(self, *a, **k):
            raise AssertionError("network hit")

    client._session = Boom()
    media = client.get_media_lean(mal_id=5)            # what trakt_upnext calls
    assert media["episodes"] == 170 and media["id"] == 11
    assert "_tmdb" not in media                         # internal annotation is not leaked into the record


def test_next_up_resolves_only_the_most_recent_entries_in_one_batch(monkeypatch):
    from resources.lib import progress
    api._MEDIA_CACHE.clear()
    for i in range(1, 41):                                    # 40 tracked titles
        progress.apply_anilist(1000 + i, 5000 + i, 3, total=12, updated_at=1000 + i)
    client = api.AniListClient()
    asked = {}
    monkeypatch.setattr(client, "get_media_many", lambda ids: asked.setdefault("ids", list(ids)) and {})
    client.next_up()
    assert len(asked["ids"]) == api._NEXT_UP_MAX_CANDIDATES == 24
