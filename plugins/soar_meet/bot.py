"""Headless Soar Meet participant. Soar owns admission and caption access."""

import argparse
import contextlib
import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from playwright.sync_api import Error as PlaywrightError

from hermes_cli.browser_runtime import chromium_executable
from plugins.google_meet.audio_bridge import AudioBridge
from plugins.google_meet.meet_bot import _BotState, _STATUS_FIELDS, _start_realtime_speaker, _teardown_realtime
from plugins.google_meet.wake_caption import CaptionWake
from utils import atomic_json_write

from .invite_listener import ApiRefused, active_call, valid_call_id
from .service_auth import ServiceAuth, ServiceAuthError, ServiceAuthUnavailable, chromium_env, refresh_interval
from .session import ORIGIN, identity, meeting_url, read_json, workspace

_FIRST_PARTICIPANT_WAIT_S = 10 * 60
_CALL_CONTROL_GRACE_S = 5
_CALL_PRESENCE_POLL_S = 2
_REJOIN_DELAYS = (2, 5)
_SHARE_RESTORE_WINDOW_S = 15


# Soar's auto-PiP action moves the call to a floating window without captions.
# Keep the bot's call inline while Chrome focuses the tab it is about to share.
_KEEP_CAPTIONS_INLINE = r"""
(config) => {
    if (window !== window.top || location.origin !== config.origin
        || location.pathname.replace(/\/$/, '') !== config.path) return;
    const media = navigator.mediaSession;
    if (!media || typeof media.setActionHandler !== 'function') return;
    const setActionHandler = media.setActionHandler.bind(media);
    media.setActionHandler = (action, handler) => {
        if (action === 'enterpictureinpicture' && handler) {
            window.__hermesSoarAutoPipBlocked += 1;
            return;
        }
        return setActionHandler(action, handler);
    };
    window.__hermesSoarAutoPipBlocked = 0;
}
"""


# Match the original English caption rows from CaptionStrip. Translated rows are
# wrapped in divs. React retains the original paragraph as it revises a caption.
_CAPTIONS = """
() => {
    if (!window.__hermesSoarRows) window.__hermesSoarRows = { next: 0, seen: new WeakMap() };
    const state = window.__hermesSoarRows;
    const log = document.querySelector('section[aria-label="Live captions"] [role="log"]');
    const autoPipBlocked = window.__hermesSoarAutoPipBlocked ?? null;
    if (!log) return { open: false, entries: [], autoPipBlocked };
    const entries = [];
    for (const row of log.querySelectorAll(':scope > p[lang]')) {
        const parts = row.querySelectorAll(':scope > bdi');
        if (parts.length !== 2 || row.getAttribute('aria-hidden') === 'true') continue;
        const speaker = parts[0].textContent.trim();
        const text = parts[1].textContent.trim();
        if (!speaker || !text) continue;
        const previous = state.seen.get(row);
        if (previous && previous.speaker === speaker && previous.text === text) continue;
        const sameSpeaker = previous && previous.speaker === speaker;
        const number = sameSpeaker ? previous.row : ++state.next;
        state.seen.set(row, { row: number, speaker, text });
        entries.push({ row: number, speaker, text, previous: sameSpeaker ? previous.text : '' });
    }
    return { open: true, entries, autoPipBlocked };
}
"""


class _SoarState(_BotState):
    signed_in_as = None
    call_id = None
    rejoining = False
    rejoined_at = None
    rejoin_attempts = 0
    recovery_share = None
    share_resumed_at = None
    first_participant_deadline = None
    had_company = False

    def _flush(self):
        data = {key: getattr(self, attr) if attr else None for key, attr, _ in _STATUS_FIELDS}
        data.update(signedInAs=self.signed_in_as, callId=self.call_id, rejoining=self.rejoining,
                    rejoinAttempts=self.rejoin_attempts, rejoinedAt=self.rejoined_at,
                    shareResumedAt=self.share_resumed_at,
                    transcriptPath=str(self.transcript_path), pid=os.getpid())
        atomic_json_write(self.status_path, data, mode=0o600)


