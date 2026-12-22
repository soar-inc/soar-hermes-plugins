"""The Hermes internals this plugin relies on, checked in Hermes's own source at the pinned commit.

Skipped unless ``HERMES_AGENT_SRC`` names a hermes-agent checkout (or an export) at the pinned commit
``2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19``. Run it before installing on a Hermes update:

    HERMES_AGENT_SRC=/path/to/hermes-agent python3 -m unittest plugins.soar_ai_notify.tests.test_contract
"""
from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

SRC = os.environ.get("HERMES_AGENT_SRC", "").strip()


def read(rel: str) -> str:
    return (Path(SRC) / rel).read_text(encoding="utf-8")


@unittest.skipUnless(SRC and Path(SRC).is_dir(), "HERMES_AGENT_SRC not set")
class TestHermesContract(unittest.TestCase):
    def test_post_llm_call_kwargs(self):
        src = read("agent/turn_finalizer.py")
        call = re.search(r'_invoke_hook_safely\(\s*"post_llm_call",(.*?)\n\s*\)', src, re.S)
        self.assertIsNotNone(call)
        for kw in ("session_id=agent.session_id", "turn_id=turn_id", "conversation_history=list(messages)",
                   "platform=platform"):
            self.assertIn(kw, call.group(1))

    def test_not_fired_for_stopped_turns_or_detached_forks(self):
        src = read("agent/turn_finalizer.py")
        self.assertRegex(src, r"if final_response and not interrupted:\s*\n\s*final_response, _response_transformed,"
                              r" _pre_transform_response = _apply_output_hooks\(")
        self.assertIn('if not getattr(agent, "_persist_disabled", False):', src)
        # The turn is persisted (rows get their ids) before the output hooks run.
        self.assertLess(src.index('_guarded_cleanup("persist_session", _persist_step'),
                        src.index("_apply_output_hooks(\n            agent, final_response"))

    def test_side_questions_run_as_detached_forks_or_one_shot(self):
        self.assertIn("_persist_disabled = review_agent.suppress_status_output = True",
                      read("agent/background_review.py"))
        oneshot = read("agent/oneshot.py")
        self.assertNotIn("run_conversation", oneshot)

    def test_background_sessions_have_bg_ids(self):
        self.assertIn('re.compile(r"^bg_(?:\\d{6}_)?[0-9a-f]{6}$")', read("hermes_state_ids.py"))
        self.assertIn("session_id=task_id", read("gateway/run_background.py"))

    def test_turn_agent_binding_and_subagent_depth(self):
        self.assertIn("def get_active_subagent_parent", read("agent/subagent_lifecycle.py"))
        self.assertIn("with bind_subagent_parent(self)", read("agent/turn_facade.py"))
        self.assertIn("child._delegate_depth, child._delegate_role = child_depth", read("tools/delegate_tool.py"))

    def test_profile_home_helpers_and_row_id(self):
        consts = read("hermes_constants.py")
        self.assertIn("def get_hermes_home()", consts)
        self.assertIn("def profile_name_for_home(", consts)
        self.assertIn('"_row_id"', read("agent/message_metadata.py"))


if __name__ == "__main__":
    unittest.main()
