"""Answer opt-in wake questions collected from live Google Meet captions."""

from __future__ import annotations

import re
import threading
import time
import uuid
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Callable

from .action_timing import mark, turn_id

_PUNCTUATION = " ,.!?;:—–-"
_QUESTION_SETTLE_SECONDS = 1.0
_LEAVE_COMMANDS = {
    "leave the meeting",
    "leave the call",
    "please leave the meeting",
    "please leave the call",
    "disconnect",
    "disconnect from the call",
}


def _answer(question: str) -> str:
    from agent.auxiliary_client import call_llm
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_cli.config import load_config
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from hermes_constants import get_hermes_home

    home = Path(get_hermes_home())
    token = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
    try:
        model_config = load_config().get("model")
        model = model_config.get("default") if isinstance(model_config, dict) else model_config
        runtime = resolve_runtime_provider(target_model=model)
        response = call_llm(
            task="meet_wake",
            provider=runtime["provider"],
            model=model,
            base_url=runtime.get("base_url"),
            api_key=runtime.get("api_key"),
            api_mode=runtime.get("api_mode"),
            main_runtime=runtime,
            timeout=20,
            messages=[
                {"role": "system", "content": "Answer the meeting attendee in one short spoken sentence. "
                 "Use general knowledge. Do not repeat the wake phrase."},
                {"role": "user", "content": question},
            ],
        )
        return " ".join((response.choices[0].message.content or "").split())[:650]
    finally:
        reset_secret_scope(token)