def _button(page, label):
    return page.get_by_role("button", name=label, exact=True).first


def _click_if_visible(page, label):
    button = _button(page, label)
    if button.is_visible():
        button.click(timeout=3_000)
        return True
    return False


def _get_comms(page, path, *, timeout=5_000):
    response = page.request.get(f"{ORIGIN}/api/comms/v1/{path}", timeout=timeout, max_redirects=0)
    try:
        if not response.ok:
            raise ApiRefused(response.status)
        return response.json()
    finally:
        response.dispose()


def _ring_answer(page, conversations, target):
    name = (target.get("name") or "").strip()
    if not name:
        return None
    label = f"# {name}" if target.get("type") == "channel" else name
    # The toast exposes its conversation label, not its ID. Leave ambiguous
    # notices alone; the link or the banner can still join the right call.
    matching = [
        item for item in conversations
        if (f"# {(item.get('name') or '').strip()}" if item.get("type") == "channel"
            else (item.get("name") or "").strip()) == label
    ]
    if len(matching) != 1:
        return None
    body = page.get_by_text(f"Calling in \u2068{label}\u2069", exact=True)
    return page.get_by_role("status").filter(has=body).get_by_role(
        "button", name="Answer", exact=True,
    ).first


def _wait_for_call(page, url, state, stop, *, until=None, start_call=False, expected_call=None, participant_id=None):
    target_url = urlsplit(url)
    conversation_id = target_url.path.rsplit("/", 1)[-1]
    conversations = _get_comms(page, "conversations")
    if not isinstance(conversations, list):
        raise ValueError("Soar Meet did not return the conversation list.")
    target = next((item for item in conversations if item.get("id") == conversation_id), None)
    if target is None:
        raise ValueError("The signed-in Soar account is not a member of this conversation.")

    answer = _ring_answer(page, conversations, target)
    join = page.get_by_text("A call is in progress", exact=True).locator(
        "xpath=../..",
    ).get_by_role("button", name="Join", exact=True).first
    rejoining = bool(expected_call and state.rejoining)
    join_timeout = 45 if expected_call is not None or until is None else 300
    if expected_call is not None:
        # Leave time for the invite listener to retry within the original invite window.
        join_timeout = 15
    join_seconds = join_timeout if until is None else min(join_timeout, max(0, until - time.time()))
    deadline = time.monotonic() + join_seconds
    next_check = 0.0
    next_media_check = 0.0
    attempted = False
    started_at = None
    while not stop["stop"] and time.monotonic() < deadline:
        current_url = urlsplit(page.url)
        if current_url.netloc != target_url.netloc or current_url.path != target_url.path:
            raise ValueError("Soar Meet did not open the requested conversation.")
        if _button(page, "Leave call").is_visible():
            if expected_call is None:
                state.set(in_call=True, joined_at=time.time())
                return True, started_at
            if time.monotonic() >= next_media_check:
                presence, call_id = _call_connection(page, conversation_id, expected_call, participant_id)
                next_media_check = time.monotonic() + 0.5
                if presence == "connected" and call_id == expected_call:
                    state.set(in_call=True, joined_at=time.time())
                    return True, started_at
                if presence in ("call_ended", "call_replaced"):
                    if rejoining:
                        state.set(leave_reason="call_ended")
                    else:
                        state.set(error="The invited Soar Meet call is no longer active.")
                    return False, None
            page.wait_for_timeout(250)
            continue
        if not attempted and not current_url.query and time.monotonic() >= next_check:
            # The app strips join=1 after it checks for an active call.
            # Read fresh state before opening or confirming the start prompt.
            active = _get_comms(page, "calls/active").get("calls")
            if not isinstance(active, list):
                raise ValueError("Soar Meet did not return the active call list.")
            next_check = time.monotonic() + 1
            if _button(page, "Leave call").is_visible():
                continue
            if expected_call and not any(
                call.get("conversationId") == conversation_id and call.get("callId") == expected_call
                for call in active if isinstance(call, dict)
            ):
                if rejoining:
                    state.set(leave_reason="call_ended")
                else:
                    state.set(error="The invited Soar Meet call is no longer active.")
                return False, None
            if any(call.get("conversationId") == conversation_id for call in active):
                for control in (answer, join):
                    if control is not None and control.is_visible() and control.is_enabled():
                        control.click(timeout=3_000)
                        attempted = True
                        break
            elif expected_call is None and (until is None or start_call):
                if _click_if_visible(page, "Call now"):
                    attempted = True
                    started_at = time.monotonic()
                else:
                    _click_if_visible(page, "Call")
        page.wait_for_timeout(250)
    if until is not None and time.time() >= until:
        state.set(leave_reason="scheduled_end")
    elif not stop["stop"]:
        if rejoining:
            if active_call(page.request, conversation_id, expected_call):
                raise _RejoinTimedOut
            state.set(leave_reason="call_ended")
        else:
            state.set(error="Could not connect to a call in the requested Soar Meet conversation.")
    return False, None


