"""Subprocess lifecycle manager for the google_meet bot.

One active meeting at a time, recorded in ``$HERMES_HOME/workspace/meetings/.active.json``
(``pid, meeting_id, out_dir, url, started_at, session_id, log_path, mode``) so tool calls
across turns can find the bot. The bot is a detached subprocess reached via files only
(``<meeting-id>/status.json``, ``<meeting-id>/transcript.txt``), so the agent loop can't block.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from hermes_constants import get_hermes_home
from plugins.google_meet._jsonfile import say_queue_lock
from plugins.meeting_wake_chat import is_wake_chat_session_id

from utils import atomic_json_write


def _root() -> Path:
    return Path(get_hermes_home()) / "workspace" / "meetings"


def _meeting_chat_path(url: str) -> Path | None:
    from plugins.google_meet.meet_bot import MEET_URL_RE

    match = MEET_URL_RE.fullmatch(url.strip())
    code = match.group(1) if match else ""
    if not code or code == "new" or "/" in code:
        return None
    return _root() / code / "wake-chat.json"


def load_meeting_chat(url: str) -> str:
    path = _meeting_chat_path(url)
    if path is None:
        raise ValueError("--resume-wake-chat needs a Meet link containing a meeting code")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError("No chat saved for this Meet code. Join once with --wake-session SESSION_ID.") from exc
    except (OSError, ValueError) as exc:
        raise ValueError("Could not read the chat saved for this Meet code.") from exc
    session_id = value.get("session_id") if isinstance(value, dict) else None
    if not is_wake_chat_session_id(session_id):
        raise ValueError("The saved chat ID is invalid. Join with --wake-session SESSION_ID to replace it.")
    return session_id


def remember_meeting_chat(url: str, session_id: str) -> None:
    path = _meeting_chat_path(url)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(path, {"session_id": session_id}, mode=0o600)


def _active_file() -> Path:
    return _root() / ".active.json"


def _read_active() -> Optional[dict[str, Any]]:
    p = _active_file()
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _write_active(data: dict[str, Any]) -> None:
    atomic_json_write(_active_file(), data)


def _pid_alive(pid: int) -> bool:
    # Not ``os.kill(pid, 0)``: on Windows that can kill the target (bpo-14484).
    from gateway.status import _pid_exists
    return bool(pid) and _pid_exists(pid)


def _kill(pid: int, sig) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, sig)


_NO_ACTIVE = {"ok": False, "reason": "no active meeting"}


def start(url: str, *, out_dir: Optional[Path] = None, headed: bool = False,
          auth_state: Optional[str] = None, guest_name: str = "Hermes Agent", duration: Optional[str] = None,
          session_id: Optional[str] = None, mode: str = "transcribe", realtime_model: Optional[str] = None,
          realtime_voice: Optional[str] = None, realtime_instructions: Optional[str] = None,
          realtime_api_key: Optional[str] = None, wake: bool = False,
          wake_session: Optional[str] = None, voice_share: bool = False) -> dict[str, Any]:
    """Spawn the meet_bot subprocess for *url*, stopping any running bot first (one active meeting)."""
    from plugins.google_meet.meet_bot import _is_safe_meet_url, _meeting_id_from_url
    if not _is_safe_meet_url(url):
        return {"ok": False, "error": "refusing: only https://meet.google.com/ URLs are allowed. got: " + repr(url)}
    desktop_env = None
    if voice_share:
        from plugins.google_meet.presentation import PresentationError, bot_screen_env

        if not wake or mode != "realtime":
            return {"ok": False, "error": "Voice sharing requires a realtime join with wake enabled."}
        try:
            desktop_env = bot_screen_env(dict(os.environ))
        except PresentationError as exc:
            return {"ok": False, "error": str(exc)}
        headed = True
    if _pid_alive(int((_read_active() or {}).get("pid", 0))):
        stop(reason="replaced by new meet_join")
    meeting_id = _meeting_id_from_url(url)
    out = out_dir or (_root() / meeting_id)
    out.mkdir(parents=True, exist_ok=True)
    # Wipe stale files from a previous run of this meeting id.
    for name in ("transcript.txt", "status.json"):
        with contextlib.suppress(OSError):
            (out / name).unlink()
    env = {**(desktop_env or os.environ), "HERMES_HOME": str(get_hermes_home()),
           "HERMES_MEET_URL": url, "HERMES_MEET_OUT_DIR": str(out),
           "HERMES_MEET_GUEST_NAME": guest_name,
           "HERMES_MEET_WAKE": "1" if wake else "0",
           "HERMES_MEET_WAKE_SESSION": wake_session or "",
           "HERMES_MEET_VOICE_SHARE": "1" if voice_share else "0"}
    for value, var in (
        (headed and "1", "HERMES_MEET_HEADED"),
        (auth_state, "HERMES_MEET_AUTH_STATE"),
        (duration, "HERMES_MEET_DURATION"),
        (mode, "HERMES_MEET_MODE"),  # bot defaults to transcribe when unset (v1 behavior)
        (realtime_model, "HERMES_MEET_REALTIME_MODEL"),
        (realtime_voice, "HERMES_MEET_REALTIME_VOICE"),
        (realtime_instructions, "HERMES_MEET_REALTIME_INSTRUCTIONS")):
        if value:
            env[var] = value
    # Resolve the realtime key at SPAWN time in the parent, where the profile secret scope
    # (a contextvar) is installed; the detached child inherits env, not scope.
    if not realtime_api_key:
        from agent.secret_scope import get_secret
        realtime_api_key = get_secret("HERMES_MEET_REALTIME_KEY") or get_secret("OPENAI_API_KEY")
    if realtime_api_key:
        env["HERMES_MEET_REALTIME_KEY"] = realtime_api_key
    log_path = out / "bot.log"
    # Detach: stdout/stderr → log file, new session so parent signals don't propagate.
    with open(log_path, "ab", buffering=0) as log_fh:
        proc = subprocess.Popen([sys.executable, "-P", "-m", "plugins.google_meet.meet_bot"], stdin=subprocess.DEVNULL,
                                # detached-spawn: ok — reached via files across turns, stopped by meet_leave (pid in .active.json)
                                stdout=log_fh, stderr=subprocess.STDOUT, env=env, start_new_session=True,
                                close_fds=True)
    record = {"pid": proc.pid, "meeting_id": meeting_id, "out_dir": str(out), "url": url,
              "started_at": time.time(), "session_id": session_id, "log_path": str(log_path), "mode": mode}
    _write_active(record)
    return {"ok": True, **record}


def status() -> dict[str, Any]:
    """Return the current meeting state, or ``{"ok": False, "reason": ...}``."""
    active = _read_active()
    if not active:
        return dict(_NO_ACTIVE)
    pid = int(active.get("pid", 0))
    alive = _pid_alive(pid) if pid else False

    status_path = Path(active.get("out_dir", "")) / "status.json"
    bot_status: dict[str, Any] = {}
    if status_path.is_file():
        try:
            bot_status = json.loads(status_path.read_text(encoding="utf-8-sig"))
        except Exception:
            pass

    return {
        "ok": True,
        "alive": alive,
        "pid": pid,
        "meetingId": active.get("meeting_id"),
        "url": active.get("url"),
        "startedAt": active.get("started_at"),
        "outDir": active.get("out_dir"),
        **bot_status,
    }


def transcript(last: Optional[int] = None) -> dict[str, Any]:
    """Read the current transcript file (empty result if the bot hasn't written one yet)."""
    active = _read_active()
    if not active:
        return dict(_NO_ACTIVE)
    tp = Path(active.get("out_dir", "")) / "transcript.txt"
    if not tp.is_file():
        return {
            "ok": True,
            "meetingId": active.get("meeting_id"),
            "lines": [],
            "total": 0,
            "path": str(tp),
        }
    text = tp.read_text(encoding="utf-8-sig", errors="replace")
    all_lines = [ln for ln in text.splitlines() if ln.strip()]
    return {"ok": True, "meetingId": active.get("meeting_id"),
            "lines": all_lines[-last:] if last else all_lines, "total": len(all_lines), "path": str(tp)}


def enqueue_say(text: str) -> dict[str, Any]:
    """Append a ``say`` request to ``<out_dir>/say_queue.jsonl``.
    Refused when no meeting is active or the active bot is transcribe-only."""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "reason": "text is required"}
    active = _read_active()
    if not active:
        return dict(_NO_ACTIVE)
    if active.get("mode") != "realtime":
        return {"ok": False, "reason": ("active meeting is in transcribe mode — pass mode='realtime' "
                                        "to meet_join to enable agent speech")}
    out_dir = Path(active.get("out_dir", ""))
    if not out_dir.is_dir():
        return {"ok": False, "reason": f"out_dir missing: {out_dir}"}
    queue_path = out_dir / "say_queue.jsonl"
    entry_id = append_say(queue_path, text)
    return {"ok": True, "meetingId": active.get("meeting_id"), "enqueued_id": entry_id,
            "queue_path": str(queue_path)}


