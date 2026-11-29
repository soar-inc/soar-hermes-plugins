"""Create a Hermes profile for each person the first time they sign in with Zoho.

The profile id comes from the email's local part (``sam@soar.sa`` -> ``sam``, ``first.last`` ->
``first-last``); ``people`` in allowed.json overrides it (``ahmed.adly`` -> ``ahmed``). The soar.inc
and soar.sa aliases share a local part, so they land in the same profile. New profiles copy
``template/`` (config.yaml, SOUL.md, env: the same set-up the hand-made team profiles have), get the
person's name as the display name, their own git identity and an empty, per-profile gh config.

Creation runs in a background thread: the login callback runs on the gateway's event loop, and
``create_profile`` asks the live multiplexer (served on that same loop) to pick the new profile up,
so calling it inline would block the loop. The profile appears in the switcher a few seconds after
sign-in. Never raises into the login.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path

logger = logging.getLogger(__name__)
_TEMPLATE = Path(__file__).with_name("template")
_LOCK = threading.Lock()
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def profile_id_for(local: str, people: dict) -> str:
    """Profile id for an email local part: the ``people`` entry, else the local part made a valid id."""
    local = (local or "").strip().lower()
    named = {k.lower(): v for k, v in (people or {}).items()}.get(local)
    if named:
        return named
    pid = re.sub(r"[^a-z0-9_-]+", "-", local).strip("-_")[:64]
    if not pid or not _ID_RE.match(pid):
        return ""
    try:
        from hermes_cli.profiles import _RESERVED_NAMES, check_alias_collision
        if pid in _RESERVED_NAMES or check_alias_collision(pid):
            pid = f"{pid[:59]}-soar"
    except Exception:  # pragma: no cover - collision check is best-effort
        pass
    return pid


def _env_line(key: str, value: str) -> str:
    value = value.replace("\n", " ").replace("\r", " ").strip()
    return f"{key}={value}\n"


def create_profile_for(pid: str, email: str, display_name: str) -> bool:
    """Create profile *pid* for *email* unless it exists. True when it was created now."""
    from hermes_cli import profiles as P

    with _LOCK:
        if P.profile_exists(pid):
            return False
        path = P.create_profile(pid, no_alias=True,
                                description=f"Shared gateway profile for {email}")
        # Same set-up as the hand-made team profiles.
        cfg = (_TEMPLATE / "config.yaml").read_text(encoding="utf-8").replace("__PROFILE_DIR__", str(path))
        (path / "config.yaml").write_text(cfg, encoding="utf-8")
        (path / "SOUL.md").write_text((_TEMPLATE / "SOUL.md").read_text(encoding="utf-8"), encoding="utf-8")
        gh = path / "gh"
        gh.mkdir(mode=0o700, exist_ok=True)
        name = display_name.strip() or email
        env = (_TEMPLATE / "env").read_text(encoding="utf-8").rstrip("\n") + "\n"
        env += _env_line("GH_CONFIG_DIR", str(gh))
        for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
            env += _env_line(k, name)
        for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            env += _env_line(k, email)
        envp = path / ".env"
        envp.write_text(env, encoding="utf-8")
        os.chmod(envp, 0o600)
        P.write_profile_meta(path, display_name=name, description_auto=False)
    try:
        P.seed_profile_skills(path, quiet=True)
    except Exception:
        logger.exception("soar-zoho: seeding skills for %s failed", pid)
    logger.info("soar-zoho: created profile %r for %s", pid, email)
    return True


_IN_FLIGHT: set[str] = set()
_FAILED: set[str] = set()  # one attempt per process for a failing id, so a broken create can't loop per request


def ensure_profile_async(pid: str, email: str, display_name: str) -> None:
    """Start creating *pid* in the background unless it exists, is being created, or already failed."""
    if not pid or pid in _IN_FLIGHT or pid in _FAILED:
        return
    try:
        from hermes_cli.profiles import profile_exists
        if profile_exists(pid):
            return
    except Exception:
        return
    _IN_FLIGHT.add(pid)

    def run():
        try:
            create_profile_for(pid, email, display_name)
        except Exception:
            _FAILED.add(pid)
            logger.exception("soar-zoho: creating profile %r for %s failed", pid, email)
        finally:
            _IN_FLIGHT.discard(pid)
    threading.Thread(target=run, name=f"soar-zoho-profile-{pid}", daemon=True).start()