def _active_call(page, conversation_id):
    result = _get_comms(page, "calls/active", timeout=2_000)
    calls = result.get("calls") if isinstance(result, dict) else None
    if not isinstance(calls, list):
        raise ValueError("Soar Meet did not return the active call list.")
    return next((call for call in calls if isinstance(call, dict)
                 and call.get("conversationId") == conversation_id), None)


def _call_occupancy(page, conversation_id):
    try:
        call = _active_call(page, conversation_id)
    except (ApiRefused, PlaywrightError, ValueError):
        return None, None
    return (call.get("callId"), call.get("participants")) if call else (None, None)


def _call_connection(page, conversation_id, expected_call_id, participant_id):
    """Check Dev's membership in the same call against the live media roster."""
    try:
        call = _active_call(page, conversation_id)
        if call is None:
            return "call_ended", expected_call_id
        call_id = call.get("callId")
        if not isinstance(call_id, str) or not call_id:
            return "unverified", expected_call_id
        if expected_call_id is not None and call_id != expected_call_id:
            return "call_replaced", expected_call_id
        path = f"conversations/{quote(conversation_id, safe='')}/calls/{quote(call_id, safe='')}/participants"
        roster = _get_comms(page, path, timeout=2_000)
    except (ApiRefused, PlaywrightError, ValueError):
        return "unverified", expected_call_id
    if not isinstance(roster, dict) or roster.get("callId") != call_id:
        return "unverified", expected_call_id
    participants = roster.get("participants")
    # An empty roster can also mean that the media server couldn't enumerate it.
    if not isinstance(participants, list) or not participants or not all(isinstance(p, str) for p in participants):
        return "unverified", expected_call_id
    return ("connected" if participant_id in participants else "participant_absent"), call_id


def _log_call_presence(event, state, **details):
    record = {"event": event, "presentation": getattr(state, "presentation_state", None), **details}
    print("SOAR_MEET_CALL_PRESENCE " + json.dumps(record), file=sys.stderr, flush=True)


