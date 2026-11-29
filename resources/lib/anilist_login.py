# -*- coding: utf-8 -*-
"""Helper-native AniList login: a QR + token dialog (TV-friendly).

The dialog runs a short-lived pairing server on the device. The user scans the
QR with a phone, authorises AniList through the armkai OAuth proxy, and pastes
the token into the phone page; the server hands it to this dialog, which then
completes the login. The token can also be pasted into the TV field as a
fallback. Either way the token is validated against AniList's Viewer{} and
stored by auth.py, which also mirrors it into Otaku when that addon is installed."""
import os
import threading

import xbmcaddon
import xbmcgui

from resources.lib import api, auth, pairing

ADDON = xbmcaddon.Addon()
ADDON_NAME = ADDON.getAddonInfo("name")
ADDON_PATH = ADDON.getAddonInfo("path")

ARMKAI_URL = "https://armkai.vercel.app/api/anilist"
_QR_IMAGE = os.path.join(ADDON_PATH, "resources", "media", "anilist_login_qr.png")

_TOKEN_EDIT = 1001
_AUTHORIZE = 1002
_CANCEL = 1003
_BACK_ACTIONS = (9, 10, 92)  # PARENT_DIR / PREVIOUS_MENU / NAV_BACK


class AniListLoginDialog(xbmcgui.WindowXMLDialog):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.token = ""
        self.proceed = False
        self._lock = threading.Lock()
        self._pairing = None
        self._pair_thread = None
        self._pair_stop = None
        self._qr_file = None

    def onInit(self):
        self.setProperty("qr_code", _QR_IMAGE)
        self.setProperty("armkai_url", ARMKAI_URL)
        self._start_pairing()
        try:
            self.setFocusId(_TOKEN_EDIT)
        except Exception:
            pass

    def doModal(self):
        # Every exit path (Save, Cancel, back, phone completion, exception) ends
        # here, so the pairing port is always released.
        try:
            super().doModal()
        finally:
            self._stop_pairing()

    def _start_pairing(self):
        """Start the phone pairing server. Any failure leaves the dialog as it was."""
        if self._pairing is not None:
            return
        try:
            server = pairing.PairingServer(auth_url=ARMKAI_URL).start()
        except Exception:
            return
        url = server.url
        if not url:
            server.stop()
            return
        self._pairing = server
        self.setProperty("pair_url", url)
        png = pairing.make_qr_png(url)
        if png:
            self._qr_file = png
            self.setProperty("qr_code", png)
        self._pair_stop = threading.Event()
        self._pair_thread = threading.Thread(
            target=self._watch_pairing, args=(server, self._pair_stop),
            name="8nime-anilist-pairing", daemon=True,
        )
        self._pair_thread.start()

    def _watch_pairing(self, server, stop_event):
        while not stop_event.is_set():
            token = server.wait_for_token(timeout=0.5)
            if token:
                self._complete_from_pairing(token)
                return
            if server.stopped:
                if not stop_event.is_set():
                    self.setProperty("pair_url", "Code expired. Close and reopen to try again.")
                return

    def _complete_from_pairing(self, token):
        # Same outcome as the Save button, reached from a background thread.
        # Window.close() is safe to call from here; doModal returns afterwards.
        with self._lock:
            if self.proceed:
                return
            self.token = token
            self.proceed = True
        self.close()

    def _stop_pairing(self):
        if self._pair_stop is not None:
            self._pair_stop.set()
        server, self._pairing = self._pairing, None
        if server is not None:
            server.stop()
        qr_file, self._qr_file = self._qr_file, None
        if qr_file:
            try:
                os.remove(qr_file)
            except OSError:
                pass

    def _field_text(self):
        try:
            return (self.getControl(_TOKEN_EDIT).getText() or "").strip()
        except Exception:
            return ""

    def _submit(self):
        self.token = self._field_text()
        self.proceed = True
        self.close()

    def onClick(self, controlId):
        if controlId == _AUTHORIZE:
            self._submit()
        elif controlId == _TOKEN_EDIT:
            # OK/Select on the field (D-pad route) submits like Save, but never
            # with an empty field: stay on the dialog so the user can paste.
            if self._field_text():
                self._submit()
        elif controlId == _CANCEL:
            self.close()

    def onAction(self, action):
        if action.getId() in _BACK_ACTIONS:
            self.close()


def prompt_login():
    """Show the QR/token dialog, validate the token, store it. True on success."""
    dialog = AniListLoginDialog("anilist_login.xml", ADDON_PATH, "Default", "1080i")
    dialog.doModal()
    proceed, token = dialog.proceed, (dialog.token or "").strip()
    del dialog
    if not proceed or not token:
        return False
    viewer = api.validate_token(token)
    if not viewer:
        xbmcgui.Dialog().ok(
            ADDON_NAME,
            "That AniList token didn't work. Copy the whole token from the login "
            "page and try again.",
        )
        return False
    auth.set_anilist_token(token, viewer.get("name", ""))
    # Favourites / ratings made while logged out are queued for the account (background queue,
    # no network here). Must run before the sync so the sync reads the account it will extend.
    try:
        from resources.lib.api import AniListClient
        AniListClient().migrate_local_to_account()
    except Exception:
        pass
    # Populate the local O(1) progress store immediately so resume works without
    # waiting for the next boot's service sync.
    try:
        from resources.lib.api import AniListClient
        AniListClient().sync_progress()
    except Exception:
        pass
    xbmcgui.Dialog().notification(
        ADDON_NAME, "Logged in as %s" % (viewer.get("name") or "AniList"),
        xbmcgui.NOTIFICATION_INFO,
    )
    return True


def logout():
    """Confirm, then clear the helper (and mirrored Otaku) token. True if cleared."""
    if not auth.has_anilist_token():
        xbmcgui.Dialog().notification(
            ADDON_NAME, "Not logged in to AniList", xbmcgui.NOTIFICATION_INFO
        )
        return False
    if not xbmcgui.Dialog().yesno(ADDON_NAME, "Log out of AniList?"):
        return False
    auth.clear_anilist_token()
    xbmcgui.Dialog().notification(
        ADDON_NAME, "Logged out of AniList", xbmcgui.NOTIFICATION_INFO
    )
    return True
