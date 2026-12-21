"""Off the answer path: one background thread delivers each event to Comms, with retries.

The hook only puts an event on an in-memory queue and returns. The worker, per event:

1. asks the Hub whether the chat is private; unless the Hub confirms it is not, nothing is sent;
2. finds the person (soar-id user id, email as fallback); with neither, nothing is sent;
3. gets the soar-id machine token (reused until shortly before expiry) and posts the ids to Comms.

Comms' answer decides what happens next: 2xx stops (a repeat or an unknown person also answers 200);
401/403 is logged as an error and stops (never a re-mint, never a retry); 429, 5xx, no answer or no
token yet is retried with backoff, always with the same ``event_id``, until one hour after the first
try; any other status is logged and stops. Logs carry the event id and a status, never text, email or
user id. The queue lives in memory: a gateway restart drops what is still waiting.
"""
from __future__ import annotations

import heapq
import itertools
import json
import logging
import random
import threading
import time
from dataclasses import dataclass, field

from . import person as person_mod
from . import transport as http
from .hub import PrivacyChecker
from .soar_id import TokenProvider

logger = logging.getLogger(__name__)

RETRY_WINDOW_S = 3600.0
BASE_DELAY_S = 5.0
MAX_DELAY_S = 300.0
MAX_QUEUE = 1000


@dataclass
class Event:
    event_id: str
    session_id: str
    message_id: str
    answer_at: str
    kind: str  # "answer" | "background"
    profile: str
    home: str


@dataclass
class _Job:
    event: Event
    first_at: float
    attempts: int = 0
    person: tuple | None = None
    done: bool = False
    outcome: str = ""


@dataclass
class Notifier:
    settings: object
    transport: object = None
    clock: object = time.monotonic
    autostart: bool = True
    resolve_person: object = person_mod.resolve
    rng: object = field(default_factory=lambda: random.Random())

    def __post_init__(self):
        self.transport = self.transport or http.request
        self.minter = TokenProvider(self.settings, self.transport, self.clock)
        self.privacy = PrivacyChecker(self.settings, self.transport, self.clock)
        self._heap: list = []
        self._seq = itertools.count()
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stopped = False
        self._warned_missing = False

    # ── the hook side: never blocks ───────────────────────────────────────────────────────────
    def submit(self, event: Event) -> bool:
        with self._cond:
            if self._stopped:
                return False
            if len(self._heap) >= MAX_QUEUE:
                logger.warning("soar-ai-notify: queue full, dropped %s", event.event_id)
                return False
            job = _Job(event, first_at=self.clock())
            heapq.heappush(self._heap, (job.first_at, next(self._seq), job))
            if self.autostart and self._thread is None:
                self._thread = threading.Thread(target=self._run, name="soar-ai-notify", daemon=True)
                self._thread.start()
            self._cond.notify()
        return True

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._heap.clear()
            self._cond.notify_all()

    def pending(self) -> int:
        with self._cond:
            return len(self._heap)

    def next_due(self) -> float | None:
        with self._cond:
            return self._heap[0][0] if self._heap else None

    # ── the worker ────────────────────────────────────────────────────────────────────────────
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stopped and (not self._heap or self._heap[0][0] > self.clock()):
                    wait = None if not self._heap else max(0.05, self._heap[0][0] - self.clock())
                    self._cond.wait(timeout=wait)
                if self._stopped:
                    return
            try:
                self.step()
            except Exception:  # noqa: BLE001 - the worker must survive anything
                logger.exception("soar-ai-notify: delivery step failed")

    def step(self) -> _Job | None:
        """Process the earliest job if it is due. Returns it (``done`` tells whether it finished)."""
        with self._cond:
            if not self._heap or self._heap[0][0] > self.clock():
                return None
            _, _, job = heapq.heappop(self._heap)
        delay = self._attempt(job)
        if delay is None:
            job.done = True
            return job
        job.attempts += 1
        next_at = self.clock() + delay
        if next_at > job.first_at + RETRY_WINDOW_S:
            job.done, job.outcome = True, "gave_up"
            logger.warning("soar-ai-notify: gave up on %s after %s tries", job.event.event_id, job.attempts)
            return job
        with self._cond:
            if not self._stopped:
                heapq.heappush(self._heap, (next_at, next(self._seq), job))
                self._cond.notify()
        return job

    def _backoff(self, job: _Job) -> float:
        base = min(BASE_DELAY_S * (2 ** job.attempts), MAX_DELAY_S)
        return base * (0.8 + 0.4 * self.rng.random())

    def _attempt(self, job: _Job) -> float | None:
        """None when the job is finished; else seconds until the next try."""
        ev, s = job.event, self.settings
        missing = s.missing()
        if missing:
            if not self._warned_missing:
                self._warned_missing = True
                logger.error("soar-ai-notify: switched on but not configured (%s); nothing is sent",
                             ", ".join(missing))
            job.outcome = "not_configured"
            return None
        # Checked on every try: a chat made private while a retry waits is not sent.
        if not self.privacy.confirmed_not_private(ev.profile, ev.session_id):
            job.outcome = "not_confirmed_public"
            logger.info("soar-ai-notify: %s not sent: the Hub did not confirm the chat is not private",
                        ev.event_id)
            return None
        if job.person is None:
            job.person = self.resolve_person(ev.home)
        user_id, email = job.person
        if not user_id and not email:
            job.outcome = "no_person"
            logger.warning("soar-ai-notify: %s not sent: no soar-id user id or email for the profile",
                           ev.event_id)
            return None
        bearer = self.minter.get()
        if not bearer:
            job.outcome = "no_token"
            return self._backoff(job)
        payload = {
            "event_id": ev.event_id,
            "user_id": user_id,
            "user_email": email,
            "session_id": ev.session_id,
            "message_id": ev.message_id,
            "answer_at": ev.answer_at,
            "kind": ev.kind,
        }
        headers = {"content-type": "application/json", "accept": "application/json",
                   "authorization": "Bearer " + bearer}
        try:
            res = self.transport("POST", s.answers_url, headers, json.dumps(payload).encode())
        except http.TransportError as exc:
            job.outcome = "no_answer"
            logger.warning("soar-ai-notify: %s: Comms did not answer (%s); will retry", ev.event_id, exc)
            return self._backoff(job)
        status = res.status
        if 200 <= status < 300:
            job.outcome = "sent"
            logger.info("soar-ai-notify: %s accepted by Comms (HTTP %s)", ev.event_id, status)
            return None
        if status in (401, 403):
            job.outcome = "refused"
            logger.error("soar-ai-notify: %s refused by Comms (HTTP %s): check the hermes-notify identity",
                         ev.event_id, status)
            return None
        if status == 429 or status >= 500:
            job.outcome = "retry"
            delay = self._backoff(job)
            if status == 429:
                try:
                    delay = max(delay, min(float(res.header("retry-after") or 0), MAX_DELAY_S))
                except ValueError:
                    pass
            logger.warning("soar-ai-notify: %s: Comms HTTP %s; will retry", ev.event_id, status)
            return delay
        job.outcome = "rejected"
        logger.warning("soar-ai-notify: %s rejected by Comms (HTTP %s); not retried", ev.event_id, status)
        return None
