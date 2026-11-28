# -*- coding: utf-8 -*-
"""Boot service: sync AniList progress into the local O(1) store at Kodi start.

Registered via addon.xml `<extension point="xbmc.service" library="service.py"/>`.
On start it does one progress sync (when an AniList login exists) so the resume/Play
path is a pure local lookup with no network, then idles, re-syncing hourly and exiting
cleanly on Kodi shutdown. With no token it is a no-op (local-only users rely on local
completion marks).
"""
import time

import xbmc

from resources.lib.auth import has_anilist_token
from resources.lib import favorites
from resources.lib.api import AniListClient, clear_user_state_caches, take_refresh_jobs
from resources.lib.window_state import bump_widget_reload

_RESYNC_INTERVAL = 3600  # re-pull the AniList list hourly while Kodi runs
_REFRESH_BUSY_TICK = 2.5  # while the queue has work (detail + season-list prewarm = ~2 requests per job; stay well under AniList 90/min)
_IDLE_BEFORE_RELOAD = 30  # seconds without remote input before a Home-wide reload is allowed (it resets every row's scroll)
_REFRESH_TICK = 1.5      # seconds between background cache refreshes (one query per tick)


def user_idle(seconds=_IDLE_BEFORE_RELOAD):
    """True when nobody has pressed a key for `seconds`. Reloading widgets while the user scrolls a row
    snaps it back to its first item, so refreshed data is applied only when the remote is idle."""
    try:
        return xbmc.getGlobalIdleTime() >= seconds
    except Exception:
        return True


def sync_now():
    """One progress sync (guarded). Safe to call from boot, the resync loop, or login."""
    if not has_anilist_token():
        return 0
    try:
        count = AniListClient().sync_progress()
        xbmc.log("[8nime] progress sync: %d entries" % count, xbmc.LOGINFO)
        return count
    except Exception as exc:
        xbmc.log("[8nime] progress sync failed: %s" % exc, xbmc.LOGWARNING)
        return 0


def process_one_refresh(client):
    """Run ONE queued stale-while-revalidate refresh. Returns True if its data changed."""
    jobs = take_refresh_jobs(1)
    if not jobs:
        return None            # queue empty
    try:
        return bool(client.refresh_job(jobs[0]))
    except Exception as exc:
        xbmc.log("[8nime] refresh failed: %s" % exc, xbmc.LOGWARNING)
        return False


def process_one_favorite(client):
    """Send ONE due favourites/rating job to AniList. None = nothing due, True/False = done/failed
    (a failed job stays queued with backoff; the local favourite stays regardless)."""
    job = favorites.next_due()
    if job is None:
        return None
    try:
        ok = bool(client.process_job(job))
    except Exception as exc:
        xbmc.log("[8nime] favourites sync failed: %s" % exc, xbmc.LOGWARNING)
        ok = False
    if ok:
        favorites.done(job)
        clear_user_state_caches()
    else:
        favorites.failed(job)
    return ok


def main():
    monitor = xbmc.Monitor()
    sync_now()  # once, as soon as Kodi opens
    client = None
    dirty = False
    busy = False
    next_sync = time.time() + _RESYNC_INTERVAL
    while not monitor.abortRequested():
        if monitor.waitForAbort(_REFRESH_BUSY_TICK if busy else _REFRESH_TICK):
            break
        if time.time() >= next_sync:
            sync_now()
            next_sync = time.time() + _RESYNC_INTERVAL
        client = client or AniListClient()   # one long-lived client: warm session, no imports
        process_one_favorite(client)          # local-first favourites -> AniList, one job per tick
        changed = process_one_refresh(client)
        busy = changed is not None
        if changed is None:
            if dirty and user_idle():         # queue drained, something really changed, nobody is scrolling
                bump_widget_reload()
                dirty = False
        else:
            dirty = dirty or changed


if __name__ == "__main__":
    main()
