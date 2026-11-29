# -*- coding: utf-8 -*-
"""Boot service: sync AniList progress into the local O(1) store at Kodi start.

Registered via addon.xml `<extension point="xbmc.service" library="service.py"/>`.
On start it does one progress sync (when an AniList login exists) so the resume/Play
path is a pure local lookup with no network, then idles, re-syncing hourly and exiting
cleanly on Kodi shutdown. With no token it is a no-op (local-only users rely on local
completion marks).
"""
import threading
import time
from urllib.parse import urlsplit

import xbmc

from resources.lib.auth import has_anilist_token
from resources.lib import favorites, progress, resume
from resources.lib.api import AniListClient, clear_user_state_caches, take_refresh_jobs
from resources.lib.window_state import bump_widget_reload

_RESYNC_INTERVAL = 3600  # re-pull the AniList list hourly while Kodi runs
_REFRESH_BUSY_TICK = 2.5  # while the queue has work (detail + season-list prewarm = ~2 requests per job; stay well under AniList 90/min)
_IDLE_BEFORE_RELOAD = 30
_IDLE_ON_ROW = 600  # even with focus on a row, a reload is fine after 10 min with no input (nobody is scrolling)
_REFRESH_TICK = 1.5      # seconds between background cache refreshes (one query per tick)


# Home widget row containers (skin shortcuts: Continue Watching, My List, Airing ... Upcoming).
_ROW_IDS = (1510, 1520) + tuple(range(23003, 23011))


def user_in_row():
    """True while focus sits on any Home widget row. A Home-wide widget reload resets every row to its
    first item, so refreshed data is applied only when focus is NOT on a row."""
    try:
        return any(xbmc.getCondVisibility("Control.HasFocus(%d)" % cid) for cid in _ROW_IDS)
    except Exception:
        return False


def user_idle(seconds=_IDLE_BEFORE_RELOAD):
    """True when nobody has pressed a key for `seconds`."""
    try:
        return xbmc.getGlobalIdleTime() >= seconds
    except Exception:
        return True


def reload_allowed():
    """Apply refreshed rows only when it cannot move what the user is looking at: focus is off the
    rows, or the screen has been idle long enough that they are not looking (screensaver, away)."""
    return not user_in_row() or user_idle(_IDLE_ON_ROW)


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


# Set when an auto-advance tracker finalized an episode; flushed by main() once focus is
# off the Home rows (a Home-wide reload would otherwise yank the row the user is on).
_ROWS_DIRTY = threading.Event()


def mark_rows_dirty():
    """Ask the service to refresh the Home rows at the next safe moment."""
    _ROWS_DIRTY.set()


def flush_rows_refresh():
    """Reload the Home widgets if a tracker marked them dirty and focus is off the rows.

    Unlike reload_allowed() there is no idle exception: a reload while focus sits on a
    row would reset that row, so the request simply waits until focus leaves the rows.
    Returns True when a reload was issued."""
    if not _ROWS_DIRTY.is_set() or user_in_row():
        return False
    _ROWS_DIRTY.clear()
    bump_widget_reload()
    return True


# Otaku's playlist items are plugin URLs `plugin://plugin.video.otaku/play/<mal>/<episode>`
# (indexers.update_database -> control.xbmc_add_dir -> addon_url; also the Play route's own
# `params['path']`, Main.py PLAY). Query strings are tolerated; anything else is not ours.
_OTAKU_NETLOC = "plugin.video.otaku"


