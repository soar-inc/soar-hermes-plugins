"""soar_ai_notify with Hermes stubbed, a fake Comms, a fake soar-id and a fake Hub. Stdlib only:

    python3 -m unittest discover -s plugins/soar_ai_notify/tests -t .

All values below are fakes made for these tests.
"""
from __future__ import annotations

import base64
import importlib
import json
import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

pkg = importlib.import_module("plugins.soar_ai_notify")
config = importlib.import_module("plugins.soar_ai_notify.config")
delivery = importlib.import_module("plugins.soar_ai_notify.delivery")
transport = importlib.import_module("plugins.soar_ai_notify.transport")

COMMS = "https://comms.example.test"
ISSUER = "https://id.example.test"
HUB = "http://127.0.0.1:8790"
FAKE_SECRET = "fake-client-value"  # secret-scan: allow (test fake)
FAKE_HUB_BEARER = "fake-hub-value"  # secret-scan: allow (test fake)
QUESTION = "What is the revenue forecast for the secret project?"
ANSWER = "The forecast is 42 million for the secret project."
STAMP = 1797849200.5  # 2026-12-21T10:33:20.5Z
SID = "20261221_101500_ab12cd"

logging.getLogger("plugins.soar_ai_notify").setLevel(logging.CRITICAL)  # quiet unless a test captures