def _drain(page, state, realtime, wake, stop, *, conversation_id, participant_id, wake_session=None, until=None,
           first_participant_deadline=None, presentation=None, on_prompt=None, queue_ready=None,
           renew_session=None):
    listener = None
    if wake:
        listener = CaptionWake(
            wake, state.out_dir, wake_name="Dev", wake_session=wake_session,
            on_prompt=on_prompt, on_reply_queued=queue_ready.set if queue_ready is not None else None,
            can_queue_reply=lambda: state.in_call and not stop["stop"],
        )
    state.set(wake_enabled=listener is not None, wake_session_id=wake_session)
    control_missing_since = None
    next_presence_check = 0.0
    previous_presence = None
    absent_checks = 0
    next_toggle = 0.0
    next_occupancy_check = 0.0
    current_call_id = state.call_id
    had_company = state.had_company
    alone_since = None
    primed = False
    previous_caption_surface = None
    restore_deadline = time.monotonic() + _SHARE_RESTORE_WINDOW_S
    next_restore_check = 0.0
    while not stop["stop"] and not page.is_closed():
        if until is not None and time.time() >= until:
            state.set(leave_reason="scheduled_end")
            return
        if renew_session is not None:
            renew_session()
        now = time.monotonic()
        if _button(page, "Leave call").is_visible():
            if control_missing_since is not None:
                _log_call_presence("leave_control_visible", state, call_id=current_call_id,
                                   hidden_seconds=round(now - control_missing_since, 2))
                control_missing_since = previous_presence = None
                absent_checks = 0
            if now >= next_occupancy_check:
                call_id, participants = _call_occupancy(page, conversation_id)
                checked_at = time.monotonic()
                next_occupancy_check = checked_at + 5
                if current_call_id and call_id and call_id != current_call_id:
                    state.set(leave_reason="call_ended")
                    return
                if call_id:
                    current_call_id = call_id
                known_count = bool(call_id) and type(participants) is int and participants >= 1
                if known_count and participants > 1:
                    had_company = True
                    first_participant_deadline = None
                    state.had_company = True
                    state.first_participant_deadline = None
                elif (known_count and participants == 1 and first_participant_deadline is not None
                      and checked_at >= first_participant_deadline):
                    state.set(leave_reason="no_participants_timeout")
                    return
                # Only begin the timer after another participant has been present.
                # Missing occupancy or a reconnect resets the grace period.
                if had_company and known_count and participants == 1:
                    if alone_since is None:
                        alone_since = checked_at
                    elif checked_at - alone_since >= 15:
                        state.set(leave_reason="all_participants_left")
                        return
                else:
                    alone_since = None
        else:
            alone_since = None
            if control_missing_since is None:
                control_missing_since = now
                next_presence_check = now + _CALL_CONTROL_GRACE_S
                _log_call_presence("leave_control_hidden", state, call_id=current_call_id)
            if now >= next_presence_check:
                presence, call_id = _call_connection(page, conversation_id, current_call_id, participant_id)
                next_presence_check = time.monotonic() + _CALL_PRESENCE_POLL_S
                if current_call_id is None and call_id is not None:
                    current_call_id = call_id
                if presence in ("connected", "unverified"):
                    absent_checks = 0
                else:
                    absent_checks += 1
                if presence != previous_presence or absent_checks:
                    _log_call_presence("roster_check", state, call_id=current_call_id, result=presence,
                                       consecutive_absent=absent_checks)
                previous_presence = presence
                if absent_checks >= 2:
                    _log_call_presence("disconnect_confirmed", state, call_id=current_call_id, result=presence)
                    state.set(leave_reason="call_ended")
                    return
        batch = page.evaluate(_CAPTIONS)
        caption_surface = (batch["open"], getattr(state, "presentation_state", None), batch.get("autoPipBlocked"))
        if caption_surface != previous_caption_surface:
            print("SOAR_MEET_CAPTIONS " + json.dumps({
                "event": "caption_surface", "open": caption_surface[0],
                "presentation": caption_surface[1], "auto_pip_registrations_blocked": caption_surface[2],
            }), file=sys.stderr, flush=True)
            previous_caption_surface = caption_surface
        if not batch["open"]:
            if state.captioning:
                state.set(captioning=False)
            primed = False
            if now >= next_toggle:
                next_toggle = now + 2
                if _click_if_visible(page, "Show captions"):
                    state.set(captions_enabled_attempted=True)
        else:
            if not state.captioning:
                state.set(captioning=True)
            entries = batch["entries"] if primed else ()
            if entries and caption_surface[1] in ("presenting", "verifying-presentation"):
                print("SOAR_MEET_CAPTIONS " + json.dumps({
                    "event": "captions_received", "presentation": caption_surface[1], "count": len(entries),
                }), file=sys.stderr, flush=True)
            for entry in entries:
                state.record_caption(entry["speaker"], " ".join(entry["text"].split()))
                if listener:
                    listener.observe(entry, time.monotonic())
            primed = True
        if listener and batch["open"] and listener.poll(state, time.monotonic()):
            stop["stop"] = True
            state.set(leave_reason="voice_requested")
            return
        session = realtime.get("session")
        if session:
            pump = realtime.get("pcm_pump")
            if not pump or pump.poll() is not None:
                state.set(error="PulseAudio playback stopped. Check paplay and the Google Meet audio patches.",
                          realtime_ready=False)
                return
            if session.audio_bytes_out != state.audio_bytes_out:
                state.set(audio_bytes_out=session.audio_bytes_out, last_audio_out_at=session.last_audio_out_at)
        if presentation is not None:
            if state.recovery_share and now >= next_restore_check:
                next_restore_check = now + 1
                if now >= restore_deadline:
                    state.recovery_share = None
                    state.set(presentation_error="Dev couldn't verify its connection to restore sharing.")
                else:
                    _restore_active_share(page, presentation, state, stop, conversation_id, participant_id, until)
            presentation.poll()
        next_iteration = now + 0.25
        if listener and batch["open"]:
            settle_deadline = listener.next_settle_deadline()
            if settle_deadline is not None:
                next_iteration = min(next_iteration, settle_deadline)
        page.wait_for_timeout(max(1, (next_iteration - time.monotonic()) * 1000))