def append_say(queue_path: Path, text: str, *, text_ready_at_ns: int | None = None,
               trace_id: str | None = None) -> str:
    entry = {"id": uuid.uuid4().hex[:12], "text": text}
    if trace_id is not None:
        entry["turn_id"] = trace_id
    with say_queue_lock(queue_path), queue_path.open("a", encoding="utf-8") as queue:
        if text_ready_at_ns is not None:
            entry.update(text_ready_at_ns=text_ready_at_ns, queued_at_ns=time.time_ns())
        queue.write(json.dumps(entry) + "\n")
    return entry["id"]


def stop(*, reason: str = "requested", expected_session_id: Optional[str] = None) -> dict[str, Any]:
    """SIGTERM the active bot (SIGKILL after 10s), then clear the active pointer."""
    active = _read_active()
    if not active:
        return dict(_NO_ACTIVE)
    if expected_session_id is not None and active.get("session_id") != expected_session_id:
        return {"ok": False, "reason": "active meeting belongs to a different session"}
    pid = int(active.get("pid", 0))
    out_dir = active.get("out_dir")
    if _pid_alive(pid):
        _kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not _pid_alive(pid):
                break
            time.sleep(0.5)
        else:
            _kill(pid, signal.SIGKILL)  # windows-footgun: ok — POSIX-only plugin (google_meet registers no-op on Windows; see __init__.py)
    _active_file().unlink(missing_ok=True)
    return {"ok": True, "reason": reason, "meetingId": active.get("meeting_id"),
            "transcriptPath": str(Path(out_dir) / "transcript.txt") if out_dir else None}