def make_jwt(aud="soar-comms-soar-ai", role="comms_soar_ai_notifier"):
    def seg(doc):
        return base64.urlsafe_b64encode(json.dumps(doc).encode()).decode().rstrip("=")
    return seg({"alg": "none"}) + "." + seg({"aud": aud, "sub": "svc:hermes-notify", "soar_role": role}) + ".sig"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeServers:
    """One transport that answers as soar-id, the Hub and Comms, and records every call."""

    def __init__(self):
        self.calls = []
        self.comms_status = [200]  # consumed in order; the last one repeats
        self.comms_raise = 0  # this many first Comms calls get no answer
        self.private = {}  # session_id -> True/False; missing -> 404 (the Hub doesn't know the chat)
        self.hub_status = 200
        self.hub_down = False
        self.mint_status = 200
        self.mint_aud = "soar-comms-soar-ai"
        self.mints = 0

    def comms_calls(self):
        return [c for c in self.calls if c["url"].startswith(COMMS)]

    def __call__(self, method, url, headers, body=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        if url == ISSUER + "/token":
            self.mints += 1
            if self.mint_status != 200:
                return transport.Response(self.mint_status, {}, b'{"error":"invalid_client"}')
            doc = {"access_token": make_jwt(self.mint_aud), "expires_in": 300, "token_type": "Bearer"}
            return transport.Response(200, {}, json.dumps(doc).encode())
        if url.startswith(HUB):
            if self.hub_down:
                raise transport.TransportError("ConnectionRefusedError")
            q = parse_qs(urlsplit(url).query)
            sid, prof = q["session_id"][0], q["profile"][0]
            if self.hub_status != 200:
                return transport.Response(self.hub_status, {}, b"{}")
            if sid not in self.private:
                return transport.Response(404, {}, b'{"error":"not_found"}')
            doc = {"profile": prof, "session_id": sid, "private": self.private[sid]}
            return transport.Response(200, {}, json.dumps(doc).encode())
        if url == COMMS + "/v1/soar-ai/answers":
            if self.comms_raise > 0:
                self.comms_raise -= 1
                raise transport.TransportError("TimeoutError")
            status = self.comms_status.pop(0) if len(self.comms_status) > 1 else self.comms_status[0]
            return transport.Response(status, {}, b"{}")
        raise AssertionError("unexpected call " + url)


def settings(**over):
    env = {
        config.COMMS_URL: COMMS, config.ISSUER: ISSUER, config.CLIENT_SECRET_ENV: FAKE_SECRET,
        config.HUB_URL: HUB, config.HUB_TOKEN_ENV: FAKE_HUB_BEARER,
    }
    env.update(over)
    return config.load(env)


def history(row_id=17, timestamp=STAMP, tool_calls=False):
    final = {"role": "assistant", "content": ANSWER, "_row_id": row_id, "timestamp": timestamp,
             "message_uid": "uid-final"}
    if tool_calls:
        final["tool_calls"] = [{"id": "call_1"}]
    return [{"role": "system", "content": "sys"}, {"role": "user", "content": QUESTION, "_row_id": 3}, final]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "profiles" / "sam"
        (self.home / "plugin-data" / "soar-ai-notify").mkdir(parents=True)
        (self.home / "plugin-data" / "soar-ai-notify" / "person.json").write_text(
            json.dumps({"user_id": "u-123", "email": "person@example.test"}))
        self.clock = Clock()
        self.servers = FakeServers()
        self.notifier = delivery.Notifier(settings(), transport=self.servers, clock=self.clock, autostart=False)
        self.env_before = os.environ.get(config.ENABLED)
        os.environ[config.ENABLED] = "1"
        pkg._notifier = self.notifier
        self._orig = (pkg._turn_agent, pkg._profile_home)
        pkg._turn_agent = lambda: self.current_agent
        pkg._profile_home = lambda: ("sam", str(self.home))
        self.current_agent = None

    def tearDown(self):
        pkg._turn_agent, pkg._profile_home = self._orig
        pkg._notifier = None
        if self.env_before is None:
            os.environ.pop(config.ENABLED, None)
        else:
            os.environ[config.ENABLED] = self.env_before
        self.tmp.cleanup()

    def use(self, notifier):
        self.notifier = notifier
        pkg._notifier = notifier

    def fire(self, session_id=SID, turn_id=None, hist=None, platform="tui", depth=0):
        self.current_agent = SimpleNamespace(session_id=session_id, _delegate_depth=depth)
        turn_id = turn_id or f"{session_id}:task-1:0a1b2c3d"
        pkg.post_llm_call(session_id=session_id, task_id="task-1", turn_id=turn_id,
                          user_message=QUESTION, assistant_response=ANSWER,
                          conversation_history=hist if hist is not None else history(),
                          model="soar-auto", platform=platform, side_question_token=None)

    def drain(self, max_steps=200):
        jobs = []
        for _ in range(max_steps):
            due = self.notifier.next_due()
            if due is None:
                break
            self.clock.now = max(self.clock.now, due)
            job = self.notifier.step()
            if job is not None and job.done:
                jobs.append(job)
        return jobs


class TestOneCallPerAnswer(Base):
    def test_one_finished_answer_makes_exactly_one_call_with_ids_only(self):
        self.servers.private[SID] = False
        self.fire()
        jobs = self.drain()
        calls = self.servers.comms_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(jobs[0].outcome, "sent")
        body = json.loads(calls[0]["body"])
        self.assertEqual(set(body), {"event_id", "user_id", "user_email", "session_id", "message_id",
                                     "answer_at", "kind"})
        self.assertEqual(body["event_id"], f"{SID}:{SID}:task-1:0a1b2c3d")
        self.assertEqual(body["session_id"], SID)
        self.assertEqual(body["message_id"], "17")
        self.assertEqual(body["kind"], "answer")
        self.assertEqual(body["answer_at"], "2026-12-21T10:33:20.500000Z")
        self.assertTrue(calls[0]["headers"]["authorization"].startswith("Bearer "))

    def test_payload_never_carries_question_or_answer_text(self):
        self.servers.private[SID] = False
        self.fire()
        self.drain()
        for call in self.servers.calls:
            blob = call["url"] + json.dumps(call["headers"]) + (call["body"] or b"").decode()
            for word in ("secret project", "42 million", "revenue"):
                self.assertNotIn(word, blob)

    def test_person_named_by_user_id_with_email_as_fallback(self):
        self.servers.private[SID] = False
        self.fire()
        self.drain()
        body = json.loads(self.servers.comms_calls()[0]["body"])
        self.assertEqual(body["user_id"], "u-123")
        self.assertEqual(body["user_email"], "person@example.test")

    def test_email_only_from_profile_env_when_no_person_file(self):
        (self.home / "plugin-data" / "soar-ai-notify" / "person.json").unlink()
        (self.home / ".env").write_text("OTHER=1\nGIT_AUTHOR_EMAIL='Person@Example.test'\n")
        self.servers.private[SID] = False
        self.fire()
        self.drain()
        body = json.loads(self.servers.comms_calls()[0]["body"])
        self.assertIsNone(body["user_id"])
        self.assertEqual(body["user_email"], "person@example.test")

    def test_no_person_sends_nothing(self):
        (self.home / "plugin-data" / "soar-ai-notify" / "person.json").unlink()
        self.servers.private[SID] = False
        self.fire()
        jobs = self.drain()
        self.assertEqual(self.servers.comms_calls(), [])
        self.assertEqual(jobs[0].outcome, "no_person")

    def test_background_task_is_one_call_with_kind_background(self):
        sid = "bg_101500_a1b2c3"
        self.servers.private[sid] = False
        self.fire(sid)
        self.drain()
        calls = self.servers.comms_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]["body"])["kind"], "background")

    def test_two_answers_two_calls(self):
        self.servers.private[SID] = False
        self.fire(turn_id="t1", hist=history(row_id=5))
        self.fire(turn_id="t2", hist=history(row_id=9))
        self.drain()
        ids = [json.loads(c["body"])["event_id"] for c in self.servers.comms_calls()]
        self.assertEqual(ids, [f"{SID}:t1", f"{SID}:t2"])


