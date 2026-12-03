"""Soar call controls for the shared browser-tab presentation workflow."""

import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from plugins.google_meet.agent_turn import MeetAgentTurn
from plugins.google_meet.presentation import (
    Presentation, PresentationError, PresentationPageUnavailable, PresentationSignInRequired,
    _TAG_DASHBOARD, _is_flowmind_origin, _unique_visible,
)

from .service_auth import ServiceAuthError, ServiceAuthUnavailable, refresh_interval
from .session import ORIGIN


class SoarPresentation(Presentation):
    def __init__(self, *args, flowmind_client=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._flowmind_client = flowmind_client
        self._flowmind_renew_at = 0
        self._flowmind_retry_at = 0
        self._flowmind_refresh = None
        self._flowmind_executor = None
        self._flowmind_generation = 0
        self._recovery_picker = None

    def _renew_flowmind(self, deadline):
        started = time.monotonic()
        self._flowmind_generation += 1
        ttl = self._flowmind_client.open_flowmind(self.meet.context.request, deadline=deadline)
        self._flowmind_renew_at = started + refresh_interval(ttl)
        self._flowmind_retry_at = 0

    def _renew_flowmind_for_share(self, deadline):
        try:
            self._renew_flowmind(min(deadline, time.monotonic() + 1.8))
        except ServiceAuthUnavailable:
            self._renew_flowmind(min(deadline, time.monotonic() + 1.8))

    def _fetch_flowmind_cookies(self):
        from playwright.sync_api import sync_playwright

        started = time.monotonic()
        with sync_playwright() as pw:
            request = pw.request.new_context()
            try:
                ttl = self._flowmind_client.open_flowmind(request, deadline=started + 5)
                cookies = request.storage_state()["cookies"]
                cookies = [cookie for cookie in cookies if cookie["domain"].lstrip(".") == "build.soar.inc"]
                if not cookies:
                    raise ServiceAuthError("FlowMind did not issue a browser cookie for build.soar.inc.")
                return cookies, started + refresh_interval(ttl)
            finally:
                request.dispose()

    def _load_page(self, tab, url, *, timeout=15000):
        if not self._flowmind_client or not _is_flowmind_origin(url):
            return super()._load_page(tab, url, timeout=timeout)
        # Auth and every browser hop share one short budget on the caption thread.
        deadline = time.monotonic() + min(timeout / 1000, 6 if timeout >= 15000 else 2)
        try:
            renewed = time.monotonic() >= self._flowmind_renew_at
            if renewed:
                self._renew_flowmind_for_share(deadline)
            retried_load = False
            while True:
                try:
                    self.navigation_deadline = min(deadline, time.monotonic() + 2.5)
                    budget_ms = int((self.navigation_deadline - time.monotonic()) * 1000)
                    if budget_ms <= 0:
                        raise PresentationPageUnavailable("The navigation budget expired.")
                    return super()._load_page(tab, url, timeout=budget_ms)
                except PresentationSignInRequired:
                    if renewed:
                        raise
                    self._renew_flowmind_for_share(deadline)
                    renewed = True
                except PresentationPageUnavailable:
                    if retried_load:
                        raise
                    retried_load = True
        except (ServiceAuthUnavailable, PresentationPageUnavailable) as exc:
            print(f"FlowMind presentation temporarily unavailable. {exc}", file=sys.stderr, flush=True)
            raise PresentationError("FlowMind is temporarily unavailable. Try sharing again shortly.") from None
        except ServiceAuthError as exc:
            print(f"FlowMind presentation service access failed. {exc}", file=sys.stderr, flush=True)
            raise PresentationError("Dev's FlowMind service access needs administrator attention.") from None
        except PresentationSignInRequired:
            raise PresentationError("Dev couldn't establish its FlowMind session. Try sharing again shortly.") from None
        finally:
            self.navigation_deadline = None

    def poll(self):
        super().poll()
        now = time.monotonic()
        if self._flowmind_refresh is not None:
            generation, future = self._flowmind_refresh
            if not future.done():
                return
            self._flowmind_refresh = None
            if generation == self._flowmind_generation and self.phase == "presenting" and self.url and _is_flowmind_origin(self.url):
                try:
                    cookies, renew_at = future.result()
                    self.meet.context.add_cookies(cookies)
                    self._flowmind_renew_at = renew_at
                except Exception as exc:
                    self._flowmind_retry_at = now + 10
                    print(f"FlowMind browser session renewal delayed ({type(exc).__name__}).", file=sys.stderr, flush=True)
        if (self._flowmind_client and self.phase == "presenting" and self.url
                and _is_flowmind_origin(self.url) and now >= max(self._flowmind_renew_at, self._flowmind_retry_at)):
            if self._flowmind_executor is None:
                self._flowmind_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="soar-flowmind-auth")
            self._flowmind_refresh = self._flowmind_generation, self._flowmind_executor.submit(self._fetch_flowmind_cookies)

    def close(self):
        if self._flowmind_executor is not None:
            self._flowmind_executor.shutdown(wait=False, cancel_futures=True)
        super().close()

    def _tag_page(self, tab) -> None:
        tab.evaluate(_TAG_DASHBOARD, {"key": self.capture_key, "origin": ORIGIN})

    def start(self, url, title, picker=None):
        super().start(url, title, picker=picker)
        self._recovery_picker = picker

    def recovery_share(self):
        # The phase becomes presenting only after Chrome confirms capture.
        if self.phase == "presenting" and self.tab is not None and self.url and self._recovery_picker:
            return self.url, self.title, self._recovery_picker
        return None

    def restore_share(self, target, still_in_original_call):
        from hermes_cli.config import load_config_readonly
        from hermes_cli.tools_config import _get_platform_tools
        from hermes_constants import get_hermes_home
        from plugins.google_meet.presentation import _presentation_url
        from plugins.google_meet.voice_tools import uses_computer_use_picker

        if (not uses_computer_use_picker(Path(get_hermes_home()))
                or "computer_use" not in _get_platform_tools(load_config_readonly(), "cli")):
            raise PresentationError("Dev couldn't resume sharing because computer use is unavailable.")
        url, title, previous_picker = target

        def picker(window, still_selecting, *, dismiss_only=False):
            if not still_in_original_call():
                raise PresentationError("Dev couldn't verify the original Soar Meet call for sharing.")
            # This callback keeps the stock driver from the verified share. The window
            # and lease checks are supplied by the new browser's presentation.
            return previous_picker(window, still_selecting, dismiss_only=dismiss_only)

        def report(result):
            if not result.cancelled() and result.result().get("ok"):
                self.state.set(share_resumed_at=time.time())
                print("Soar Meet resumed the previously active share.", file=sys.stderr, flush=True)

        future = Future()
        future.add_done_callback(report)
        self.pending = future
        try:
            self.start(_presentation_url(url), title, picker=picker)
            self._recovery_picker = previous_picker
        except Exception:
            future.cancel()
            self.pending = None
            raise

    def _open_share_menu(self, *, native: bool) -> None:
        from tools.bot_desktop import lease

        admitted = lease.assert_agent_may_act()
        if not _unique_visible(self.meet.get_by_role("button", name="Leave call", exact=True)):
            raise PresentationError("Dev is no longer in the Soar Meet call.")
        control = _unique_visible(self.meet.get_by_role("button", name="Share screen", exact=True))
        if control is None or not control.is_enabled():
            raise PresentationError("Couldn't find an available Share screen button in Soar Meet.")
        if lease.assert_agent_may_act().epoch != admitted.epoch:
            raise PresentationError("Bot Screen control changed before opening the share menu.")
        if self._capture("arm") != "armed":
            raise PresentationError("Couldn't arm tab capture for this Soar Meet call.")
        self.picker_maybe_stale = native
        control.click(timeout=4_000)

    def stop(self) -> dict:
        from tools.bot_desktop import lease

        if self.tab is None and self.pending is None:
            return {"ok": True, "state": "idle"}
        try:
            lease.assert_agent_may_act()
        except lease.HumanHasControl:
            return {"ok": False, "error": "Bot Screen is under human control."}
        try:
            control = _unique_visible(self.meet.get_by_role("button", name="Stop sharing screen", exact=True))
            if control is not None:
                control.click(timeout=2_000)
        finally:
            self._close_tab()
            self._complete({"ok": False, "error": "The presentation request was cancelled."})
        return {"ok": True, "state": "stopped"}


class SoarAgentTurn(MeetAgentTurn):
    def _agent_options(self, model, runtime, tools, instructions) -> dict:
        options = super()._agent_options(model, runtime, tools, instructions)
        options["ephemeral_system_prompt"] = options["ephemeral_system_prompt"].replace(
            "current Google Meet", "current Soar Meet",
        )
        return options