def parse_otaku_play_url(url):
    """(mal_id, episode) for an Otaku episode play URL, else None."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "plugin" or parts.netloc != _OTAKU_NETLOC:
        return None
    segments = parts.path.split("/")[1:]  # path is "/play/<mal>/<episode>"
    if len(segments) != 3 or segments[0] != "play":
        return None
    mal, episode = segments[1], segments[2]
    if not (mal.isdigit() and episode.isdigit()):
        return None
    mal_id, episode_no = int(mal), int(episode)
    if mal_id < 1 or episode_no < 1:
        return None
    return mal_id, episode_no


def _anilist_for_mal(mal_id):
    """AniList id for a MAL id: local progress store first (no network), then one lean
    AniList lookup. Only ever called from a tracker thread, never the Player callback."""
    try:
        for aid, doc in progress._load().items():
            if doc.get("mal_id") is not None and int(doc["mal_id"]) == int(mal_id):
                return int(aid)
    except Exception:
        pass
    try:
        media = AniListClient().get_media_lean(mal_id=int(mal_id))
        if media and media.get("id"):
            return int(media["id"])
    except Exception as exc:
        xbmc.log("[8nime] auto-advance id lookup failed mal=%s: %s" % (mal_id, exc), xbmc.LOGWARNING)
    return None


def _item_path(item):
    for name in ("getfilename", "getPath"):
        try:
            value = getattr(item, name)()
        except Exception:
            continue
        if value:
            return value
    return ""


def _playing_matches(parsed):
    """True unless Kodi's OWN view of what is playing contradicts the playlist item (a stale
    playlist from an earlier session while something else plays). Cheap infolabel reads only."""
    try:
        path = xbmc.getInfoLabel("Player.Filenameandpath") or ""
        if path.startswith("plugin://"):
            return parse_otaku_play_url(path) == parsed
        episode = (xbmc.getInfoLabel("VideoPlayer.Episode") or "").strip()
        if episode.isdigit() and int(episode) != int(parsed[1]):
            return False
    except Exception:
        pass
    return True


class AutoPlayTracker(xbmc.Player):
    """Tracks episodes Kodi auto-advances to from Otaku's playlist.

    The per-play babysitter (resume.babysit) owns the episode the user clicked, which is
    playlist slot 0. Every later Otaku slot starts here: onAVStarted spawns a tracker
    thread (no I/O on the callback thread) that samples and finalizes that episode. The
    thread ends when its item stops or Kodi advances, and the next item's start hands
    the session token over.
    """

    def __init__(self):
        xbmc.Player.__init__(self)
        self._lock = threading.Lock()
        self._wakers = set()

    def onAVStarted(self):
        try:
            playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
            pos = int(playlist.getposition())
            if pos < 1:
                return  # slot 0 is the babysitter's episode (or not a playlist play)
            parsed = parse_otaku_play_url(_item_path(playlist[pos]))
        except Exception:
            return
        if parsed is None or not _playing_matches(parsed):
            return
        # A newly started item makes the previous episode's tracker check its position now.
        self._wake_all()
        self._start_tracking(parsed[0], parsed[1], pos)

    def onPlayBackStopped(self):
        self._wake_all()

    def onPlayBackEnded(self):
        self._wake_all()

    def _wake_all(self):
        with self._lock:
            wakers = list(self._wakers)
        for waker in wakers:
            waker.set()

    def _start_tracking(self, mal_id, episode, start_pos):
        waker = threading.Event()
        with self._lock:
            self._wakers.add(waker)

        def run():
            try:
                _track_episode(mal_id, episode, start_pos, waker)
            finally:
                with self._lock:
                    self._wakers.discard(waker)

        threading.Thread(target=run, name="8nime-autoplay", daemon=True).start()


def _track_episode(mal_id, episode, start_pos, waker):
    """Sample one auto-advanced episode until it ends, then finalize it. Blocking; runs in
    its own thread. Returns the finalized (anilist_id, reason) or None when nothing was
    recorded (unknown show, or superseded by a newer play)."""
    anilist_id = _anilist_for_mal(mal_id)
    if not anilist_id:
        return None
    token = "%s:%s:%f" % (anilist_id, episode, time.time())
    resume._write_session(token)
    monitor = xbmc.Monitor()

    def wait():
        # Sleep one poll, but wake early when a Player callback signals a change. The
        # waitForAbort(0) reads Kodi's abort flag without blocking.
        waker.wait(resume.POLL_SECS)
        waker.clear()
        return monitor.waitForAbort(0)

    last_pos, last_dur, reason = resume.sample_until_end(
        xbmc.Player(),
        start_pos,
        is_superseded=lambda: resume._read_session() != token,
        wait=wait,
    )
    if reason == "superseded":
        return None
    if reason == "ended" and resume._read_session() != token:
        return None
    if not last_pos and not last_dur:
        return None  # never sampled (lookup was slow and Kodi moved on): nothing to record
    resume.finalize(anilist_id, episode, mal_id, last_pos, last_dur)
    mark_rows_dirty()
    return anilist_id, reason


def main():
    monitor = xbmc.Monitor()
    tracker = AutoPlayTracker()  # kept alive for the service's lifetime (Player callbacks)
    sync_now()  # once, as soon as Kodi opens
    client = None
    dirty = False
    busy = False
    next_sync = time.time() + _RESYNC_INTERVAL
    while not monitor.abortRequested():
        if monitor.waitForAbort(_REFRESH_BUSY_TICK if busy else _REFRESH_TICK):
            break
        flush_rows_refresh()
        if time.time() >= next_sync:
            sync_now()
            next_sync = time.time() + _RESYNC_INTERVAL
        client = client or AniListClient()   # one long-lived client: warm session, no imports
        process_one_favorite(client)          # local-first favourites -> AniList, one job per tick
        changed = process_one_refresh(client)
        busy = changed is not None
        if changed is None:
            if dirty and reload_allowed():    # queue drained, something really changed, focus is off the rows
                bump_widget_reload()
                dirty = False
        else:
            dirty = dirty or changed


if __name__ == "__main__":
    main()