class TestLogs(Base):
    def test_logs_keep_ids_only(self):
        self.servers.private[SID] = False
        self.servers.comms_status = [503, 401]
        logger = logging.getLogger("plugins.soar_ai_notify")
        with self.assertLogs(logger, level="DEBUG") as captured:
            self.fire()
            self.drain()
        text = "\n".join(captured.output)
        self.assertIn(SID, text)
        for word in ("u-123", "person@example.test", "secret project", FAKE_SECRET, FAKE_HUB_BEARER, "Bearer"):
            self.assertNotIn(word, text)


class TestNothingSent(Base):
    def test_turn_without_a_stored_final_answer_is_not_sent(self):
        # Hermes doesn't call post_llm_call for a stopped (interrupted) turn at all. Turns whose last
        # row isn't a stored final answer (a tool step, an error, no row yet) are dropped here too.
        self.servers.private[SID] = False
        self.fire(hist=history(tool_calls=True))
        self.fire(hist=[{"role": "user", "content": QUESTION}])
        self.fire(hist=history(row_id=None))
        self.assertEqual(self.notifier.pending(), 0)

    def test_side_question_fork_is_not_sent(self):
        # /btw runs as a detached fork (_persist_disabled) that shares the parent's session id; Hermes
        # doesn't fire the hook for it, and the plugin refuses it as well.
        agent = SimpleNamespace(session_id=SID, _delegate_depth=0, _persist_disabled=True)
        event = pkg.build_event(session_id=SID, turn_id="t", conversation_history=history(), platform="tui",
                                agent=agent, profile="sam", home=str(self.home))
        self.assertIsNone(event)

    def test_subagent_turn_is_not_sent(self):
        self.fire(depth=1)
        self.assertEqual(self.notifier.pending(), 0)

    def test_turn_agent_for_another_session_is_not_sent(self):
        self.current_agent = SimpleNamespace(session_id="other", _delegate_depth=0)
        pkg.post_llm_call(session_id=SID, turn_id="t", conversation_history=history())
        self.current_agent = None
        pkg.post_llm_call(session_id=SID, turn_id="t", conversation_history=history())
        self.assertEqual(self.notifier.pending(), 0)

    def test_cron_and_preview_are_not_sent(self):
        self.fire("cron_abc123_20261221_101500", platform="cron")
        self.fire("preview_a1b2c3")
        self.assertEqual(self.notifier.pending(), 0)

    def test_private_chat_is_not_sent(self):
        self.servers.private[SID] = True
        self.fire()
        jobs = self.drain()
        self.assertEqual(self.servers.comms_calls(), [])
        self.assertEqual(jobs[0].outcome, "not_confirmed_public")

    def test_hub_down_sends_nothing(self):
        self.servers.private[SID] = False
        self.servers.hub_down = True
        self.fire()
        self.drain()
        self.assertEqual(self.servers.comms_calls(), [])

    def test_hub_unknown_chat_sends_nothing(self):
        self.fire()  # not in self.servers.private: the Hub answers 404
        self.drain()
        self.assertEqual(self.servers.comms_calls(), [])

    def test_hub_error_undecided_or_mismatch_sends_nothing(self):
        self.servers.private[SID] = False
        self.servers.hub_status = 503
        self.fire()
        self.drain()
        self.assertEqual(self.servers.comms_calls(), [])
        checker = self.notifier.privacy
        for doc in ({"profile": "sam", "session_id": SID, "private": False, "undecided": True},
                    {"profile": "sam", "session_id": "other", "private": False},
                    {"profile": "other", "session_id": SID, "private": False},
                    {"profile": "sam", "session_id": SID},
                    {"profile": "sam", "session_id": SID, "private": "false"}):
            checker._cache.clear()
            checker._transport = lambda *a, doc=doc, **k: transport.Response(200, {}, json.dumps(doc).encode())
            self.assertFalse(checker.confirmed_not_private("sam", SID), doc)

    def test_no_hub_bearer_configured_sends_nothing(self):
        self.use(delivery.Notifier(settings(**{config.HUB_TOKEN_ENV: ""}), transport=self.servers,
                                   clock=self.clock, autostart=False))
        self.servers.private[SID] = False
        self.fire()
        jobs = self.drain()
        self.assertEqual(self.servers.calls, [])
        self.assertEqual(jobs[0].outcome, "not_configured")

    def test_switch_off_sends_nothing(self):
        self.servers.private[SID] = False
        os.environ[config.ENABLED] = "0"
        self.fire()
        os.environ.pop(config.ENABLED)
        self.fire()
        self.assertEqual(self.notifier.pending(), 0)
        self.assertEqual(self.servers.calls, [])

    def test_switch_is_off_by_default(self):
        self.assertFalse(config.enabled({}))
        self.assertTrue(config.enabled({config.ENABLED: "true"}))


