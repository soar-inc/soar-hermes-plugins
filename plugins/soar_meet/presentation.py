"""Soar call controls for the shared browser-tab presentation workflow."""

import sys
import time

from plugins.google_meet.agent_turn import MeetAgentTurn
from plugins.google_meet.presentation import (
    Presentation, PresentationError, PresentationSignInRequired, _TAG_DASHBOARD, _is_flowmind_origin, _unique_visible,
)

from .service_auth import ServiceAuthError, refresh_interval
from .session import ORIGIN


class SoarPresentation(Presentation):
    def __init__(self, *args, flowmind_client=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._flowmind_client = flowmind_client
        self._flowmind_renew_at = 0
        self._flowmind_retry_at = 0

    def _renew_flowmind(self):
        started = time.monotonic()
        ttl = self._flowmind_client.open_flowmind(self.meet.context.request)
        self._flowmind_renew_at = started + refresh_interval(ttl)
        self._flowmind_retry_at = 0

    def _load_page(self, tab, url, *, timeout=15000):
        if not self._flowmind_client or not _is_flowmind_origin(url):
            return super()._load_page(tab, url, timeout=timeout)
        try:
            renewed = time.monotonic() >= self._flowmind_renew_at
            if renewed:
                self._renew_flowmind()
            try:
                return super()._load_page(tab, url, timeout=timeout)
            except PresentationSignInRequired:
                if renewed:
                    raise
                self._renew_flowmind()
                return super()._load_page(tab, url, timeout=timeout)
        except ServiceAuthError as exc:
            raise PresentationSignInRequired(str(exc)) from None

    def poll(self):
        super().poll()
        now = time.monotonic()
        if (self._flowmind_client and self.phase == "presenting" and self.url
                and _is_flowmind_origin(self.url) and now >= max(self._flowmind_renew_at, self._flowmind_retry_at)):
            try:
                self._renew_flowmind()
            except ServiceAuthError as exc:
                self._flowmind_retry_at = now + 10
                print(f"FlowMind browser session renewal delayed. {exc}", file=sys.stderr, flush=True)

    def _tag_page(self, tab) -> None:
        tab.evaluate(_TAG_DASHBOARD, {"key": self.capture_key, "origin": ORIGIN})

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
