#!/usr/bin/env python3
"""models.py: newest models first, refusals remembered for a week, new releases reported."""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import models as m  # noqa: E402

AGY = """Fetching available models...
gemini-4-neon-high\tGemini 4 Neon (High)
gemini-4-neon-low\tGemini 4 Neon (Low)
gemini-4-carbon-medium\tGemini 4 Carbon (Medium)
gemini-4-xenon-medium\tGemini 4 Xenon (Medium)
gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)
gemini-pro-orchestrator-neon\tOrchestrator (Neon)
claude-opus-5-5-low\tClaude Opus 5.5 (Low)
"""
DAY = 86400


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = m.STATE, m.codex_list, m.agy_list
        m.STATE = f"{self.tmp}/models.json"
        self.codex = ["gpt-7-sol", "gpt-6.2-sol", "gpt-5.6-luna"]
        m.codex_list = lambda account: list(self.codex)
        m.agy_list = lambda: m.agy_ids(AGY)

    def tearDown(self):
        m.STATE, m.codex_list, m.agy_list = self.saved
        shutil.rmtree(self.tmp)


class Ranking(Base):
    def test_agy_newest_generation_then_measured_order_then_new_names(self):
        self.assertEqual(m.agy_ids(AGY), ["gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-xenon"])
        self.assertEqual(m.agy_ids(AGY + "gemini-5-argon-low\tGemini 5 Argon\n")[0], "gemini-5-argon")
        self.assertEqual(m.agy_ids("Error: Please sign in"), [])

    def test_claude_uses_aliases_that_track_releases(self):
        self.assertEqual(m.candidates("claude:personal"), ["sonnet"])
        self.assertEqual(m.candidates("claude:work"), ["haiku"])

    def test_codex_follows_the_accounts_priority(self):
        self.assertEqual(m.candidates("codex:work", 1000), ["gpt-7-sol", "gpt-6.2-sol"])

    def test_no_list_means_no_opinion(self):
        m.codex_list = lambda account: None
        self.assertEqual(m.candidates("codex:work"), [])


class Memory(Base):
    def test_refusal_skipped_for_a_week_then_retried(self):
        m.record("codex:work", "gpt-7-sol", "denied", 1000)
        m.record("codex:work", "gpt-6.2-sol", "denied", 1000)
        self.assertEqual(m.candidates("codex:work", 1000 + DAY), ["gpt-5.6-luna"])
        self.assertEqual(m.candidates("codex:work", 1000 + 8 * DAY), ["gpt-7-sol", "gpt-6.2-sol"])

    def test_last_good_model_stays_as_fallback(self):
        m.record("codex:work", "gpt-5.6-luna", "ok", 1000)
        self.assertEqual(m.candidates("codex:work", 1000), ["gpt-7-sol", "gpt-5.6-luna"])
        m.record("codex:work", "gpt-7-sol", "denied", 1000)
        m.record("codex:work", "gpt-7-sol", "ok", 2000)  # access granted later: no longer skipped
        self.assertEqual(m.candidates("codex:work", 2000)[0], "gpt-7-sol")

    def test_lists_are_cached(self):
        calls = []
        m.codex_list = lambda account: calls.append(account) or list(self.codex)
        m.candidates("codex:work", 1000)
        m.candidates("codex:work", 1000 + 3600)
        self.assertEqual(calls, ["work"])
        m.candidates("codex:work", 1000 + m.LIST_TTL + 1)
        self.assertEqual(calls, ["work", "work"])

    def test_new_releases_reported_for_a_week_not_on_first_sight(self):
        m.candidates("codex:work", 1000)
        self.assertEqual(m.fresh_news(1000), {})
        self.codex = ["gpt-7.1-sol"] + self.codex
        m.candidates("codex:work", 1000 + m.LIST_TTL + 1)
        self.assertEqual(m.fresh_news(1000 + DAY), {"codex:work": ["gpt-7.1-sol"]})
        self.assertEqual(m.fresh_news(1000 + 9 * DAY), {})

    def test_corrupt_state_is_ignored(self):
        with open(m.STATE, "w") as f:
            f.write("[")
        self.assertEqual(m.candidates("codex:work", 1000), ["gpt-7-sol", "gpt-6.2-sol"])


if __name__ == "__main__":
    unittest.main()