class TestRetries(Base):
    def test_retries_reuse_the_event_id_until_200(self):
        self.servers.private[SID] = False
        self.servers.comms_raise = 1
        self.servers.comms_status = [503, 429, 200]
        self.fire()
        jobs = self.drain()
        calls = self.servers.comms_calls()
        self.assertEqual(len(calls), 4)
        self.assertEqual(len({json.loads(c["body"])["event_id"] for c in calls}), 1)
        self.assertEqual(jobs[-1].outcome, "sent")
        self.assertEqual(self.notifier.pending(), 0)

    def test_retries_stop_after_one_hour(self):
        self.servers.private[SID] = False
        self.servers.comms_status = [500]
        start = self.clock.now
        self.fire()
        jobs = self.drain(max_steps=1000)
        self.assertEqual(jobs[-1].outcome, "gave_up")
        self.assertLessEqual(self.clock.now - start, delivery.RETRY_WINDOW_S)
        self.assertGreater(len(self.servers.comms_calls()), 5)
        self.assertEqual(self.notifier.pending(), 0)

    def test_401_and_403_stop_without_retry_or_remint(self):
        for status in (401, 403):
            sid = f"20261221_10150{status % 10}_ab12cd"
            self.servers.private[sid] = False
            self.servers.calls.clear()
            self.servers.comms_status = [status]
            mints = self.servers.mints
            self.fire(sid)
            jobs = self.drain()
            self.assertEqual(len(self.servers.comms_calls()), 1)
            self.assertEqual(jobs[-1].outcome, "refused")
            self.assertLessEqual(self.servers.mints - mints, 1)

    def test_other_4xx_is_not_retried(self):
        self.servers.private[SID] = False
        self.servers.comms_status = [400]
        self.fire()
        jobs = self.drain()
        self.assertEqual(len(self.servers.comms_calls()), 1)
        self.assertEqual(jobs[-1].outcome, "rejected")

    def test_chat_made_private_while_a_retry_waits_is_not_sent(self):
        self.servers.private[SID] = False
        self.servers.comms_status = [503, 200]
        self.fire()
        self.notifier.step()
        self.servers.private[SID] = True
        self.notifier.privacy._cache.clear()
        jobs = self.drain()
        self.assertEqual(len(self.servers.comms_calls()), 1)
        self.assertEqual(jobs[-1].outcome, "not_confirmed_public")


