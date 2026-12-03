"""Exercise unattended Soar Meet auth without contacting a deployment."""

import base64
import sys
import unittest
from concurrent.futures import Future
from tempfile import TemporaryDirectory
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


def hermes_module(name, **members):
    module = ModuleType(name)
    module.__dict__.update(members)
    return module


# The standalone plugin checkout does not ship the Hermes or Playwright runtime.
with patch.dict(sys.modules, {
    "hermes_constants": hermes_module("hermes_constants", get_hermes_home=lambda: "/tmp/test-hermes"),
    "utils": hermes_module("utils", atomic_json_write=Mock()),
    "hermes_cli.browser_runtime": hermes_module("hermes_cli.browser_runtime", chromium_executable=lambda: "chrome"),
    "playwright.sync_api": hermes_module("playwright.sync_api", Error=OSError),
    "plugins.google_meet": hermes_module(
        "plugins.google_meet", __path__=[str(Path(__file__).resolve().parents[1] / "plugins" / "google_meet")],
    ),
    "plugins.google_meet.agent_turn": hermes_module("plugins.google_meet.agent_turn", MeetAgentTurn=object),
    "plugins.google_meet.audio_bridge": hermes_module("plugins.google_meet.audio_bridge", AudioBridge=Mock()),
    "plugins.google_meet.meet_bot": hermes_module(
        "plugins.google_meet.meet_bot", _BotState=object, _STATUS_FIELDS=(),
        _start_realtime_speaker=Mock(), _teardown_realtime=Mock(),
    ),
    "plugins.google_meet.wake_caption": hermes_module("plugins.google_meet.wake_caption", CaptionWake=Mock()),
}):
    from plugins.google_meet import presentation as shared_presentation
    from plugins.soar_meet import bot, invite_listener, presentation, service_auth


TOKEN_URL = "https://identity.example/token"
WS_URL = "wss://relay.example/ws"
DASHBOARD = "https://build.soar.inc/dashboard"
USER = {"id": "dev-id", "name": "Dev Agent"}


def response(status, body=None, headers=None):
    return SimpleNamespace(status=status, headers=headers or {}, json=lambda: body, dispose=Mock())