def _close_browser(resource):
    with contextlib.suppress(PlaywrightError):
        resource.close()


def _voice_share_context(playwright, url, saved, stack):
    from plugins.google_meet.chrome_profile import meet_chrome_profile
    from plugins.google_meet.presentation import capture_browser_config

    profile = stack.enter_context(meet_chrome_profile())
    context = playwright.chromium.launch_persistent_context(
        profile, channel="chromium", executable_path=chromium_executable(), headless=False,
        env=chromium_env(),
        args=["--mute-audio", "--start-maximized"], ignore_default_args=["--disable-infobars"],
        locale="en-US", no_viewport=True, service_workers="block",
    )
    stack.callback(_close_browser, context)
    # Preserve the shared browser's site logins. Only seed the saved Soar host cookies.
    if saved is not None:
        try:
            current = identity(context)
        except ValueError:
            current = {}
        if current.get("id") != saved["user"]["id"]:
            host = urlsplit(ORIGIN).hostname
            cookies = [cookie for cookie in saved["storage_state"].get("cookies", [])
                       if cookie.get("domain") == host]
            if cookies:
                context.add_cookies(cookies)
    key, guard = capture_browser_config(url, native_picker=True)
    context.add_init_script(guard)
    caption_layout = {"origin": ORIGIN, "path": urlsplit(url).path.rstrip("/")}
    context.add_init_script(f"({_KEEP_CAPTIONS_INLINE})({json.dumps(caption_layout)})")
    page = context.pages[0] if context.pages else context.new_page()
    return context, page, key


def _pin_invited_call(page, conversation, expected_call):
    base = f"{ORIGIN}/api/comms/v1/conversations/{conversation}/calls"

    def attach_existing(route):
        if route.request.method != "POST":
            route.continue_()
            return
        try:
            call = active_call(page.request, conversation, expected_call)
        except (PlaywrightError, ValueError, RuntimeError):
            route.fulfill(status=503, json={"error": "call_unavailable"})
            return
        # The UI uses the same POST to start or answer. An invitation must
        # never create a replacement call after the invitee has hung up.
        if call is None:
            route.fulfill(status=404, json={"error": "call_ended"})
        else:
            route.fulfill(json=call)

    def pin_join_token(route):
        expected_path = f"/api/comms/v1/conversations/{conversation}/calls/{expected_call}/join-token"
        if urlsplit(route.request.url).path != expected_path:
            route.fulfill(status=404, json={"error": "call_replaced"})
        else:
            route.continue_()

    page.route(re.compile(rf"^{re.escape(base)}(?:\?.*)?$"), attach_existing)
    page.route(re.compile(rf"^{re.escape(base)}/[^/]+/join-token(?:\?.*)?$"), pin_join_token)


