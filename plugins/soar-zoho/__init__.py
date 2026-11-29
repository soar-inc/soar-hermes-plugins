"""soar-zoho — Zoho sign-in for the Soar team gateway, limited to Soar email domains (or named people).

Hermes' bundled self-hosted OIDC provider lets in ANY account the IdP admits, with full
owner access. Zoho has no per-app user assignment, so this subclass adds an allow-list:
an account whose verified email isn't listed can't finish sign-in, and an existing
session for it stops verifying.

Config (hermes user's ~/.hermes/.env): SOAR_ZOHO_CLIENT_ID, SOAR_ZOHO_CLIENT_SECRET,
optional SOAR_ZOHO_ISSUER (default https://accounts.zoho.sa — the client lives in the
Saudi data centre). Allow-list: allowed.json next to this file ("everyone_in_domains": true admits every address in "domains";
"auto_profiles": true creates each person's profile at first sign-in, see provision.py).
Do NOT also set HERMES_DASHBOARD_OIDC_* — that would register the unrestricted provider.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from hermes_cli.dashboard_auth.base import InvalidCodeError, RefreshExpiredError
from plugins.dashboard_auth.self_hosted import SelfHostedOIDCProvider

logger = logging.getLogger(__name__)
_ALLOWED_FILE = Path(__file__).with_name("allowed.json")


def _allowed() -> dict:
    """{"domains": [...], "people": {"local.part": "profile"}} — re-read each check so edits apply live."""
    try:
        return json.loads(_ALLOWED_FILE.read_text())
    except Exception as exc:  # fail closed
        logger.error("soar-zoho: cannot read %s: %s — denying everyone", _ALLOWED_FILE, exc)
        return {"domains": [], "people": {}}


def profile_for(email: str) -> str:
    """Non-empty when *email* may sign in. With "everyone_in_domains": true, any verified address in
    "domains" passes ("people" then only names profiles); otherwise only listed local parts do."""
    email = (email or "").strip().lower()
    local, _, domain = email.partition("@")
    cfg = _allowed()
    if not local or domain not in {d.lower() for d in cfg.get("domains", [])}:
        return ""
    named = {k.lower(): v for k, v in cfg.get("people", {}).items()}.get(local, "")
    if named:
        return named
    if cfg.get("everyone_in_domains") is not True:
        return ""
    from .provision import profile_id_for
    return profile_id_for(local, cfg.get("people", {}))


class SoarZohoProvider(SelfHostedOIDCProvider):
    name = "zoho"
    display_name = "Zoho"

    def _ok(self, session) -> bool:
        return bool(profile_for(session.email))

    def complete_login(self, *, code, state, code_verifier, redirect_uri):
        s = super().complete_login(code=code, state=state, code_verifier=code_verifier, redirect_uri=redirect_uri)
        if not self._ok(s):
            logger.warning("soar-zoho: refused sign-in for %r (not on the allow-list)", s.email)
            raise InvalidCodeError(
                f"{s.email or 'This Zoho account'} isn't allowed on the team Hermes. Sign in with your Soar (soar.inc / soar.sa) Zoho account.")
        if _allowed().get("auto_profiles") is True:
            from .provision import ensure_profile_async
            ensure_profile_async(profile_for(s.email), s.email.strip().lower(), s.display_name or "")
        return s

    def verify_session(self, *, access_token):
        s = super().verify_session(access_token=access_token)
        if s is None or not self._ok(s):
            return None
        # People already signed in before profiles were automatic get theirs on their next request.
        if _allowed().get("auto_profiles") is True:
            from .provision import ensure_profile_async
            ensure_profile_async(profile_for(s.email), s.email.strip().lower(), s.display_name or "")
        return s

    def refresh_session(self, *, refresh_token):
        s = super().refresh_session(refresh_token=refresh_token)
        if not self._ok(s):
            raise RefreshExpiredError("account no longer on the allow-list")
        return s


def register(ctx) -> None:
    cid = os.environ.get("SOAR_ZOHO_CLIENT_ID", "").strip()
    secret = os.environ.get("SOAR_ZOHO_CLIENT_SECRET", "").strip()
    issuer = os.environ.get("SOAR_ZOHO_ISSUER", "").strip() or "https://accounts.zoho.sa"
    if not cid:
        logger.info("soar-zoho: SOAR_ZOHO_CLIENT_ID not set — not registering")
        return
    ctx.register_dashboard_auth_provider(
        SoarZohoProvider(issuer=issuer, client_id=cid, client_secret=secret, scopes="openid profile email"))
    logger.info("soar-zoho: registered Zoho provider (issuer=%s, confidential=%s, allow-list=%s)",
                issuer, bool(secret), sorted(_allowed().get("people", {})))
