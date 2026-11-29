# -*- coding: utf-8 -*-
import hashlib
import json
import os
import time

import xbmc
import xbmcaddon
import xbmcvfs

ADDON = xbmcaddon.Addon()
CACHE_TTL = 3600
CACHE_DIR = xbmcvfs.translatePath(
    f"special://profile/addon_data/{ADDON.getAddonInfo('id')}/cache/"
)


class ApiCache:
    """Memory + disk cache for GraphQL responses (1 hour TTL)."""

    def __init__(self, ttl=CACHE_TTL):
        self.ttl = ttl
        self._memory = {}
        self._ensure_dir()

    def _ensure_dir(self):
        if not xbmcvfs.exists(CACHE_DIR):
            xbmcvfs.mkdirs(CACHE_DIR)

    # Entries describing the VIEWER's own list state (MediaList / MediaListCollection)
    # carry this key prefix, so a list mutation can drop exactly those -- by filename,
    # without reading any file -- instead of nuking every cached browse/detail
    # response (which made each rating re-fetch the whole UI on a slow device).
    USER_PREFIX = "u-"

    def _key(self, query, variables):
        raw = json.dumps({"q": query, "v": variables or {}}, sort_keys=True, default=str)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return (self.USER_PREFIX + digest) if "MediaList" in query else digest

    def _path(self, key):
        return os.path.join(CACHE_DIR, f"{key}.json")

    def get(self, query, variables=None):
        key = self._key(query, variables)
        now = time.time()

        mem = self._memory.get(key)
        if mem and now - mem["ts"] < self.ttl:
            return mem["data"]

        path = self._path(key)
        if xbmcvfs.exists(path):
            try:
                with xbmcvfs.File(path, "r") as handle:
                    payload = json.loads(handle.read())
                if now - payload.get("ts", 0) < self.ttl:
                    self._memory[key] = payload
                    return payload.get("data")
            except Exception as exc:
                xbmc.log(f"[AniListBingieHelper] Cache read failed: {exc}", xbmc.LOGDEBUG)

        return None

    # Stale-while-revalidate: an entry past its TTL but younger than this is still SHOWN
    # immediately while the boot service refreshes it in the background. Opening Kodi after
    # a few hours used to fire ~8 cold AniList requests at once during startup (2-7s each on
    # a Shield); now the Home rows appear from the last cached copy.
    STALE_MAX_AGE = 3 * 24 * 3600

    def get_stale_entry(self, query, variables=None):
        """(data, age_seconds) for any cached copy, fresh or expired; None when absent."""
        key = self._key(query, variables)
        payload = self._memory.get(key)
        if payload is None:
            path = self._path(key)
            if not os.path.exists(path):
                return None
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
            except Exception:
                return None
        return payload.get("data"), time.time() - (payload.get("ts") or 0)

    def _refresh_dir(self):
        return os.path.join(CACHE_DIR, "refresh")

    def has_entry(self, query, variables=None):
        """True when ANY copy (fresh or stale) of this query is cached -- a stat, no parsing."""
        key = self._key(query, variables)
        return key in self._memory or os.path.exists(self._path(key))

    def queue_refresh(self, query, variables, hook=None, prewarm=False):
        """Ask the boot service to re-fetch this query. One file per query (deduplicated).
        prewarm=True marks a first fetch of something never cached (not a change to announce)."""
        try:
            key = self._key(query, variables)
            folder = self._refresh_dir()
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, key + ".json")
            if os.path.exists(path):
                return False
            tmp = "%s.tmp.%d" % (path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"q": query, "v": variables or {}, "hook": hook, "prewarm": bool(prewarm)}))
            os.replace(tmp, path)
            return True
        except Exception as exc:
            xbmc.log(f"[AniListBingieHelper] queue_refresh failed: {exc}", xbmc.LOGDEBUG)
            return False

    def take_refresh_jobs(self, limit=1):
        """Pop up to `limit` queued refresh jobs (each file is removed as it is taken)."""
        folder = self._refresh_dir()
        try:
            names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
        except OSError:
            return []
        jobs = []
        for name in names[:limit]:
            path = os.path.join(folder, name)
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    jobs.append(json.load(handle))
            except Exception:
                pass
            try:
                os.remove(path)
            except OSError:
                pass
        return jobs

    def get_stale(self, query, variables=None):
        """Return cached data even past TTL — used when API is rate-limited."""
        key = self._key(query, variables)
        mem = self._memory.get(key)
        if mem:
            return mem.get("data")

        path = self._path(key)
        if xbmcvfs.exists(path):
            try:
                with xbmcvfs.File(path, "r") as handle:
                    payload = json.loads(handle.read())
                return payload.get("data")
            except Exception:
                pass
        return None

    def set(self, query, variables, data):
        if data is None:
            return
        key = self._key(query, variables)
        # "v" (the query variables) is stored so clear_matching can find one title's entries
        # without knowing their hashed keys. It is written BEFORE "data" (see _stored_vars).
        payload = {"ts": time.time(), "v": variables or {}, "data": data}
        self._memory[key] = payload
        path = self._path(key)
        try:
            # Atomic write (tmp + os.replace) so a concurrent reader (the detail dialog
            # fires bursts of identical queries across processes) never sees a torn file
            # and re-fetches needlessly (R3-6). CACHE_DIR is a real translated path.
            tmp = "%s.tmp.%d" % (path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload))
            os.replace(tmp, path)
        except Exception as exc:
            xbmc.log(f"[AniListBingieHelper] Cache write failed: {exc}", xbmc.LOGDEBUG)

    def stats(self):
        """Return disk cache file count and approximate size in bytes."""
        count = 0
        size = 0
        try:
            for name in xbmcvfs.listdir(CACHE_DIR)[1]:
                if not name.endswith(".json"):
                    continue
                path = os.path.join(CACHE_DIR, name)
                if not xbmcvfs.exists(path):
                    continue
                count += 1
                try:
                    st = xbmcvfs.Stat(path)
                    st_size = st.st_size() if callable(getattr(st, "st_size", None)) else st.st_size
                    size += int(st_size)
                except Exception:
                    pass
        except Exception:
            pass
        return count, size

    def clear_expired(self):
        """Remove on-disk entries past TTL. Returns number of files deleted."""
        now = time.time()
        removed = 0
        try:
            for name in xbmcvfs.listdir(CACHE_DIR)[1]:
                if not name.endswith(".json"):
                    continue
                path = os.path.join(CACHE_DIR, name)
                try:
                    with xbmcvfs.File(path, "r") as handle:
                        payload = json.loads(handle.read())
                    if now - payload.get("ts", 0) >= self.ttl:
                        xbmcvfs.delete(path)
                        removed += 1
                        key = name[:-5]
                        self._memory.pop(key, None)
                except Exception:
                    try:
                        xbmcvfs.delete(path)
                        removed += 1
                    except Exception:
                        pass
        except Exception as exc:
            xbmc.log(f"[AniListBingieHelper] Cache expiry cleanup failed: {exc}", xbmc.LOGDEBUG)
        return removed

    def clear_user_state(self):
        """Drop only the viewer's list-state entries (memory + disk). Returns files removed."""
        for key in [k for k in self._memory if k.startswith(self.USER_PREFIX)]:
            self._memory.pop(key, None)
        removed = 0
        try:
            for name in xbmcvfs.listdir(CACHE_DIR)[1]:
                if name.startswith(self.USER_PREFIX) and name.endswith(".json"):
                    if xbmcvfs.delete(os.path.join(CACHE_DIR, name)):
                        removed += 1
        except Exception as exc:
            xbmc.log(f"[AniListBingieHelper] User-state cache clear failed: {exc}", xbmc.LOGERROR)
        return removed

    # Read at most this much of an entry to recover its variables: the "v" object sits at
    # the head of the file, so a title refresh never parses a 150 KB detail response.
    _VARS_HEAD_BYTES = 4096

    @classmethod
    def _stored_vars(cls, path):
        """The query variables saved with an on-disk entry, or None when the entry predates
        them or cannot be read. Only the file head is read; a full parse is the fallback."""
        try:
            with open(path, "r", encoding="utf-8") as handle:
                head = handle.read(cls._VARS_HEAD_BYTES)
        except OSError:
            return None
        marker = head.find(', "data": ')
        if marker != -1:
            try:
                payload = json.loads(head[:marker] + "}")
                return payload.get("v")
            except ValueError:
                pass  # marker text inside a variable value: fall through to a full parse
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return (json.load(handle) or {}).get("v")
        except (OSError, ValueError, AttributeError):
            return None

    def clear_matching(self, predicate):
        """Drop every entry (memory + disk) whose saved query variables satisfy `predicate`.
        Entries written before variables were saved are left alone. Returns files removed."""
        for key in [k for k, p in self._memory.items() if predicate(p.get("v"))]:
            self._memory.pop(key, None)
        removed = 0
        try:
            names = os.listdir(CACHE_DIR)
        except OSError:
            return removed
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(CACHE_DIR, name)
            variables = self._stored_vars(path)
            if variables is None or not predicate(variables):
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
            self._memory.pop(name[:-5], None)
        return removed

    def clear_all(self):
        """Remove all cached API responses from memory and disk."""
        self._memory.clear()
        removed = 0
        try:
            for name in xbmcvfs.listdir(CACHE_DIR)[1]:
                if not name.endswith(".json"):
                    continue
                path = os.path.join(CACHE_DIR, name)
                if xbmcvfs.delete(path):
                    removed += 1
        except Exception as exc:
            xbmc.log(f"[AniListBingieHelper] Cache clear failed: {exc}", xbmc.LOGERROR)
        return removed


def get_api_cache():
    return ApiCache()


def format_cache_size(num_bytes):
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"
