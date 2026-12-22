"""Whose devices to notify: the person a profile belongs to.

Comms finds the person by soar-id user id, and by email only when the id is missing or unknown.

At the pinned Hermes no profile stores a soar-id user id: the team gateway signs people in with Zoho
(``current-hermes/plugins/soar-zoho`` in soar-hermes), and a profile is tied to its person only by email.
So this plugin reads, in order:

1. ``<profile>/plugin-data/soar-ai-notify/person.json``: ``{"user_id": "<soar-id user id>",
   "email": "<email>"}``. Written at the profile's sign-in once the sign-in plugin learns the soar-id user
   id (an open item for the Hermes owner), or by the Hermes owner by hand meanwhile.
2. Email only: ``GIT_AUTHOR_EMAIL`` in the profile's ``.env``, which soar-zoho writes from the person's
   verified sign-in email when it creates the profile. Only that one line is read.

No user id and no email: nothing is sent for that profile.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

PLUGIN_DATA = Path("plugin-data") / "soar-ai-notify"
PERSON_FILE = "person.json"
MAX_FILE = 16 * 1024
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}$")
_USER_ID_RE = re.compile(r"^[A-Za-z0-9._:@|-]{1,256}$")


def _read_small(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
            return None
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def clean_email(value) -> str | None:
    value = str(value or "").strip().lower()
    return value if _EMAIL_RE.fullmatch(value) else None


def clean_user_id(value) -> str | None:
    value = str(value or "").strip()
    return value if _USER_ID_RE.fullmatch(value) else None


def _env_email(home: Path) -> str | None:
    text = _read_small(home / ".env")
    if not text:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if not line.startswith("GIT_AUTHOR_EMAIL="):
            continue
        value = line.split("=", 1)[1].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return clean_email(value)
    return None


def resolve(home: str | os.PathLike) -> tuple[str | None, str | None]:
    """``(user_id, email)`` for the profile at ``home``; either may be None."""
    home = Path(home)
    user_id = email = None
    text = _read_small(home / PLUGIN_DATA / PERSON_FILE)
    if text:
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            user_id = clean_user_id(doc.get("user_id"))
            email = clean_email(doc.get("email"))
    if email is None:
        email = _env_email(home)
    return user_id, email
