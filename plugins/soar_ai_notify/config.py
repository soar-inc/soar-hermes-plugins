"""Settings for soar_ai_notify, read from the process environment.

These are machine-wide (one Comms server, one soar-id client for the whole VM), so they belong in the
Hermes root ``.env`` or the service's environment, never in a profile's ``.env`` and never in git.
Secrets may be given as a value or as a ``*_FILE`` path (a Secret Manager value mounted as a file).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

# Names of environment variables (not values).
ENABLED = "SOAR_AI_NOTIFY_ENABLED"
COMMS_URL = "SOAR_AI_NOTIFY_COMMS_URL"
ISSUER = "SOAR_AI_NOTIFY_SOAR_ID_ISSUER"
CLIENT_ID = "SOAR_AI_NOTIFY_CLIENT_ID"
CLIENT_SECRET_ENV = "SOAR_AI_NOTIFY_CLIENT_SECRET"  # secret-scan: allow (an env var name, not a value)
AUDIENCE = "SOAR_AI_NOTIFY_AUDIENCE"
HUB_URL = "SOAR_AI_NOTIFY_HUB_URL"
HUB_TOKEN_ENV = "SOAR_AI_NOTIFY_HUB_TOKEN"  # secret-scan: allow (an env var name, not a value)
HUB_CHECK_PATH = "SOAR_AI_NOTIFY_HUB_CHECK_PATH"

DEFAULT_CLIENT_ID = "hermes-notify"
DEFAULT_AUDIENCE = "soar-comms-soar-ai"
DEFAULT_HUB_URL = "http://127.0.0.1:8790"
DEFAULT_HUB_CHECK_PATH = "/hub/visibility/check"
ANSWERS_PATH = "/v1/soar-ai/answers"

_TRUE = {"1", "true", "yes", "on"}
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def enabled(environ=None) -> bool:
    """The plugin's own switch. Off unless set to 1/true/yes/on."""
    env = os.environ if environ is None else environ
    return str(env.get(ENABLED, "")).strip().lower() in _TRUE


def safe_base_url(value: str | None) -> str | None:
    """``value`` without a trailing slash when it is https, or http on a loopback host; else None.
    A token or an id is never sent over plain http to another machine."""
    raw = (value or "").strip().rstrip("/")
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        host = parts.hostname
    except ValueError:
        return None
    if parts.query or parts.fragment or parts.username or parts.password or not host:
        return None
    if parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK):
        return raw
    return None


def _secret(environ, name: str) -> str | None:
    """``NAME`` or the first line of the file at ``NAME_FILE`` (the Secret Manager mount)."""
    value = str(environ.get(name, "") or "").strip()
    if value:
        return value
    path = str(environ.get(name + "_FILE", "") or "").strip()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            first = fh.readline().strip()
    except OSError:
        return None
    return first or None


@dataclass(frozen=True)
class Settings:
    comms_url: str | None
    issuer: str | None
    client_id: str
    client_secret: str | None
    audience: str
    hub_url: str | None
    hub_token: str | None
    hub_check_path: str

    @property
    def answers_url(self) -> str | None:
        return self.comms_url + ANSWERS_PATH if self.comms_url else None

    @property
    def token_url(self) -> str | None:
        return self.issuer + "/token" if self.issuer else None

    def missing(self) -> list[str]:
        """Env names that must be set (or are unsafe) before anything can be sent."""
        out = []
        if not self.comms_url:
            out.append(COMMS_URL)
        if not self.issuer:
            out.append(ISSUER)
        if not self.client_secret:
            # The setting's NAME, written out: never the value (CodeQL reads a
            # constant called *SECRET* as if it held one).
            out.append("SOAR_AI_NOTIFY_CLIENT_SECRET")  # secret-scan: allow (an env var name)
        if not self.hub_url:
            out.append(HUB_URL)
        if not self.hub_token:
            out.append("SOAR_AI_NOTIFY_HUB_TOKEN")  # secret-scan: allow (an env var name)
        return out

    def __repr__(self) -> str:  # never print a secret by accident
        return (f"Settings(comms_url={self.comms_url!r}, issuer={self.issuer!r}, client_id={self.client_id!r}, "
                f"client_secret={'set' if self.client_secret else None}, audience={self.audience!r}, "
                f"hub_url={self.hub_url!r}, hub_token={'set' if self.hub_token else None}, "
                f"hub_check_path={self.hub_check_path!r})")


def load(environ=None) -> Settings:
    env = os.environ if environ is None else environ
    path = str(env.get(HUB_CHECK_PATH, "") or "").strip() or DEFAULT_HUB_CHECK_PATH
    if not path.startswith("/") or "?" in path or "#" in path:
        path = DEFAULT_HUB_CHECK_PATH
    return Settings(
        comms_url=safe_base_url(env.get(COMMS_URL)),
        issuer=safe_base_url(env.get(ISSUER)),
        client_id=str(env.get(CLIENT_ID, "") or "").strip() or DEFAULT_CLIENT_ID,
        client_secret=_secret(env, CLIENT_SECRET_ENV),
        audience=str(env.get(AUDIENCE, "") or "").strip() or DEFAULT_AUDIENCE,
        hub_url=safe_base_url(env.get(HUB_URL) or DEFAULT_HUB_URL),
        hub_token=_secret(env, HUB_TOKEN_ENV),
        hub_check_path=path,
    )
