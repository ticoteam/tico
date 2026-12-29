"""Helpers that other tests share, moved out of test_goal_manager.py so they import no test file."""

from backend.tests.helpers.onboarding import ASSISTANT_AGENT, ASSISTANT_CARD, AGENT_OPS_CARD


BASE = [(ASSISTANT_CARD, ASSISTANT_AGENT), (AGENT_OPS_CARD, "")]
