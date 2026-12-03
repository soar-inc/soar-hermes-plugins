"""Profile-scoped Soar ID service authentication for the Soar Meet bot."""

import base64
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

from .session import ORIGIN

FLOWMIND_ORIGIN = "https://build.soar.inc"
_PREFIX = "SOAR_MEET_"
_TIMEOUT_MS = 8_000


class ServiceAuthError(RuntimeError):
    """Safe to include in bot status without disclosing the credential."""


class ServiceAuthUnavailable(ServiceAuthError):
    """A temporary service or transport failure."""


def _check_status(response, expected_status, action):
    status = response.status
    if status == expected_status:
        return
    error = ServiceAuthUnavailable if status in (408, 429) or 500 <= status < 600 else ServiceAuthError
    raise error(f"{action} failed (HTTP {status}).")


def _secret_url(value, *, scheme, path):
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == scheme and parsed.hostname and parsed.port in (None, 443)
                 and not (parsed.username or parsed.password or parsed.fragment or parsed.query)
                 and parsed.path == path and value == parsed.geturl())
    except ValueError:
        valid = False
    if not valid:
        raise ServiceAuthError(f"Use an explicit {scheme} URL ending in {path} without a query or fragment.")
    return value


def chromium_env():
    """Keep OAuth client credentials in Hermes, outside Chromium's environment."""
    return {k: v for k, v in os.environ.items() if not k.startswith(_PREFIX)}


def _json(response, action):
    try:
        payload = response.json()
    except Exception:
        raise ServiceAuthError(f"{action} returned invalid JSON.") from None
    if not isinstance(payload, dict):
        raise ServiceAuthError(f"{action} returned invalid JSON.")
    return payload


def _post(request, endpoint, action, *, deadline=None, **kwargs):
    timeout = _TIMEOUT_MS
    if deadline is not None:
        timeout = min(timeout, int((deadline - time.monotonic()) * 1000))
        if timeout <= 0:
            raise ServiceAuthUnavailable(f"{action} ran out of time.")
    try:
        return request.post(endpoint, timeout=timeout, max_redirects=0, **kwargs)
    except Exception:
        # Playwright transport diagnostics can include the outgoing headers.
        raise ServiceAuthUnavailable(f"{action} could not be reached.") from None


def _session_cookie(response, action):
    if not response.headers.get("set-cookie"):
        raise ServiceAuthError(f"{action} did not return a browser session cookie.")


@dataclass(frozen=True)
class ServiceClient:
    token_url: str
    client_id: str
    secret: str = field(repr=False)

    def token(self, request, *, deadline=None):
        credentials = f"{quote_plus(self.client_id)}:{quote_plus(self.secret)}".encode("ascii")
        basic = base64.b64encode(credentials).decode("ascii")
        response = _post(request, self.token_url, "Soar ID token endpoint", deadline=deadline,
                         headers={"Authorization": f"Basic {basic}"},
                         form={"grant_type": "client_credentials"})
        try:
            _check_status(response, 200, "Soar ID token exchange")
            payload = _json(response, "Soar ID")
            token, ttl = payload.get("access_token"), payload.get("expires_in")
            token_type = payload.get("token_type")
            if (not isinstance(token, str) or not token or any(c.isspace() for c in token)
                    or not isinstance(token_type, str) or token_type.lower() != "bearer"
                    or type(ttl) is not int or ttl <= 0):
                raise ServiceAuthError("Soar ID did not return a usable short-lived token.")
            return token, ttl
        finally:
            response.dispose()

    def _exchange(self, request, endpoint, action, expected_status, *, deadline=None):
        token, ttl = self.token(request, deadline=deadline)
        response = _post(request, endpoint, action, deadline=deadline, headers={"Authorization": f"Bearer {token}"})
        try:
            _check_status(response, expected_status, action)
            _session_cookie(response, action)
            if expected_status == 204:
                return ttl
            payload = _json(response, action)
            user = payload.get("user")
            if (not isinstance(user, dict) or not all(isinstance(user.get(k), str) and user[k]
                                                     for k in ("id", "name"))):
                raise ServiceAuthError(f"{action} did not identify the participant.")
            expires_in = payload.get("expiresIn", ttl)
            if type(expires_in) is not int or expires_in <= 0:
                raise ServiceAuthError(f"{action} returned an invalid session lifetime.")
            return {"id": user["id"], "name": user["name"]}, min(ttl, expires_in)
        finally:
            response.dispose()

    def open_comms(self, request):
        return self._exchange(request, f"{ORIGIN}/api/auth/dev-session", "Soar Meet session exchange", 200)

    def open_flowmind(self, request, *, deadline=None):
        return self._exchange(request, f"{FLOWMIND_ORIGIN}/api/auth/presentation-session",
                              "FlowMind session exchange", 204, deadline=deadline)


@dataclass(frozen=True)
class ServiceAuth:
    comms: ServiceClient | None
    flowmind: ServiceClient | None
    ws_url: str | None

    @classmethod
    def load(cls):
        from agent.secret_scope import build_profile_secret_scope, get_secret, reset_secret_scope, set_secret_scope
        from hermes_constants import get_hermes_home

        home = Path(get_hermes_home())
        scope = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
        try:
            return cls.from_settings(lambda name: get_secret(f"{_PREFIX}{name}"))
        finally:
            reset_secret_scope(scope)

    @classmethod
    def from_settings(cls, get):
        def client(app):
            client_id, secret = get(f"{app}_CLIENT_ID"), get(f"{app}_CLIENT_SECRET")
            if not (client_id or secret):
                return None
            if not (client_id and secret and get("SOAR_ID_TOKEN_URL")):
                raise ServiceAuthError(f"Finish configuring the {app} service credential and Soar ID token URL.")
            return ServiceClient(_secret_url(get("SOAR_ID_TOKEN_URL"), scheme="https", path="/token"),
                                 client_id, secret)

        ws_url = get("COMMS_WS_URL")
        return cls(client("COMMS"), client("FLOWMIND"),
                   _secret_url(ws_url, scheme="wss", path="/ws") if ws_url else None)


def refresh_interval(ttl):
    return max(0.5, ttl - min(60, ttl / 2))
