"""soar-id machine token for ``svc:hermes-notify`` (client_credentials), reused until shortly before it
expires and never longer than 5 minutes.

Follows soar-id's INTEGRATOR-GUIDE Step 7: ``POST {issuer}/token`` with HTTP Basic client
authentication and ``grant_type=client_credentials`` (the audience is fixed by the registration), read
``expires_in`` off the answer, and cool down after a failed mint instead of looping (429 honours
``Retry-After``). A 401 from Comms never triggers a re-mint (that is the caller's rule).
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from urllib.parse import quote, urlencode

from . import transport as http

logger = logging.getLogger(__name__)

MAX_REUSE_S = 300.0  # the owner's rule: a token is reused for at most 5 minutes
MIN_MARGIN_S = 30.0  # renew at least this long before expiry
CONFIG_COOLDOWN_S = 300.0  # a refused mint (bad secret, no grant) is tried again after this
TRANSIENT_COOLDOWN_S = 30.0  # no answer / 5xx


def _claims(token: str) -> dict:
    """The JWT payload, unverified: only to log ``aud`` and ``soar_role`` and check the audience."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        doc = json.loads(base64.urlsafe_b64decode(part.encode()))
        return doc if isinstance(doc, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class TokenProvider:
    def __init__(self, settings, transport=None, clock=time.monotonic):
        self._settings = settings
        self._transport = transport or http.request
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._renew_at = 0.0
        self._cooldown_until = 0.0

    def get(self) -> str | None:
        """A currently valid access token, or None when none can be had right now."""
        with self._lock:
            now = self._clock()
            if self._token and now < self._renew_at:
                return self._token
            self._token = None
            if now < self._cooldown_until:
                return None
            return self._mint(now)

    def _mint(self, now: float) -> str | None:
        s = self._settings
        if not s.token_url or not s.client_secret:
            return None
        basic = base64.b64encode(
            f"{quote(s.client_id, safe='')}:{quote(s.client_secret, safe='')}".encode()).decode()
        headers = {"content-type": "application/x-www-form-urlencoded", "accept": "application/json",
                   "authorization": "Basic " + basic}
        body = urlencode({"grant_type": "client_credentials"}).encode()
        try:
            res = self._transport("POST", s.token_url, headers, body)
        except http.TransportError as exc:
            logger.warning("soar-ai-notify: soar-id token: no answer (%s)", exc)
            self._cooldown_until = now + TRANSIENT_COOLDOWN_S
            return None
        if res.status == 429:
            self._cooldown_until = now + _retry_after(res, TRANSIENT_COOLDOWN_S)
            logger.warning("soar-ai-notify: soar-id token: rate limited")
            return None
        if res.status != 200:
            error = _error_code(res.body)
            if res.status >= 500 and error != "server_error":
                self._cooldown_until = now + TRANSIENT_COOLDOWN_S
                logger.warning("soar-ai-notify: soar-id token: HTTP %s", res.status)
            else:
                self._cooldown_until = now + CONFIG_COOLDOWN_S
                logger.error("soar-ai-notify: soar-id token refused: HTTP %s %s (check the hermes-notify "
                             "registration, grant and secret)", res.status, error or "")
            return None
        try:
            doc = json.loads(res.body or b"{}")
            token = doc["access_token"]
            expires_in = float(doc.get("expires_in") or 0)
        except Exception:  # noqa: BLE001
            self._cooldown_until = now + TRANSIENT_COOLDOWN_S
            logger.warning("soar-ai-notify: soar-id token: unreadable answer")
            return None
        if not isinstance(token, str) or not token or expires_in <= 0:
            self._cooldown_until = now + TRANSIENT_COOLDOWN_S
            logger.warning("soar-ai-notify: soar-id token: answer without a token or lifetime")
            return None
        claims = _claims(token)
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if s.audience not in auds:
            self._cooldown_until = now + CONFIG_COOLDOWN_S
            logger.error("soar-ai-notify: soar-id token has audience %r, expected %r: not used",
                         aud, s.audience)
            return None
        logger.info("soar-ai-notify: soar-id token minted (aud=%s, soar_role=%s, expires_in=%ss)",
                    s.audience, claims.get("soar_role"), int(expires_in))
        life = min(expires_in, MAX_REUSE_S)
        margin = max(MIN_MARGIN_S, life * 0.2)
        self._token = token
        self._renew_at = now + max(0.0, life - margin)
        self._cooldown_until = 0.0
        return token


def _retry_after(res, default: float) -> float:
    try:
        value = float(res.header("retry-after") or default)
    except ValueError:
        value = default
    return min(max(value, 1.0), CONFIG_COOLDOWN_S)


def _error_code(body: bytes) -> str | None:
    try:
        doc = json.loads(body or b"{}")
        code = doc.get("error") if isinstance(doc, dict) else None
        return str(code)[:64] if code else None
    except Exception:  # noqa: BLE001
        return None