class CaptionWake:
    def __init__(self, bot_name: str, out_dir: Path, *, wake_session: str | None = None,
                 wake_name: str | None = None, wake_aliases: tuple[str, ...] = (),
                 wake_standalone: str | None = None,
                 on_prompt: Callable[[str], str] | None = None,
                 on_reply_queued: Callable[[], None] | None = None,
                 can_queue_reply: Callable[[], bool] | None = None) -> None:
        word = wake_name
        standalone = wake_standalone
        if word is None:
            from hermes_cli.config import load_config_readonly

            options = load_config_readonly().get("plugins", {}).get("entries", {}).get("google_meet", {})
            word = options.get("wake_word", "Horizon")
            if standalone is None:
                standalone = options.get("wake_standalone")
            aliases = options.get("wake_aliases", [])
            if isinstance(aliases, list):
                wake_aliases = (*wake_aliases, *aliases)
        if not isinstance(word, str) or not word.isalpha():
            word = "Horizon"
        words = [word]
        words.extend(alias for alias in wake_aliases if isinstance(alias, str) and alias.isalpha())
        alternatives = "|".join(re.escape(word) for word in words)
        wake_pattern = rf"\bhey[\s,.:!?—–-]+(?:{alternatives})\b"
        if isinstance(standalone, str) and standalone.isalpha():
            wake_pattern += rf"|^{re.escape(standalone)}(?=$|[\s,.!?;:—–])"
        self._wake = re.compile(wake_pattern, re.IGNORECASE)
        self._split_wake = re.compile(rf"(?:{alternatives})\b", re.IGNORECASE)
        self._bot_names = {bot_name.strip().casefold(), "you"} - {""}
        self._queue_path = out_dir / "say_queue.jsonl"
        self._wake_session = wake_session
        self._on_prompt = on_prompt
        self._on_reply_queued = on_reply_queued
        self._can_queue_reply = can_queue_reply
        self._speaker: str | None = None
        self._parts: dict[int, str] = {}
        self._marker_row = -1
        self._last: tuple[str, int, str, float] | None = None
        self._updated = 0.0
        self._caption_at_ns = 0
        self._working = False
        self._results: SimpleQueue[tuple[str, str | None, int | None, str | None]] = SimpleQueue()

    def observe(self, entry: dict, now: float) -> None:
        row = entry.get("row")
        text = " ".join(str(entry.get("text", "")).split())
        speaker = str(entry.get("speaker", "")).strip().casefold()
        if not isinstance(row, int) or not text or speaker in self._bot_names or speaker.endswith(" (you)"):
            return

        matches = list(self._wake.finditer(text))
        previous = " ".join(str(entry.get("previous", "")).split())
        fresh = len(matches) > len(list(self._wake.finditer(previous)))
        after_wake = text[matches[-1].end():].lstrip(_PUNCTUATION) if matches else ""
        # Captions can split the two wake words across adjacent rows.
        if not matches and self._last is not None:
            last_speaker, last_row, last_text, last_at = self._last
            split = self._split_wake.match(text)
            if (split and row > last_row and speaker == last_speaker and now - last_at < 3
                    and re.search(r"\bhey[,.:!?]?$", last_text, re.IGNORECASE)):
                fresh = True
                after_wake = text[split.end():].lstrip(_PUNCTUATION)
        self._last = (speaker, row, text, now)

        if fresh:
            self._speaker, self._marker_row = speaker, row
            self._parts = {row: after_wake}
            self._updated = now
        elif self._speaker == speaker and row >= self._marker_row and now - self._updated < 6:
            if row == self._marker_row:
                if matches:
                    self._parts[row] = after_wake
                elif (split := self._split_wake.match(text)):
                    self._parts[row] = text[split.end():].lstrip(_PUNCTUATION)
                else:
                    return
            elif not matches:
                self._parts[row] = text
            else:
                return
            self._updated = now
        else:
            return
        self._caption_at_ns = time.time_ns()

    def _pending_question(self) -> str | None:
        if self._speaker is None:
            return None
        return " ".join(part for _, part in sorted(self._parts.items()) if part)[:500]

    def next_settle_deadline(self) -> float | None:
        """When an ordinary pending question can run, if no answer is in progress."""
        if self._working:
            return None
        question = self._pending_question()
        if not question or question.casefold().strip(_PUNCTUATION) in _LEAVE_COMMANDS:
            return None
        return self._updated + _QUESTION_SETTLE_SECONDS

    def _settled_question(self, now: float) -> str | None:
        question = self._pending_question()
        if question is None or now < self._updated + (_QUESTION_SETTLE_SECONDS if question else 6):
            return None
        return question

    def poll(self, state, now: float) -> bool:
        """Handle ready captions and return true for an explicit request to leave."""
        question = self._settled_question(now)
        if question and question.casefold().strip(_PUNCTUATION) in _LEAVE_COMMANDS:
            # Keep the longer settle time for commands that end the call.
            if now - self._updated >= 2:
                self._speaker, self._parts = None, {}
                return True
            question = None

        if self._working:
            try:
                answer, error, text_ready_at_ns, trace = self._results.get_nowait()
            except Empty:
                return False
            self._working = False
            if answer:
                error = self._enqueue_reply(answer, text_ready_at_ns, trace)
            state.set(wake_error=error)

        if question is None:
            return False
        self._speaker, self._parts = None, {}
        if question:
            trace = uuid.uuid4().hex
            token = turn_id.set(trace)
            try:
                mark("final_caption", at_ns=self._caption_at_ns)
                mark("caption_settled", duration_ms=round((now - self._updated) * 1000, 3))
                state.set(wake_questions=state.wake_questions + 1, wake_error=None)
                self._working = True
                mark("wake_worker_dispatched")
                threading.Thread(target=self._answer, args=(question, trace), name="meet-wake", daemon=True).start()
            finally:
                turn_id.reset(token)
        return False

    def _enqueue_reply(self, answer: str, text_ready_at_ns: int | None, trace: str | None) -> str | None:
        if self._can_queue_reply is not None and not self._can_queue_reply():
            return None
        from plugins.google_meet.process_manager import append_say

        try:
            append_say(self._queue_path, answer, text_ready_at_ns=text_ready_at_ns, trace_id=trace)
        except (OSError, TimeoutError):
            return "Could not queue the spoken response."
        if self._on_reply_queued is not None:
            self._on_reply_queued()
        return None

    def _answer(self, question: str, trace: str | None = None) -> None:
        token = turn_id.set(trace)
        try:
            mark("wake_worker_started")
            if self._on_prompt:
                answer = self._on_prompt(question)
            elif self._wake_session:
                from plugins.meeting_wake_chat import answer_in_chat

                answer = answer_in_chat(self._wake_session, question)
            else:
                answer = _answer(question)
            text_ready_at_ns = time.time_ns() if answer else None
            mark("reply_text_ready", at_ns=text_ready_at_ns, ok=bool(answer))
            error = None if answer else "The profile model returned an empty answer."
            if answer and self._on_reply_queued is not None:
                # The local Google Meet speaker can accept the reply from this thread.
                error = self._enqueue_reply(answer, text_ready_at_ns, trace)
                answer = ""
            self._results.put((answer, error, text_ready_at_ns, trace))
        except Exception as exc:
            from plugins.meeting_wake_chat import WakeChatError

            error = str(exc) if isinstance(exc, WakeChatError) else f"Profile model request failed ({type(exc).__name__})."
            mark("wake_worker_failed", error_type=type(exc).__name__)
            self._results.put(("", error, None, trace))
        finally:
            turn_id.reset(token)
