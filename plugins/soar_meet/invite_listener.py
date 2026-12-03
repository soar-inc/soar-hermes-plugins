"""Listen for live Soar Comms calls explicitly addressed to the Dev account."""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from hermes_constants import get_hermes_home
from utils import atomic_json_write

from .service_auth import ServiceAuth, ServiceAuthError, chromium_env, refresh_interval
from .session import ORIGIN, read_json, request_identity, workspace

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_MAX_AGE = 45
_WAIT = 10
_RETRY_INVITE_S = 3
_AVAILABILITY_INTERVAL_S = 8


def _invite_path():
    return workspace() / "invite-auth.json"


def valid_call_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _socket_endpoint(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "wss" or not parsed.hostname or parsed.username or parsed.password
        or parsed.port not in (None, 443) or parsed.path != "/ws" or parsed.fragment
    ):
        raise ValueError("Invalid Soar Meet WebSocket endpoint.")
    return f"wss://{parsed.netloc}/ws"


def _auth_state(request):
    host = urlsplit(ORIGIN).hostname
    return {"cookies": [cookie for cookie in request.storage_state()["cookies"]
                        if cookie["domain"] == host], "origins": []}


def invite_auth():
    """Create an independent web session so token rotation cannot race a live call."""
    from playwright.sync_api import sync_playwright
    from hermes_cli.browser_runtime import chromium_executable

    expected = read_json(workspace() / "auth.json").get("user", {})
    if not expected.get("id") or expected.get("name") != "Dev Agent":
        raise ValueError("Save the Dev Agent sign-in with soar-meet auth first.")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chromium", executable_path=chromium_executable(), headless=False, env=chromium_env(),
        )
        try:
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            page.goto(ORIGIN, wait_until="domcontentloaded", timeout=30_000)
            print("Sign in as Dev Agent in Chromium, then press Enter here.", file=sys.stderr)
            input()
            user = request_identity(context.request)
            if user != expected:
                raise ValueError("Sign in with the same Dev Agent account as the meeting browser.")

            def is_comms_socket(socket):
                try:
                    return bool(_socket_endpoint(socket.url) and parse_qs(urlsplit(socket.url).query).get("ticket"))
                except ValueError:
                    return False

            with page.expect_websocket(predicate=is_comms_socket, timeout=25_000) as opened:
                page.goto(f"{ORIGIN}/chat", wait_until="domcontentloaded", timeout=25_000)
            api_json(context.request, "calls/active")
            endpoint = _socket_endpoint(opened.value.url)
            workspace().mkdir(parents=True, mode=0o700, exist_ok=True)
            atomic_json_write(_invite_path(), {"user": user, "ws": endpoint,
                                               "storage_state": _auth_state(context.request)}, mode=0o600)
        finally:
            browser.close()
    return {"ok": True, "signedInAs": user["name"], "listenerAuthSaved": True}


