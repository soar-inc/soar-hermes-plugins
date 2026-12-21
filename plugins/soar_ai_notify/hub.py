"""Is this Soar AI chat private (Incognito)? Asked of the Hub, which is where private chats are recorded
(``session_visibility``, written by ``PUT /hub/visibility`` and by the Google-read rule).

Fail closed: the answer is "send" only when the Hub answers 200 with exactly this profile and chat and
``"private": false``. Anything else (no token, Hub down, a timeout, 404 for a chat it doesn't know,
``private: true``, ``undecided``, a malformed answer) means "can't confirm", and nothing is sent.

At the pinned Hermes and Hub there is no route a machine caller can use for this: ``GET
/hub/visibility?profile=`` answers only the profile's owner or an admin with their own sign-in, and can't
tell an unknown chat from a public one. The plugin asks the proposed route
``GET {hub}/hub/visibility/check?profile=<p>&session_id=<s>`` with ``Authorization: Bearer <token>``
(path configurable); until the Hub owner adds it, every check fails closed and nothing is sent.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from urllib.parse import urlencode

from . import transport as http

logger = logging.getLogger(__name__)

PUBLIC_TTL_S = 30.0  # a confirmed "not private" is reused this long (a chat can be made private later)
PRIVATE_TTL_S = 600.0  # a private chat stays private for this plugin's purposes
MAX_ENTRIES = 2048


class PrivacyChecker:
    def __init__(self, settings, transport=None, clock=time.monotonic):
        self._settings = settings
        self._transport = transport or http.request
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str], tuple[bool, float]] = {}

    def confirmed_not_private(self, profile: str, session_id: str) -> bool:
        key = (profile, session_id)
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now < hit[1]:
                return hit[0]
        answer = self._ask(profile, session_id)
        if answer is None:
            return False  # can't confirm: never cached, asked again next time
        with self._lock:
            if len(self._cache) >= MAX_ENTRIES:
                self._cache.clear()
            self._cache[key] = (answer, now + (PUBLIC_TTL_S if answer else PRIVATE_TTL_S))
        return answer

    def _ask(self, profile: str, session_id: str) -> bool | None:
        """True: the Hub says not private. False: the Hub says private. None: no usable answer."""
        s = self._settings
        if not s.hub_url or not s.hub_token or not profile:
            return None
        url = s.hub_url + s.hub_check_path + "?" + urlencode({"profile": profile, "session_id": session_id})
        headers = {"accept": "application/json", "authorization": "Bearer " + s.hub_token}
        try:
            res = self._transport("GET", url, headers, None)
        except http.TransportError as exc:
            logger.warning("soar-ai-notify: Hub privacy check: no answer (%s); not sent", exc)
            return None
        if res.status != 200:
            logger.warning("soar-ai-notify: Hub privacy check: HTTP %s; not sent", res.status)
            return None
        try:
            doc = json.loads(res.body or b"null")
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(doc, dict) or doc.get("session_id") != session_id or doc.get("profile") != profile:
            return None
        if doc.get("undecided"):
            return None
        private = doc.get("private")
        if private is False:
            return True
        if private is True:
            return False
        return None
