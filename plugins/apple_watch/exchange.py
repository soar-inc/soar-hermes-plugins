import re
from time import monotonic
from uuid import uuid4

WAKE = re.compile(r"^hey[\s,.:—–-]+dev\b[\s,.!?;:—–-]*", re.IGNORECASE)
FOLLOW_UP_WINDOW = 45
WAKE_ONLY_WINDOW = 6
TURN_LIFETIME = 30



class VoiceExchange:
    def __init__(self, session, answer):
        self.session = session
        self.answer = answer
        self.hermes_session = uuid4()
        self.waiting_for_question_until = 0
        self.follow_up_until = 0
        self.previous_exchange = None
        self.pending = None

    def accept(self, transcript):
        self.pending = None
        now = monotonic()
        wake = WAKE.match(transcript)
        question = transcript[wake.end():] if wake else transcript
        if wake:
            self.follow_up_until = 0
        if wake and not question:
            self.waiting_for_question_until = now + WAKE_ONLY_WINDOW
            return {"reply": "", "ignored": True}
        addressed = bool(wake) or now < self.waiting_for_question_until
        self.waiting_for_question_until = 0
        if not addressed:
            if now >= self.follow_up_until:
                return {"ignored": True}
            self.follow_up_until = 0
            decision = self.answer(question, self.hermes_session, previous_exchange=self.previous_exchange)
            if not decision.get("accepted"):
                return {"ignored": True}
        turn = uuid4()
        self.pending = turn, question, monotonic() + TURN_LIFETIME
        return {"turn": str(turn)}

    def reply(self, turn):
        if self.pending is None or self.pending[0] != turn:
            return None
        _, question, expires = self.pending
        self.pending = None
        if monotonic() >= expires:
            return None
        output = self.answer(question, self.hermes_session)
        if reply := output.get("reply"):
            self.previous_exchange = (question, reply)
            self.follow_up_until = monotonic() + FOLLOW_UP_WINDOW
        else:
            self.follow_up_until = 0
        return output