class ApiRefused(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Soar Comms HTTP {status}.")


def api_json(request, path, *, post=False):
    action = request.post if post else request.get
    response = action(f"{ORIGIN}/api/comms/v1/{path}", timeout=8_000, max_redirects=0)
    try:
        if not response.ok:
            raise ApiRefused(response.status)
        return response.json()
    finally:
        response.dispose()


def active_call(request, conversation, call_id):
    body = api_json(request, "calls/active")
    calls = body.get("calls") if isinstance(body, dict) else None
    if not isinstance(calls, list):
        raise ValueError("Soar Comms did not return an active call list.")
    return next((call for call in calls if isinstance(call, dict)
                 and call.get("conversationId") == conversation and call.get("callId") == call_id), None)


def direct_invite(frame, user_id, now):
    if not isinstance(frame, dict) or frame.get("event") != "domain-event":
        return None
    data = frame.get("data")
    if not isinstance(data, dict) or data.get("type") not in ("comms.call.invited", "comms.call.started"):
        return None
    actor, conversation = data.get("actor"), data.get("conversationId")
    payload = data.get("payload")
    if not isinstance(payload, dict) or not isinstance(actor, str) or not actor or actor == user_id:
        return None
    names_field = "namedInvitees" if data["type"] == "comms.call.started" else "invitees"
    call_id, invitees = payload.get("callId"), payload.get(names_field)
    if not all(isinstance(value, str) and _ID.fullmatch(value) for value in (conversation, call_id)):
        return None
    if not isinstance(invitees, list) or user_id not in invitees:
        return None
    try:
        sent_at = datetime.fromisoformat(data["occurredAt"].replace("Z", "+00:00"))
        if sent_at.utcoffset() is None:
            return None
        age = now - sent_at.timestamp()
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
    return (conversation, call_id, sent_at.timestamp()) if -5 <= age <= _MAX_AGE else None


def _hermes(*args, timeout=20):
    result = subprocess.run(
        [str(Path.home() / ".local/bin/hermes"), "-p", "long-horizon", *args],
        text=True, capture_output=True, timeout=timeout,
    )
    return json.loads(result.stdout)


def _idle(status):
    return not status.get("alive") and (
        status.get("ok") or status.get("reason") == "no active meeting"
        or status.get("error") == "No Soar Meet run found."
    )


def _invite_availability():
    statuses = []
    for plugin in ("soar-meet", "meet"):
        try:
            status = _hermes(plugin, "status", timeout=2)
        except (OSError, subprocess.SubprocessError, ValueError):
            return "unknown"
        if not isinstance(status, dict):
            return "unknown"
        if status.get("alive") is True:
            return "busy"
        statuses.append(status)
    return "ready" if all(map(_idle, statuses)) else "unknown"


def _report_availability(request):
    response = request.post(f"{ORIGIN}/api/comms/v1/calls/dev-invite-heartbeat",
                            data={"status": _invite_availability()}, timeout=1_500, max_redirects=0)
    try:
        if not response.ok:
            raise ApiRefused(response.status)
    finally:
        response.dispose()


def _offer_join(request, user_id, conversation, call_id, sent_at, *, acknowledge=False):
    # Use the calendar watcher's lock through status checks and process launch.
    watcher = Path(get_hermes_home()) / "calendar-watcher"
    watcher.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (watcher / "watch.lock").open("a") as lock:
        deadline = time.monotonic() + 4
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.2)
        if time.time() - sent_at > _MAX_AGE or not active_call(request, conversation, call_id):
            return True
        roster = api_json(request, f"conversations/{conversation}/calls/{call_id}/participants")
        members = roster.get("participants") if isinstance(roster, dict) and roster.get("callId") == call_id else None
        if not isinstance(members, list) or not members:
            return False
        if user_id in members:
            if not acknowledge:
                return True
            response = request.post(f"{ORIGIN}/api/comms/v1/calls/dev-invites/ack",
                                    data={"conversationId": conversation, "callId": call_id},
                                    timeout=3_000, max_redirects=0)
            try:
                body = response.json() if response.ok else None
                return isinstance(body, dict) and body.get("admitted") is True
            finally:
                response.dispose()
        if not all(_idle(_hermes(plugin, "status", timeout=2)) for plugin in ("meet", "soar-meet")):
            return False
        if time.time() - sent_at > _MAX_AGE:
            return True
        result = _hermes("soar-meet", "join", f"{ORIGIN}/chat/{conversation}", "--mode", "realtime",
                         "--wake", "--voice-share", "--expected-call-id", call_id)
        if result.get("ok"):
            print(f"Direct invite join launched (PID {result.get('pid')}).", flush=True)
        return False


def _offer_unseen(request, user_id, invite, seen, now, *, acknowledge=False):
    if invite is None:
        return True
    seen.intersection_update(item for item in tuple(seen) if now - item[2] <= _MAX_AGE)
    # The live event and its ledger row can be stamped a few milliseconds apart.
    if any(item[:2] == invite[:2] and abs(item[2] - invite[2]) < 1 for item in seen):
        return True
    handled = _offer_join(request, user_id, *invite, acknowledge=acknowledge)
    if handled:
        seen.add(invite)
    return handled


def _reconcile_invites(request, user_id, seen):
    body = api_json(request, "calls/dev-invites")
    invites = body.get("invites") if isinstance(body, dict) else None
    if not isinstance(invites, list):
        raise ValueError("Soar Comms did not return pending invites.")
    retry = False
    for entry in invites:
        if not isinstance(entry, dict):
            continue
        conversation, call_id = entry.get("conversationId"), entry.get("callId")
        if not (valid_call_id(conversation) and valid_call_id(call_id)):
            continue
        try:
            invited_at = datetime.fromisoformat(entry["invitedAt"].replace("Z", "+00:00"))
            if invited_at.utcoffset() is None:
                continue
            sent_at = invited_at.timestamp()
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            continue
        now = time.time()
        if -5 <= now - sent_at <= _MAX_AGE:
            handled = _offer_unseen(request, user_id, (conversation, call_id, sent_at), seen, now, acknowledge=True)
            retry = retry or not handled
    return retry