def _comms_renewal(request, client, expected, started, ttl):
    renew_at = started + refresh_interval(ttl)

    def renew():
        nonlocal renew_at
        started = time.monotonic()
        if started < renew_at:
            return
        try:
            user, ttl = client.open_comms(request)
        except ServiceAuthError as exc:
            print(f"Soar Meet browser session renewal delayed. {exc}", file=sys.stderr, flush=True)
            renew_at = started + 10
            return
        if user["id"] != expected["id"]:
            raise ServiceAuthError("The configured Soar Meet participant changed during this call.")
        renew_at = started + refresh_interval(ttl)

    return renew


class _BrowserClosed(RuntimeError):
    pass


class _RejoinTimedOut(RuntimeError):
    pass


@contextlib.contextmanager
def _watch_browser_close(page, state, stop):
    def recoverable():
        return state.call_id and state.joined_at is not None and not state.leave_reason and not stop["stop"]

    try:
        yield
    except PlaywrightError as exc:
        if recoverable() and (type(exc).__name__ == "TargetClosedError" or page.is_closed()):
            raise _BrowserClosed from exc
        raise
    if recoverable() and page.is_closed():
        raise _BrowserClosed


def _joined_call_id(response, conversation_id):
    """Remember the actual successful join-token request, including for calendar starts."""
    url = urlsplit(response.url)
    prefix = f"/api/comms/v1/conversations/{conversation_id}/calls/"
    if (f"{url.scheme}://{url.netloc}" != ORIGIN or response.request.method != "POST"
            or not response.ok or not url.path.startswith(prefix) or not url.path.endswith("/join-token")):
        return None
    value = url.path[len(prefix):-len("/join-token")]
    return value if valid_call_id(value) else None


def _restore_active_share(page, presentation, state, stop, conversation_id, participant_id, until):
    saved = state.recovery_share
    if saved is None:
        return
    original_id, target = saved
    if original_id != state.call_id or presentation.phase != "idle":
        state.recovery_share = None
        return

    def can_restore():
        return not stop["stop"] and (until is None or time.time() < until) and not page.is_closed()

    def confirmed():
        return can_restore() and _call_connection(page, conversation_id, original_id, participant_id) == (
            "connected", original_id,
        )

    try:
        if not can_restore():
            return
        status, member_call_id = _call_connection(page, conversation_id, original_id, participant_id)
        if status in ("call_ended", "call_replaced"):
            state.recovery_share = None
        elif status == "connected" and member_call_id == original_id:
            state.recovery_share = None
            presentation.restore_share(target, confirmed)
    except PlaywrightError:
        if page.is_closed():
            raise
        state.set(presentation_error="Dev couldn't restore the previous screen share.")
    except Exception as exc:
        from plugins.google_meet.presentation import PresentationError

        message = str(exc) if isinstance(exc, PresentationError) else "Dev couldn't restore the previous screen share."
        state.set(presentation_error=message)
        print(f"Soar Meet share restore failed ({type(exc).__name__}).", file=sys.stderr, flush=True)


@contextlib.contextmanager
def _remember_share_if_browser_closes(page, presentation, state, stop):
    closed = False
    try:
        yield
    except PlaywrightError as exc:
        closed = type(exc).__name__ == "TargetClosedError"
        raise
    finally:
        if (presentation is not None and state.call_id and not state.leave_reason and not stop["stop"]
                and (closed or page.is_closed())):
            if share := presentation.recovery_share():
                state.recovery_share = (state.call_id, share)


