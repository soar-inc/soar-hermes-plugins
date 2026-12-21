"""soar_ai_notify: tell the Comms server when a Soar AI answer or background task is ready, ids only.

Comms then records it as unread and sends a content-free push (design: "Soar AI answer push
notifications", option B). Nothing in Hermes changes: this is a plugin on Hermes's existing
``post_llm_call`` hook, behind its own switch, ``SOAR_AI_NOTIFY_ENABLED`` (off by default).

What ``post_llm_call`` gives at the pinned Hermes (``agent/turn_finalizer.py`` ``_apply_output_hooks``):
``session_id``, ``task_id``, ``turn_id``, ``user_message``, ``assistant_response``,
``conversation_history``, ``model``, ``platform``, ``side_question_token``. It fires once per turn, after
the turn is persisted, only when the turn has a final response and was not interrupted (a stopped answer
never fires), and never for a detached fork (``_persist_disabled``), which is how ``/btw`` side questions
run. ``/bg`` background tasks run as their own session with a ``bg_`` id and do fire it.

This hook never reads ``user_message`` or ``assistant_response``, never waits on the network and never
raises into Hermes: it builds an event of ids and hands it to a background worker (``delivery.py``).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from . import config
from .delivery import Event, Notifier

logger = logging.getLogger(__name__)

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
TURN_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,300}$")
BACKGROUND_PREFIX = "bg_"
# Internal work that no person is waiting on: scheduled jobs and the Desktop's preview-restart helper.
SKIPPED_PREFIXES = ("cron_", "preview_")
SKIPPED_PLATFORMS = {"cron"}

_notifier: Notifier | None = None


def _get_notifier() -> Notifier:
    global _notifier
    if _notifier is None:
        _notifier = Notifier(config.load())
    return _notifier


def _turn_agent():
    """The agent this turn bound on its thread (``turn_facade`` binds it around ``run_conversation``)."""
    from agent.subagent_lifecycle import get_active_subagent_parent
    return get_active_subagent_parent()


def _profile_home():
    """``(profile name, profile home)`` for this turn; read on the turn thread because a gateway serving
    several profiles binds the profile home per turn (a context variable a worker thread can't see)."""
    from hermes_constants import get_hermes_home, profile_name_for_home
    home = get_hermes_home()
    return profile_name_for_home(home), str(home)


def final_answer(history):
    """``(row id, timestamp)`` of this turn's final answer: the last non-system message must be an assistant
    message with no tool calls and a stored row id (the id the apps get as ``row_id``). Anything else (the
    turn ended on a tool step or an error, no row yet) is None, so an earlier turn's answer is never used."""
    for msg in reversed(history if isinstance(history, list) else []):
        if not isinstance(msg, dict) or msg.get("role") == "system":
            continue
        if msg.get("role") != "assistant" or msg.get("tool_calls"):
            return None
        row = msg.get("_row_id")
        if type(row) is not int or row <= 0:
            return None
        return row, msg.get("timestamp")
    return None


def iso_time(value) -> str:
    """ISO 8601 UTC for a stored epoch timestamp; the current time when there is none."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        pass
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")


def build_event(*, session_id, turn_id, conversation_history, platform, agent, profile, home) -> Event | None:
    """The event for this turn, or None when nothing should be sent. Pure: no I/O."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        return None
    if not isinstance(turn_id, str) or not TURN_ID_RE.fullmatch(turn_id):
        return None
    if session_id.startswith(SKIPPED_PREFIXES) or str(platform or "").lower() in SKIPPED_PLATFORMS:
        return None
    # Only the turn's own agent, and never a subagent's internal turn (delegated work answers its parent,
    # not a person).
    if agent is None or str(getattr(agent, "session_id", "") or "") != session_id:
        return None
    if int(getattr(agent, "_delegate_depth", 0) or 0) > 0 or getattr(agent, "_persist_disabled", False):
        return None
    answer = final_answer(conversation_history)
    if answer is None or not profile or not home:
        return None
    row_id, stamp = answer
    return Event(
        event_id=f"{session_id}:{turn_id}",
        session_id=session_id,
        message_id=str(row_id),
        answer_at=iso_time(stamp),
        kind="background" if session_id.startswith(BACKGROUND_PREFIX) else "answer",
        profile=str(profile),
        home=str(home),
    )


def post_llm_call(session_id=None, turn_id=None, conversation_history=None, platform=None, **_kw) -> None:
    try:
        if not config.enabled():
            return
        profile, home = _profile_home()
        event = build_event(session_id=session_id, turn_id=turn_id, conversation_history=conversation_history,
                            platform=platform, agent=_turn_agent(), profile=profile, home=home)
        if event is not None:
            _get_notifier().submit(event)
    except Exception:  # noqa: BLE001 - never into Hermes, never fails the answer
        logger.debug("soar-ai-notify: hook skipped", exc_info=True)


def _unload() -> None:
    global _notifier
    if _notifier is not None:
        _notifier.stop()
        _notifier = None


def register(ctx) -> None:
    ctx.register_hook("post_llm_call", post_llm_call)
    if hasattr(ctx, "on_unload"):
        try:
            ctx.on_unload(_unload)
        except Exception:  # noqa: BLE001
            logger.debug("soar-ai-notify: on_unload not available", exc_info=True)
    if config.enabled():
        missing = config.load().missing()
        if missing:
            logger.error("soar-ai-notify: switched on but not configured (%s); nothing will be sent",
                         ", ".join(missing))
        else:
            logger.info("soar-ai-notify: on; Comms is told when a Soar AI answer is ready (ids only)")
    else:
        logger.info("soar-ai-notify: loaded, switched off (%s)", config.ENABLED)