class ServiceAuthTests(unittest.TestCase):
    def test_separate_credentials_exchange_into_same_cookie_context(self):
        request = Mock()
        comms_token = response(200, {"access_token": "comms-token", "token_type": "Bearer", "expires_in": 300})
        comms_session = response(200, {"user": {**USER, "role": "employee"}, "expiresIn": 200},
                                 {"set-cookie": "comms=opaque"})
        build_token = response(200, {"access_token": "build-token", "token_type": "Bearer", "expires_in": 300})
        build_session = response(204, headers={"set-cookie": "flowmind=opaque"})
        request.post.side_effect = [comms_token, comms_session, build_token, build_session]
        cfg = service_auth.ServiceAuth.from_settings({
            "COMMS_CLIENT_ID": "comms-dev", "COMMS_CLIENT_SECRET": "a+b",
            "FLOWMIND_CLIENT_ID": "build-dev", "FLOWMIND_CLIENT_SECRET": "other",
            "SOAR_ID_TOKEN_URL": TOKEN_URL, "COMMS_WS_URL": WS_URL,
        }.get)
        self.assertEqual(cfg.comms.open_comms(request), (USER, 200))
        self.assertEqual(cfg.flowmind.open_flowmind(request), 300)
        comms_auth, comms_api, build_auth, build_api = request.post.call_args_list
        self.assertEqual(comms_auth.args[0], TOKEN_URL)
        self.assertEqual(comms_auth.kwargs["form"], {"grant_type": "client_credentials"})
        basic = base64.b64decode(comms_auth.kwargs["headers"]["Authorization"].split()[1])
        self.assertEqual(basic, b"comms-dev:a%2Bb")
        self.assertEqual(build_auth.args[0], TOKEN_URL)
        self.assertEqual(comms_api.args[0], "https://meet.soar.inc/api/auth/dev-session")
        self.assertEqual(comms_api.kwargs["headers"], {"Authorization": "Bearer comms-token"})
        self.assertEqual(build_api.args[0], "https://build.soar.inc/api/auth/presentation-session")
        self.assertEqual(build_api.kwargs["headers"], {"Authorization": "Bearer build-token"})
        self.assertTrue(all(call.kwargs["max_redirects"] == 0 for call in request.post.call_args_list))
        for item in (comms_token, comms_session, build_token, build_session):
            item.dispose.assert_called_once()

    def test_legacy_is_opt_out_and_partial_service_config_is_rejected(self):
        cfg = service_auth.ServiceAuth.from_settings({}.get)
        self.assertIsNone(cfg.comms)
        self.assertIsNone(cfg.flowmind)
        with self.assertRaises(service_auth.ServiceAuthError):
            service_auth.ServiceAuth.from_settings({"COMMS_CLIENT_ID": "dev"}.get)
        with self.assertRaises(service_auth.ServiceAuthError):
            service_auth.ServiceAuth.from_settings({"COMMS_WS_URL": "wss://relay.example/ws?token=bad"}.get)

    def test_refusal_has_no_bearer_in_errors_and_does_not_retry_legacy(self):
        request = Mock()
        request.post.side_effect = OSError("Authorization: secret unredacted")
        client = service_auth.ServiceClient(TOKEN_URL, "comms-dev", "secret unredacted")
        with self.assertRaisesRegex(service_auth.ServiceAuthError, "token endpoint could not be reached") as error:
            client.open_comms(request)
        self.assertNotIn("secret", str(error.exception))
        self.assertNotIn("secret", repr(client))
        request.post.assert_called_once()

    def test_temporary_http_failures_are_distinct_from_rejected_credentials(self):
        client = service_auth.ServiceClient(TOKEN_URL, "dev", "secret")
        for status in (401, 403, 408, 429, 502, 503):
            with self.subTest(status=status):
                request = Mock()
                refused = response(status)
                request.post.return_value = refused
                with self.assertRaises(service_auth.ServiceAuthError) as failure:
                    client.open_flowmind(request)
                self.assertEqual(isinstance(failure.exception, service_auth.ServiceAuthUnavailable), status >= 408)
                refused.dispose.assert_called_once()

    def test_cold_invite_listener_bootstraps_a_separate_session(self):
        playwright = Mock()
        client = Mock()
        client.open_comms.return_value = (USER, 300)
        cfg = service_auth.ServiceAuth(client, None, WS_URL)
        request = playwright.request.new_context.return_value
        with patch.object(invite_listener, "request_identity", return_value=USER), patch.object(
            invite_listener, "_listen"
        ) as listen:
            invite_listener._listen_service(playwright, cfg, set())
        playwright.request.new_context.assert_called_once_with()
        client.open_comms.assert_called_once_with(request)
        listen.assert_called_once()
        self.assertEqual(listen.call_args.args[:3], (request, USER, WS_URL))
        self.assertGreater(listen.call_args.kwargs["listen_for"], 200)
        self.assertTrue(listen.call_args.kwargs["report_availability"])
        request.dispose.assert_called_once()

    def test_invite_heartbeat_distinguishes_busy_ready_and_unknown(self):
        cases = [
            ([{"alive": True, "inCall": True}], "busy"),
            ([{"alive": False, "ok": True}, {"reason": "no active meeting"}], "ready"),
            ([{"error": "unavailable"}, {"reason": "no active meeting"}], "unknown"),
        ]
        for statuses, expected in cases:
            with self.subTest(status=expected), patch.object(invite_listener, "_hermes", side_effect=statuses):
                request = Mock()
                heartbeat = request.post.return_value
                invite_listener._report_availability(request)
                self.assertEqual(request.post.call_args.kwargs["data"], {"status": expected})
                heartbeat.dispose.assert_called_once()
    def test_reconnect_recovers_fresh_named_invite_and_deduplicates_live_delivery(self):
        sent = invite_listener.datetime.fromisoformat("2026-12-02T12:00:00+00:00").timestamp()
        pending = {"invites": [
            {"conversationId": "room", "callId": "call-1", "invitedAt": "2026-12-02T12:00:00Z"},
            {"conversationId": "room", "callId": "call-2", "invitedAt": "2026-12-02T11:59:00Z"},
            {"conversationId": "room", "callId": "call-3", "invitedAt": "2026-12-02T12:00:00"},
        ]}
        request, seen = Mock(), set()
        with patch.object(invite_listener, "api_json", return_value=pending) as api, patch.object(
            invite_listener.time, "time", return_value=sent + 5
        ), patch.object(invite_listener, "_offer_join", return_value=True) as offer:
            invite_listener._reconcile_invites(request, USER["id"], seen)
            invite_listener._offer_unseen(request, USER["id"], ("room", "call-1", sent + 0.25), seen, sent + 5)
            invite_listener._reconcile_invites(request, USER["id"], seen)
        api.assert_called_with(request, "calls/dev-invites")
        offer.assert_called_once_with(request, USER["id"], "room", "call-1", sent, acknowledge=True)

    def test_escalation_live_event_only_answers_the_explicitly_named_invitee(self):
        sent = "2026-12-02T12:00:00Z"
        now = invite_listener.datetime.fromisoformat(sent.replace("Z", "+00:00")).timestamp()
        payload = {"callId": "group-call", "namedInvitees": [USER["id"]]}
        frame = {"event": "domain-event", "data": {"type": "comms.call.started", "actor": "alice",
                 "conversationId": "new-group", "occurredAt": sent, "payload": payload}}
        self.assertEqual(invite_listener.direct_invite(frame, USER["id"], now), ("new-group", "group-call", now))
        self.assertIsNone(invite_listener.direct_invite(frame, "original-peer", now))
        del payload["namedInvitees"]
        self.assertIsNone(invite_listener.direct_invite(frame, USER["id"], now))

    def test_failed_launch_stays_replayable_until_actual_media_admission(self):
        request, seen = Mock(), set()
        request.post.return_value.ok = True
        request.post.return_value.json.return_value = {"admitted": True}
        now = 100
        invite = ("group", "call", now)
        idle = {"ok": True, "alive": False}
        roster = {"callId": "call", "participants": ["alice"]}
        admitted = {"callId": "call", "participants": ["alice", USER["id"]]}
        with TemporaryDirectory() as home, patch.object(invite_listener, "get_hermes_home", return_value=home), patch.object(
            invite_listener, "active_call", return_value=True
        ), patch.object(invite_listener.time, "time", return_value=now), patch.object(
            invite_listener, "api_json", side_effect=[roster, roster, admitted]
        ), patch.object(invite_listener, "_hermes", side_effect=[idle, idle, {"ok": True}, idle, idle, {"ok": True}]) as cli:
            for _ in range(2):
                self.assertFalse(invite_listener._offer_unseen(request, USER["id"], invite, seen, now, acknowledge=True))
                self.assertFalse(seen)
            self.assertTrue(invite_listener._offer_unseen(request, USER["id"], invite, seen, now, acknowledge=True))
        self.assertEqual(sum(call.args[1] == "join" for call in cli.call_args_list), 2)
        request.post.assert_called_once()
        self.assertIn(invite, seen)

    def test_reconnect_checks_pending_invites_after_socket_identity_is_verified(self):
        request, connect, socket = Mock(), Mock(), Mock()
        connect.return_value.__enter__ = lambda _: socket
        connect.return_value.__exit__ = lambda *_: False
        socket.recv.side_effect = [
            '{"event":"connected","data":{"userId":"someone-else"}}',
            '{"event":"connected","data":{"userId":"dev-id"}}',
            OSError("socket closed"),
        ]
        seen = set()
        with patch.dict(sys.modules, {
            "playwright.sync_api": hermes_module("playwright.sync_api", Error=OSError),
            "websockets.sync.client": hermes_module("websockets.sync.client", connect=connect),
        }), patch.object(invite_listener, "api_json", return_value={"ticket": "short-ticket"}), patch.object(
            invite_listener, "_reconcile_invites"
        ) as replay:
            with self.assertRaisesRegex(ValueError, "identity could not be verified"):
                invite_listener._listen(request, USER, WS_URL, seen, recover_invites=True)
            replay.assert_not_called()
            with self.assertRaisesRegex(OSError, "socket closed"):
                invite_listener._listen(request, USER, WS_URL, seen, recover_invites=True)
            replay.assert_called_once_with(request, USER["id"], seen)

    def test_pending_invite_retries_while_roster_is_not_ready(self):
        sent = invite_listener.datetime.fromisoformat("2026-12-02T12:00:00+00:00").timestamp()
        pending = {"invites": [{"conversationId": "room", "callId": "call-1",
                                "invitedAt": "2026-12-02T12:00:00Z"}]}
        request, seen = Mock(), set()
        with patch.object(invite_listener, "api_json", return_value=pending), patch.object(
            invite_listener.time, "time", return_value=sent + 5
        ), patch.object(invite_listener, "_offer_join", side_effect=[False, True]) as offer:
            self.assertTrue(invite_listener._reconcile_invites(request, USER["id"], seen))
            self.assertFalse(seen)
            self.assertFalse(invite_listener._reconcile_invites(request, USER["id"], seen))
            self.assertFalse(invite_listener._reconcile_invites(request, USER["id"], seen))
        self.assertEqual(offer.call_count, 2)

    def test_service_listener_retries_pending_invite_without_reconnecting(self):
        request, connect, socket = Mock(), Mock(), Mock()
        connect.return_value.__enter__ = lambda _: socket
        connect.return_value.__exit__ = lambda *_: False
        now = [100]

        def receive(timeout):
            if socket.recv.call_count == 1:
                return '{"event":"connected","data":{"userId":"dev-id"}}'
            if socket.recv.call_count == 2:
                self.assertEqual(timeout, invite_listener._RETRY_INVITE_S)
                now[0] += timeout
                raise TimeoutError
            raise OSError("socket closed")

        socket.recv.side_effect = receive
        with patch.dict(sys.modules, {
            "playwright.sync_api": hermes_module("playwright.sync_api", Error=OSError),
            "websockets.sync.client": hermes_module("websockets.sync.client", connect=connect),
        }), patch.object(invite_listener, "api_json", return_value={"ticket": "short-ticket"}), patch.object(
            invite_listener, "_reconcile_invites", side_effect=[True, False]
        ) as replay, patch.object(invite_listener.time, "monotonic", side_effect=lambda: now[0]):
            with self.assertRaisesRegex(OSError, "socket closed"):
                invite_listener._listen(request, USER, WS_URL, set(), recover_invites=True)
        self.assertEqual(replay.call_count, 2)
        connect.assert_called_once()

    def test_browser_recovery_pins_original_call_and_disables_start(self):
        state = SimpleNamespace(call_id=None, rejoining=False)
        state.set = lambda **values: vars(state).update(values)
        args = SimpleNamespace(mode="transcribe", until=None, start_call=True, expected_call_id=None)
        stop = {"stop": False}
        calls = []

        def connect(_playwright, options, _url, realtime, *_):
            calls.append((options, realtime["audio_stop"]))
            if len(calls) == 1:
                state.call_id = "original-call"
                raise bot._BrowserClosed
            self.assertTrue(calls[0][1]["stop"])
            self.assertTrue(state.rejoining)
            self.assertEqual(options.expected_call_id, "original-call")
            self.assertFalse(options.start_call)
            if len(calls) == 2:
                raise bot._RejoinTimedOut

        with patch.object(bot, "_connect_browser", side_effect=connect), patch.object(bot, "_REJOIN_DELAYS", (0, 0)):
            bot._run_browser(Mock(), args, "https://meet.soar.inc/chat/room?join=1", state, stop)
        self.assertEqual(len(calls), 3)
        self.assertEqual(state.rejoin_attempts, 2)

    def test_rejoin_timeout_rechecks_original_call_before_retry(self):
        for active in (True, False):
            with self.subTest(active=active):
                page, state = Mock(), Mock(rejoining=True)
                with patch.object(bot, "_get_comms", return_value=[{"id": "room"}]), patch.object(
                    bot, "_ring_answer"
                ), patch.object(bot, "active_call", return_value=active) as original, patch.object(
                    bot.time, "monotonic", side_effect=[0, 15]
                ):
                    args = (page, "https://meet.soar.inc/chat/room", state, {"stop": False})
                    if active:
                        with self.assertRaises(bot._RejoinTimedOut):
                            bot._wait_for_call(*args, expected_call="original-call")
                        state.set.assert_not_called()
                    else:
                        self.assertEqual(bot._wait_for_call(*args, expected_call="original-call"), (False, None))
                        state.set.assert_called_once_with(leave_reason="call_ended")
                original.assert_called_once_with(page.request, "room", "original-call")

    def test_transient_rejoin_http_error_uses_remaining_retry(self):
        state = SimpleNamespace(call_id="original", rejoining=False)
        state.set = lambda **fields: vars(state).update(fields)
        args = SimpleNamespace(mode="transcribe", until=None, start_call=True)
        with patch.object(bot, "_connect_browser", side_effect=[
            bot._BrowserClosed(), invite_listener.ApiRefused(502), None,
        ]) as connect, patch.object(bot, "_REJOIN_DELAYS", (0, 0)):
            bot._run_browser(Mock(), args, "https://meet.soar.inc/chat/room", state, {"stop": False})
        self.assertEqual(connect.call_count, 3)
        self.assertEqual(connect.call_args.args[1].expected_call_id, "original")
        self.assertFalse(connect.call_args.args[1].start_call)

    def test_invited_browser_does_not_claim_join_on_visible_controls_without_media(self):
        page, state = Mock(), Mock(rejoining=False)
        page.url = "https://meet.soar.inc/chat/room"
        current = [100.0]
        page.wait_for_timeout.side_effect = lambda ms: current.__setitem__(0, current[0] + ms / 1000)
        with patch.object(bot, "_get_comms", return_value=[{"id": "room"}]), patch.object(
            bot, "_ring_answer"
        ), patch.object(bot, "_call_connection", return_value=("participant_absent", "call")), patch.object(
            bot.time, "monotonic", side_effect=lambda: current[0],
        ):
            self.assertEqual(bot._wait_for_call(page, page.url, state, {"stop": False},
                                               expected_call="call", participant_id=USER["id"]), (False, None))
        self.assertEqual(current[0], 115)
        self.assertNotIn("in_call", state.set.call_args.kwargs)
        self.assertIn("Could not connect", state.set.call_args.kwargs["error"])

    def test_share_restore_requires_confirmed_membership_in_original_call(self):
        for call_id, membership, expect_restore in (
            ("original", "connected", True),
            ("original", "call_ended", False),
            ("original", "participant_absent", False),
            ("replacement", "connected", False),
        ):
            with self.subTest(call_id=call_id, membership=membership):
                page, share = Mock(), Mock()
                share.phase = "idle"
                page.is_closed.return_value = False
                saved = (DASHBOARD, "FlowMind", Mock())
                state = SimpleNamespace(call_id=call_id, recovery_share=("original", saved), set=Mock())
                with patch.object(bot, "_call_connection", return_value=(membership, call_id)):
                    bot._restore_active_share(page, share, state, {"stop": False}, "room", USER["id"], None)
                    if expect_restore:
                        target, check = share.restore_share.call_args.args
                        self.assertEqual(target, saved)
                        self.assertTrue(check())
                    else:
                        share.restore_share.assert_not_called()
                if membership == "participant_absent":
                    self.assertEqual(state.recovery_share, ("original", saved))
                else:
                    self.assertIsNone(state.recovery_share)

    def test_clean_browser_close_preserves_share_until_delayed_roster_confirms(self):
        page, share = Mock(), Mock(phase="idle")
        saved = (DASHBOARD, "FlowMind", Mock())
        share.recovery_share.return_value = saved
        state = Mock(call_id="original", leave_reason=None, recovery_share=None)
        page.is_closed.return_value = True
        stop = {"stop": False}
        with bot._remember_share_if_browser_closes(page, share, state, stop):
            pass
        self.assertEqual(state.recovery_share, ("original", saved))
        page.is_closed.return_value = False
        with patch.object(bot, "_call_connection", side_effect=[
            ("participant_absent", "original"),
        ] * 5 + [("connected", "original")]):
            for _ in range(5):
                bot._restore_active_share(page, share, state, stop, "room", USER["id"], None)
                share.restore_share.assert_not_called()
                self.assertIsNotNone(state.recovery_share)
            bot._restore_active_share(page, share, state, stop, "room", USER["id"], None)
        self.assertEqual(share.restore_share.call_args.args[0], saved)
        self.assertIsNone(state.recovery_share)

    def test_paused_stopped_and_unverified_shares_do_not_become_recovery_targets(self):
        obj = presentation.SoarPresentation(Mock(), Mock(), capture_key="capture")
        obj.tab, obj.url, obj.title = Mock(), DASHBOARD, "FlowMind"
        original_picker = obj._recovery_picker = Mock()
        for phase in ("idle", "failed", "verifying-presentation"):
            obj.phase = phase
            self.assertIsNone(obj.recovery_share())
        obj.phase = "presenting"
        self.assertEqual(obj.recovery_share(), (DASHBOARD, "FlowMind", original_picker))

    def test_share_restore_reports_success_only_after_capture_and_guards_the_picker(self):
        state = Mock()
        obj = presentation.SoarPresentation(Mock(), state, capture_key="capture")
        picker = Mock()
        is_original_call = Mock(return_value=False)
        modules = {
            "hermes_cli.config": hermes_module("hermes_cli.config", load_config_readonly=lambda: {}),
            "hermes_cli.tools_config": hermes_module("hermes_cli.tools_config", _get_platform_tools=lambda *_: ["computer_use"]),
            "hermes_constants": hermes_module("hermes_constants", get_hermes_home=lambda: "/tmp/profiles/long-horizon"),
            "plugins.google_meet.presentation": shared_presentation,
            "plugins.google_meet.voice_tools": hermes_module("plugins.google_meet.voice_tools", uses_computer_use_picker=lambda _: True),
        }
        with patch.dict(sys.modules, modules), patch.object(obj, "start") as start, patch.object(
            shared_presentation, "_presentation_url", side_effect=lambda url: url,
        ):
            obj.restore_share((DASHBOARD, "FlowMind", picker), is_original_call)
            state.set.assert_not_called()
            callback = start.call_args.kwargs["picker"]
            with self.assertRaisesRegex(presentation.PresentationError, "original"):
                callback("window", lambda: True)
            picker.assert_not_called()
            is_original_call.return_value = True
            callback("window", lambda: True)
            picker.assert_called_once()
            self.assertIs(obj._recovery_picker, picker)
            obj._complete({"ok": True, "state": "presenting"})
        self.assertGreater(state.set.call_args.kwargs["share_resumed_at"], 0)

    def test_intentional_leave_does_not_trigger_browser_recovery(self):
        page = Mock()
        page.is_closed.return_value = True
        state = SimpleNamespace(call_id="original-call", joined_at=123, leave_reason="voice_requested")
        with bot._watch_browser_close(page, state, {"stop": False}):
            pass
        state.leave_reason = None
        with bot._watch_browser_close(page, state, {"stop": True}):
            pass
        with self.assertRaises(bot._BrowserClosed):
            with bot._watch_browser_close(page, state, {"stop": False}):
                pass

    def test_target_closed_error_triggers_recovery_even_before_page_close_event(self):
        class TargetClosedError(OSError):
            pass

        page = Mock()
        page.is_closed.return_value = False
        state = SimpleNamespace(call_id="original-call", joined_at=123, leave_reason=None)
        with self.assertRaises(bot._BrowserClosed):
            with bot._watch_browser_close(page, state, {"stop": False}):
                raise TargetClosedError("Chrome connection closed")

    def test_scheduled_end_prevents_browser_restart(self):
        state = Mock(call_id="original-call", rejoining=True)
        args = SimpleNamespace(mode="realtime", until=0, start_call=True)
        with patch.object(bot, "_connect_browser") as connect:
            bot._run_browser(Mock(), args, "https://meet.soar.inc/chat/room", state, {"stop": False})
        connect.assert_not_called()
        state.set.assert_called_once_with(leave_reason="scheduled_end")

    def test_cold_meeting_browser_authenticates_before_opening_the_call(self):
        playwright, client, state = Mock(), Mock(), Mock(rejoining=False)
        client.open_comms.return_value = (USER, 300)
        browser = playwright.chromium.launch.return_value
        context = browser.new_context.return_value
        page = context.new_page.return_value
        args = SimpleNamespace(mode="transcribe", headed=False, until=10, start_call=True)
        service = service_auth.ServiceAuth(client, None, None)
        url = "https://meet.soar.inc/chat/conversation?join=1"

        def exchange(_request):
            page.goto.assert_not_called()
            return USER, 300

        client.open_comms.side_effect = exchange
        with patch.object(bot.ServiceAuth, "load", return_value=service), patch.object(
            bot, "read_json"
        ) as read_saved, patch.object(bot, "identity", return_value=USER), patch.object(
            bot, "_wait_for_call", return_value=(False, None)
        ):
            bot._connect_browser(playwright, args, url, {}, state, {"stop": False})
        self.assertIsNone(browser.new_context.call_args.kwargs["storage_state"])
        read_saved.assert_not_called()
        client.open_comms.assert_called_once_with(context.request)
        page.goto.assert_called_once_with(url, wait_until="domcontentloaded", timeout=30000)

    def test_comms_renews_the_same_context_and_fails_if_identity_changes(self):
        request = Mock()
        client = Mock()
        client.open_comms.side_effect = [(USER, 300), ({**USER, "id": "different"}, 300)]
        renew = bot._comms_renewal(request, client, USER, 100, 300)
        with patch.object(bot.time, "monotonic", side_effect=[339, 340, 579, 580]):
            renew()
            renew()
            renew()
            self.assertEqual(client.open_comms.call_count, 1)
            with self.assertRaisesRegex(service_auth.ServiceAuthError, "participant changed"):
                renew()
        self.assertEqual(client.open_comms.call_args.args, (request,))

    def test_late_invite_does_not_start_or_join_a_replacement_call(self):
        page = Mock()
        with patch.object(bot, "active_call", return_value=None):
            bot._pin_invited_call(page, "conversation", "expected")
            (_, start), (_, join) = [entry.args for entry in page.route.call_args_list]
            route = Mock(request=SimpleNamespace(method="POST", url=(
                "https://meet.soar.inc/api/comms/v1/conversations/conversation/calls/replacement/join-token"
            )))
            start(route)
            join(route)
            self.assertEqual([entry.kwargs["status"] for entry in route.fulfill.call_args_list], [404, 404])
            route.continue_.assert_not_called()

    def test_flowmind_renews_before_share_and_while_same_tab_is_active(self):
        context = SimpleNamespace(request=Mock())
        obj = presentation.SoarPresentation(
            SimpleNamespace(context=context), Mock(), capture_key="capture", flowmind_client=Mock(),
        )
        obj._flowmind_client.open_flowmind.return_value = 300
        tab = object()
        with patch.object(presentation.time, "monotonic", return_value=100), patch.object(
            presentation.Presentation, "_load_page", return_value=DASHBOARD
        ) as load:
            self.assertEqual(obj._load_page(tab, DASHBOARD), DASHBOARD)
            load.assert_called_once_with(tab, DASHBOARD, timeout=2500)
        obj._flowmind_client.open_flowmind.assert_called_once_with(context.request, deadline=101.8)
        obj.phase, obj.url, obj.tab = "presenting", DASHBOARD, tab
        future = Future()
        obj._flowmind_executor = Mock()
        obj._flowmind_executor.submit.return_value = future
        with patch.object(presentation.Presentation, "poll"), patch.object(
            presentation.time, "monotonic", return_value=340
        ):
            obj.poll()
            obj.poll()
            obj._flowmind_executor.submit.assert_called_once()
            future.set_result(([{"name": "auth", "domain": "build.soar.inc"}], 580))
            context.add_cookies = Mock()
            obj.poll()
            context.add_cookies.assert_called_once()
        obj._flowmind_client.open_flowmind.assert_called_once()
        self.assertIs(obj.tab, tab)

    def test_slow_auth_and_navigation_share_one_deadline(self):
        current = [100.0]
        obj = presentation.SoarPresentation(Mock(), Mock(), capture_key="key", flowmind_client=Mock())

        def timed_exchange(_request, *, deadline):
            self.assertLessEqual(deadline - current[0], 1.800001)
            current[0] = deadline
            return 300

        def timed_navigation(_tab, _url, *, timeout):
            self.assertLessEqual(timeout, 2500)
            current[0] += timeout / 1000
            raise presentation.PresentationPageUnavailable("slow navigation")

        obj._flowmind_client.open_flowmind.side_effect = timed_exchange
        with patch.object(presentation.time, "monotonic", side_effect=lambda: current[0]), patch.object(
            presentation.Presentation, "_load_page", side_effect=timed_navigation,
        ) as load:
            with self.assertRaisesRegex(presentation.PresentationError, "temporarily unavailable"):
                obj._load_page(Mock(), DASHBOARD)
        self.assertEqual(load.call_count, 2)
        self.assertLessEqual(current[0], 106)

    def test_flowmind_auth_is_never_used_on_another_origin(self):
        obj = presentation.SoarPresentation(Mock(), Mock(), capture_key="key", flowmind_client=Mock())
        url = "https://build.soar.inc.example/dashboard"
        with patch.object(presentation.Presentation, "_load_page", return_value=url):
            self.assertEqual(obj._load_page(Mock(), url), url)
        obj._flowmind_client.open_flowmind.assert_not_called()

    def test_flowmind_retries_unexpected_expiry_once_in_the_same_tab(self):
        obj = presentation.SoarPresentation(Mock(), Mock(), capture_key="key", flowmind_client=Mock())
        obj._flowmind_renew_at = 400
        obj._flowmind_client.open_flowmind.return_value = 300
        tab = object()
        with patch.object(presentation.time, "monotonic", return_value=100), patch.object(
            presentation.Presentation, "_load_page",
            side_effect=[presentation.PresentationSignInRequired("expired"), DASHBOARD],
        ) as load:
            self.assertEqual(obj._load_page(tab, DASHBOARD), DASHBOARD)
        self.assertEqual([step.args[:2] for step in load.call_args_list], [(tab, DASHBOARD)] * 2)
        obj._flowmind_client.open_flowmind.assert_called_once()

    def test_flowmind_retries_temporary_exchange_and_page_failures(self):
        obj = presentation.SoarPresentation(Mock(), Mock(), capture_key="key", flowmind_client=Mock())
        obj._flowmind_client.open_flowmind.side_effect = [service_auth.ServiceAuthUnavailable("HTTP 503"), 300]
        tab = object()
        with patch.object(presentation.time, "sleep"), patch.object(
            presentation.Presentation, "_load_page",
            side_effect=[presentation.PresentationPageUnavailable("HTTP 502"), DASHBOARD],
        ) as load:
            self.assertEqual(obj._load_page(tab, DASHBOARD), DASHBOARD)
        self.assertEqual(obj._flowmind_client.open_flowmind.call_count, 2)
        self.assertEqual([step.args[:2] for step in load.call_args_list], [(tab, DASHBOARD)] * 2)

    def test_transient_browser_navigation_failures_are_reported_as_unavailable(self):
        route = Mock()
        route.request.url = DASHBOARD
        route.fetch.side_effect = OSError("connection reset")
        errors = []
        with patch.dict(sys.modules, {
            "tools.browser_url_policy": hermes_module("tools.browser_url_policy", url_blocked=lambda _url: False),
        }), patch.object(shared_presentation, "_presentation_url", side_effect=lambda url: url):
            shared_presentation._page_route(route, navigation_errors=errors)
        route.abort.assert_called_once()
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], presentation.PresentationPageUnavailable)

    def test_intercepted_navigation_uses_remaining_time_including_redirects(self):
        routes = Mock()
        routes.request.url = DASHBOARD
        redirect = SimpleNamespace(status=302, headers={"location": "/dashboard/next"})
        current = [100.0]

        def fetch(**options):
            self.assertEqual(options["timeout"], 500)
            current[0] += 0.5
            return redirect

        routes.fetch.side_effect = fetch
        errors = []
        with patch.dict(sys.modules, {
            "tools.browser_url_policy": hermes_module("tools.browser_url_policy", url_blocked=lambda _url: False),
        }), patch.object(shared_presentation, "_presentation_url", side_effect=lambda url: url), patch.object(
            shared_presentation.time, "monotonic", side_effect=lambda: current[0],
        ):
            shared_presentation._page_route(routes, navigation_errors=errors, deadline=100.5)
        routes.fetch.assert_called_once()
        routes.abort.assert_called_once()
        self.assertIsInstance(errors[0], presentation.PresentationPageUnavailable)

    def test_service_mode_does_not_prompt_for_browser_sign_in(self):
        cases = (
            (service_auth.ServiceAuthUnavailable("HTTP 503"), None, 2, "temporarily unavailable"),
            (service_auth.ServiceAuthError("HTTP 403"), None, 1, "administrator attention"),
            (None, presentation.PresentationSignInRequired("login redirect"), 1, "couldn't establish"),
            (None, presentation.PresentationPageUnavailable("HTTP 503"), 1, "temporarily unavailable"),
        )
        for auth_error, page_error, requests, message in cases:
            with self.subTest(message=message):
                client = Mock()
                client.open_flowmind.side_effect = auth_error
                client.open_flowmind.return_value = 300
                obj = presentation.SoarPresentation(Mock(), Mock(), capture_key="key", flowmind_client=client)
                with patch.object(presentation.time, "sleep"), patch.object(
                    presentation.Presentation, "_load_page", side_effect=page_error,
                ):
                    with self.assertRaisesRegex(presentation.PresentationError, message) as failure:
                        obj._load_page(Mock(), DASHBOARD)
                self.assertNotIsInstance(failure.exception, presentation.PresentationSignInRequired)
                self.assertEqual(client.open_flowmind.call_count, requests)


if __name__ == "__main__":
    unittest.main()