def _connect_browser(playwright, args, url, rt, state, stop):
    service = ServiceAuth.load()
    saved = None if service.comms else read_json(workspace() / "auth.json")
    voice_share = getattr(args, "voice_share", False)
    chromium_args = ["--mute-audio", "--use-fake-ui-for-media-stream"]
    if args.mode == "transcribe":
        chromium_args.append("--use-fake-device-for-media-stream")
    with contextlib.ExitStack() as stack:
        capture_key = None
        if voice_share:
            context, page, capture_key = _voice_share_context(playwright, url, saved, stack)
        else:
            browser = playwright.chromium.launch(
                channel="chromium", executable_path=chromium_executable(), headless=not args.headed,
                args=chromium_args, env=chromium_env(),
            )
            stack.callback(_close_browser, browser)
            context = browser.new_context(
                storage_state=None if saved is None else saved["storage_state"],
                locale="en-US", viewport={"width": 1440, "height": 900},
            )
        context.grant_permissions(["microphone"], origin=ORIGIN)
        renew_session = None
        if service.comms:
            started = time.monotonic()
            expected, ttl = service.comms.open_comms(context.request)
            renew_session = _comms_renewal(context.request, service.comms, expected, started, ttl)
        else:
            expected = saved["user"]
        user = identity(context)
        if user["id"] != expected["id"]:
            raise ValueError("The Soar Meet browser did not establish the configured participant session.")
        state.set(signed_in_as=user["name"])
        if not voice_share:
            page = context.new_page()
        conversation_id = urlsplit(url).path.rsplit("/", 1)[-1]
        expected_call = getattr(args, "expected_call_id", None)
        stack.enter_context(_watch_browser_close(page, state, stop))
        joined_id = None

        def remember_join(response):
            nonlocal joined_id
            if call_id := _joined_call_id(response, conversation_id):
                joined_id = call_id

        page.on("response", remember_join)
        if getattr(state, "rejoining", False) and not active_call(context.request, conversation_id, expected_call):
            state.set(leave_reason="call_ended")
            return
        if expected_call:
            _pin_invited_call(page, conversation_id, expected_call)
        if stop["stop"]:
            return
        page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        state.set(join_attempted_at=time.time())
        connected, started_at = _wait_for_call(page, url, state, stop, until=args.until, start_call=args.start_call,
                                               expected_call=expected_call, participant_id=user["id"])
        if not connected:
            return
        call_id = expected_call or joined_id
        if call_id is None:
            presence, candidate = _call_connection(page, conversation_id, None, user["id"])
            if presence == "connected" and valid_call_id(candidate):
                call_id = candidate
        if state.rejoining:
            state.set(call_id=call_id, rejoining=False, rejoined_at=time.time())
            print("Soar Meet rejoined the original call.", file=sys.stderr, flush=True)
        else:
            state.set(call_id=call_id)
        if args.until is not None and started_at is not None:
            state.first_participant_deadline = started_at + _FIRST_PARTICIPANT_WAIT_S
        presentation = agent_turn = queue_ready = None
        try:
            _click_if_visible(page, "Turn camera off")
            if args.mode == "realtime":
                _click_if_visible(page, "Unmute microphone")
                _button(page, "Mute microphone").wait_for(state="visible", timeout=10_000)
                state.set(mic_state="unmuted")
                queue_ready = threading.Event()
                _start_realtime_speaker(rt, _realtime_config(state.out_dir), rt.get("audio_stop", stop), state,
                                        queue_ready=queue_ready)
                if not state.realtime_ready:
                    return
                if voice_share:
                    from .presentation import SoarAgentTurn, SoarPresentation

                    presentation = SoarPresentation(page, state, capture_key=capture_key, native_picker=True,
                                                    flowmind_client=service.flowmind)
                    agent_turn = SoarAgentTurn(presentation, args.wake_session)
                    state.set(presentation_state="idle")
                    threading.Thread(target=agent_turn.warm_up, name="soar-meet-warm-up", daemon=True).start()
            else:
                _click_if_visible(page, "Mute microphone")
                state.set(mic_state="muted")
            with _remember_share_if_browser_closes(page, presentation, state, stop):
                _drain(page, state, rt, user["name"] if args.wake else None, stop,
                       conversation_id=conversation_id, participant_id=user["id"],
                       wake_session=args.wake_session, until=args.until,
                       first_participant_deadline=state.first_participant_deadline,
                       presentation=presentation, on_prompt=agent_turn, queue_ready=queue_ready,
                       renew_session=renew_session)
        finally:
            if presentation is not None:
                with contextlib.suppress(Exception):
                    presentation.close()
            if agent_turn is not None:
                with contextlib.suppress(Exception):
                    agent_turn.close()
            with contextlib.suppress(Exception):
                _click_if_visible(page, "Leave call")


