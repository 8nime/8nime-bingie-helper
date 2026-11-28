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
from resources.lib.api import AniListClient, take_refresh_jobs
from resources.lib.window_state import bump_widget_reload

_RESYNC_INTERVAL = 3600  # re-pull the AniList list hourly while Kodi runs
_REFRESH_TICK = 1.5      # seconds between background cache refreshes (one query per tick)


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


def main():
    monitor = xbmc.Monitor()
    sync_now()  # once, as soon as Kodi opens
    client = None
    dirty = False
    next_sync = time.time() + _RESYNC_INTERVAL
    while not monitor.abortRequested():
        if monitor.waitForAbort(_REFRESH_TICK):
            break
        if time.time() >= next_sync:
            sync_now()
            next_sync = time.time() + _RESYNC_INTERVAL
        client = client or AniListClient()   # one long-lived client: warm session, no imports
        changed = process_one_refresh(client)
        if changed is None:
            if dirty:                         # queue drained and something really changed
                bump_widget_reload()
                dirty = False
        else:
            dirty = dirty or changed


if __name__ == "__main__":
    main()