def _listen(request, user, socket_url, seen, listen_for=240, recover_invites=False, report_availability=False):
    from playwright.sync_api import Error as PlaywrightError
    from websockets.sync.client import connect

    ticket = api_json(request, "auth/ws-ticket", post=True).get("ticket")
    if not isinstance(ticket, str) or not ticket:
        raise ValueError("Soar Comms did not issue a WebSocket ticket.")
    with connect(f"{socket_url}?{urlencode({'ticket': ticket})}", origin=ORIGIN,
                 open_timeout=8, close_timeout=2, max_size=2**20) as socket:
        hello = json.loads(socket.recv(timeout=10))
        if hello.get("event") != "connected" or hello.get("data", {}).get("userId") != user["id"]:
            raise ValueError("Soar Comms WebSocket identity could not be verified.")
        print("Connected as Dev Agent. Listening for direct Soar Meet invites.", flush=True)
        # Periodically reconnect to obtain a new short-lived ticket and refresh the web session.
        until = time.monotonic() + listen_for
        # Subscribe first to cover the race between the snapshot and live delivery.
        reconcile_at = time.monotonic() if recover_invites else None
        pending_live = set()
        heartbeat_at = time.monotonic() if report_availability else None
        reported_replay_failure = False
        reported_heartbeat_failure = False
        while (remaining := until - time.monotonic()) > 0:
            if reconcile_at is not None and time.monotonic() >= reconcile_at:
                try:
                    if recover_invites:
                        retry = _reconcile_invites(request, user["id"], seen)
                    else:
                        now = time.time()
                        for invite in tuple(pending_live):
                            if now - invite[2] > _MAX_AGE or _offer_unseen(request, user["id"], invite, seen, now):
                                pending_live.discard(invite)
                        retry = bool(pending_live)
                except (OSError, subprocess.SubprocessError, ApiRefused, PlaywrightError, ValueError) as exc:
                    if not reported_replay_failure:
                        print(f"Invite catch-up unavailable ({type(exc).__name__}), still listening live.", flush=True)
                        reported_replay_failure = True
                    reconcile_at = time.monotonic() + _WAIT
                else:
                    reconcile_at = time.monotonic() + _RETRY_INVITE_S if retry else None
            if heartbeat_at is not None and time.monotonic() >= heartbeat_at:
                try:
                    _report_availability(request)
                except (ApiRefused, PlaywrightError) as exc:
                    if not reported_heartbeat_failure:
                        print(f"Invite status report unavailable ({type(exc).__name__}).", flush=True)
                        reported_heartbeat_failure = True
                heartbeat_at = time.monotonic() + _AVAILABILITY_INTERVAL_S
            timeout = min(10, until - time.monotonic())
            if reconcile_at is not None:
                timeout = min(timeout, reconcile_at - time.monotonic())
            if heartbeat_at is not None:
                timeout = min(timeout, heartbeat_at - time.monotonic())
            if timeout <= 0:
                continue
            try:
                frame = json.loads(socket.recv(timeout=timeout))
            except (TimeoutError, ValueError):
                continue
            now = time.time()
            invite = direct_invite(frame, user["id"], now)
            try:
                handled = _offer_unseen(request, user["id"], invite, seen, now, acknowledge=recover_invites)
            except (OSError, subprocess.SubprocessError, ApiRefused, PlaywrightError, ValueError):
                handled = False
            if not handled and invite is not None:
                if not recover_invites:
                    pending_live.add(invite)
                if reconcile_at is None:
                    reconcile_at = time.monotonic() + _RETRY_INVITE_S


def _listen_service(playwright, service, seen):
    if not service.ws_url:
        raise ServiceAuthError("Configure SOAR_MEET_COMMS_WS_URL for unattended invite listening.")
    request = playwright.request.new_context()
    try:
        started = time.monotonic()
        user, ttl = service.comms.open_comms(request)
        if request_identity(request) != user:
            raise ServiceAuthError("The invite listener did not establish Dev's Comms session.")
        remaining = refresh_interval(ttl) - (time.monotonic() - started)
        if remaining <= 0:
            raise ServiceAuthError("The invite listener's Comms session lifetime is too short.")
        _listen(request, user, service.ws_url, seen, listen_for=min(240, remaining),
                recover_invites=True, report_availability=True)
    finally:
        request.dispose()


def _listen_legacy(playwright, path, seen):
    modified = path.stat().st_mtime_ns
    saved = read_json(path)
    request = playwright.request.new_context(storage_state=saved["storage_state"])
    try:
        user = request_identity(request)
        if user != saved["user"] or user["name"] != "Dev Agent":
            raise ValueError("Invite listener sign-in is not Dev Agent.")
        if read_json(workspace() / "auth.json").get("user") != user:
            raise ValueError("Meeting sign-in and invite-listener sign-in do not match.")
        _listen(request, user, _socket_endpoint(saved["ws"]), seen)
    finally:
        try:
            state = _auth_state(request)
            if state["cookies"] and state != saved["storage_state"] and path.stat().st_mtime_ns == modified:
                atomic_json_write(path, {**saved, "storage_state": state}, mode=0o600)
        finally:
            request.dispose()


def listen():
    from playwright.sync_api import sync_playwright

    if Path(get_hermes_home()).name != "long-horizon":
        raise ValueError("Run the direct invite listener with the long-horizon profile.")
    reported = None
    seen = set()
    with sync_playwright() as playwright:
        while True:
            message = None
            try:
                service = ServiceAuth.load()
                path = _invite_path()
                if service.comms:
                    _listen_service(playwright, service, seen)
                elif path.exists():
                    _listen_legacy(playwright, path, seen)
                else:
                    message = "Waiting for the Dev Agent listener sign-in (soar-meet invite-auth)."
            except (ApiRefused, ServiceAuthError) as exc:
                message = f"Invite listener paused. {exc}"
            except Exception as exc:
                message = f"Invite listener reconnecting ({type(exc).__name__})."
            if message is not None and message != reported:
                print(message, flush=True)
            reported = message
            if message is not None:
                time.sleep(_WAIT)
