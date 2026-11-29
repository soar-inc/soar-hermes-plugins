"""Soar call controls for the shared browser-tab presentation workflow."""

from plugins.google_meet.agent_turn import MeetAgentTurn
from plugins.google_meet.presentation import Presentation, PresentationError, _TAG_DASHBOARD, _unique_visible

from .session import ORIGIN


class SoarPresentation(Presentation):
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