def _realtime_config(out_dir):
    return SimpleNamespace(
        out_dir=out_dir, realtime_api_key=os.environ["HERMES_MEET_REALTIME_KEY"],
        realtime_model=os.environ.get("HERMES_MEET_REALTIME_MODEL") or "gpt-realtime",
        realtime_voice=os.environ.get("HERMES_MEET_REALTIME_VOICE") or "alloy",
        realtime_instructions=os.environ.get("HERMES_MEET_REALTIME_INSTRUCTIONS", ""),
    )


def _run_browser(playwright, args, url, state, stop):
    for attempt in range(len(_REJOIN_DELAYS) + 1):
        if stop["stop"] or (args.until is not None and time.time() >= args.until):
            if not stop["stop"]:
                state.set(leave_reason="scheduled_end")
            return
        rt = {"audio_stop": {"stop": False}}
        try:
            if args.mode == "realtime":
                rt["bridge"] = AudioBridge(name_prefix=f"hermes_soar_{os.getpid()}")
                rt["bridge_info"] = rt["bridge"].setup()
                os.environ["PULSE_SOURCE"] = rt["bridge_info"]["device_name"]
                state.set(realtime=True, realtime_device=rt["bridge_info"]["device_name"])
            _connect_browser(playwright, args, url, rt, state, stop)
            return
        except (_BrowserClosed, _RejoinTimedOut, ApiRefused, ServiceAuthUnavailable, PlaywrightError) as exc:
            if not isinstance(exc, _BrowserClosed) and not state.rejoining:
                raise
            if isinstance(exc, ApiRefused) and exc.status not in (408, 429) and not 500 <= exc.status < 600:
                raise
            if stop["stop"]:
                return
            if attempt >= len(_REJOIN_DELAYS):
                state.set(error="Dev couldn't reconnect to the original Soar Meet call.")
                return
            state.set(in_call=False, captioning=False, realtime_ready=False, error=None,
                      presentation_state="idle", presentation_tab=None, rejoining=True,
                      rejoin_attempts=attempt + 1)
            if isinstance(exc, _RejoinTimedOut):
                reason = "The rejoin timed out"
            elif isinstance(exc, (ApiRefused, ServiceAuthUnavailable)):
                reason = "Soar Meet temporarily unavailable"
            else:
                reason = "The browser connection closed"
        finally:
            rt["audio_stop"]["stop"] = True
            _teardown_realtime(rt)
        args = SimpleNamespace(**{**vars(args), "expected_call_id": state.call_id, "start_call": False})
        print(f"Soar Meet: {reason}. Rejoining the original call.", file=sys.stderr, flush=True)
        deadline = time.monotonic() + _REJOIN_DELAYS[attempt]
        while not stop["stop"] and (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(0.25, remaining))


def main():
    from playwright.sync_api import sync_playwright

    parser = argparse.ArgumentParser()
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("url")
    parser.add_argument("mode", choices=("transcribe", "realtime"))
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--wake", action="store_true")
    parser.add_argument("--voice-share", action="store_true")
    parser.add_argument("--wake-session")
    parser.add_argument("--until", type=int)
    parser.add_argument("--start-call", action="store_true")
    parser.add_argument("--expected-call-id")
    args = parser.parse_args()
    if args.voice_share and (args.mode != "realtime" or not args.wake):
        parser.error("--voice-share requires realtime and --wake")
    if args.expected_call_id is not None and (not valid_call_id(args.expected_call_id) or args.start_call):
        parser.error("An invite must target one existing call.")
    url = meeting_url(args.url)
    state = _SoarState(args.out_dir, args.out_dir.name, url)
    stop = {"stop": False}
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.update(stop=True))
    try:
        with sync_playwright() as playwright:
            _run_browser(playwright, args, url, state, stop)
    except Exception as exc:
        state.set(error=f"{type(exc).__name__}: {exc}")
    finally:
        reason = state.leave_reason or ("requested" if stop["stop"] else "error" if state.error else "call_ended")
        stop["stop"] = True
        state.set(in_call=False, captioning=False, realtime_ready=False, rejoining=False, exited=True,
                  leave_reason=reason)
    return int(bool(state.error))


if __name__ == "__main__":
    raise SystemExit(main())