class TestMachineToken(Base):
    def test_reused_then_renewed_before_five_minutes(self):
        self.servers.private[SID] = False
        for i in range(3):
            self.fire(turn_id=f"t{i}")
        self.drain()
        self.assertEqual(self.servers.mints, 1)
        self.clock.now += 241  # a 300 s token is renewed 60 s early
        self.fire(turn_id="t9")
        self.drain()
        self.assertEqual(self.servers.mints, 2)

    def test_request_shape(self):
        self.servers.private[SID] = False
        self.fire()
        self.drain()
        mint = next(c for c in self.servers.calls if c["url"] == ISSUER + "/token")
        self.assertEqual(mint["body"], b"grant_type=client_credentials")
        basic = base64.b64decode(mint["headers"]["authorization"].split()[1]).decode()
        self.assertEqual(basic.split(":")[0], "hermes-notify")

    def test_refused_mint_cools_down_and_the_answer_is_retried(self):
        self.servers.private[SID] = False
        self.servers.mint_status = 401
        self.fire()
        self.notifier.step()
        self.assertEqual(self.servers.comms_calls(), [])
        self.servers.mint_status = 200
        jobs = self.drain()
        self.assertEqual(jobs[-1].outcome, "sent")
        self.assertEqual(len(self.servers.comms_calls()), 1)

    def test_wrong_audience_is_not_used(self):
        self.servers.private[SID] = False
        self.servers.mint_aud = "soar-directory"
        self.fire()
        self.notifier.step()
        self.assertEqual(self.servers.comms_calls(), [])


class TestNeverFailsTheAnswer(Base):
    def test_hook_swallows_every_error(self):
        def boom():
            raise RuntimeError("broken")
        pkg._turn_agent = boom
        self.assertIsNone(pkg.post_llm_call(session_id=SID, turn_id="t", conversation_history=history()))

    def test_hook_does_no_network_on_the_turn_thread(self):
        seen = []

        def slow_transport(*a, **k):
            seen.append(1)
            time.sleep(2)
            raise AssertionError("network on the turn thread")
        self.use(delivery.Notifier(settings(), transport=slow_transport, clock=self.clock, autostart=False))
        t0 = time.monotonic()
        self.fire()
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(seen, [])
        self.assertEqual(self.notifier.pending(), 1)

    def test_background_thread_delivers(self):
        self.servers.private[SID] = False
        self.use(delivery.Notifier(settings(), transport=self.servers, autostart=True))
        self.fire()
        deadline = time.monotonic() + 5
        while not self.servers.comms_calls() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.notifier.stop()
        self.assertEqual(len(self.servers.comms_calls()), 1)

    def test_queue_is_bounded(self):
        for i in range(delivery.MAX_QUEUE + 5):
            self.fire(turn_id=f"t{i}")
        self.assertEqual(self.notifier.pending(), delivery.MAX_QUEUE)

    def test_register_adds_only_post_llm_call(self):
        hooks = []
        ctx = SimpleNamespace(register_hook=lambda name, fn: hooks.append(name), on_unload=lambda fn: None)
        pkg.register(ctx)
        self.assertEqual(hooks, ["post_llm_call"])


class TestConfig(unittest.TestCase):
    def test_only_https_or_loopback_http(self):
        self.assertEqual(config.safe_base_url("https://a.example.test/"), "https://a.example.test")
        self.assertEqual(config.safe_base_url("http://127.0.0.1:8790"), "http://127.0.0.1:8790")
        self.assertIsNone(config.safe_base_url("http://comms.example.test"))
        self.assertIsNone(config.safe_base_url("https://u:p@a.example.test"))  # secret-scan: allow (fake)
        self.assertIsNone(config.safe_base_url("ftp://a.example.test"))

    def test_secret_from_file_and_never_in_repr(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write(FAKE_SECRET + "\n")
        try:
            s = config.load({config.CLIENT_SECRET_ENV + "_FILE": fh.name})
            self.assertEqual(s.client_secret, FAKE_SECRET)
            self.assertNotIn(FAKE_SECRET, repr(s))
        finally:
            os.unlink(fh.name)

    def test_missing_lists_env_names(self):
        self.assertEqual(config.load({}).missing(),
                         [config.COMMS_URL, config.ISSUER, config.CLIENT_SECRET_ENV, config.HUB_TOKEN_ENV])

    def test_iso_time(self):
        self.assertEqual(pkg.iso_time(1797849200), "2026-12-21T10:33:20Z")
        self.assertTrue(pkg.iso_time(None).endswith("Z"))


if __name__ == "__main__":
    unittest.main()
