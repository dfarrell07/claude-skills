#!/usr/bin/env python3
"""models.py: newest models first, refusals remembered for a week, new releases reported."""
import json
import subprocess
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
for _k in [k for k in os.environ if k.startswith("DELEGATE_LIMIT")]:  # the tests see the defaults, not this machine's settings
    del os.environ[_k]
os.environ["DELEGATE_LIMITS_FILE"] = os.devnull
import models as m  # noqa: E402

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")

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
T = 10 * DAY  # a clock well past the epoch


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = m.STATE, m.codex_list, m.agy_list, m.budget.machine_profile
        m.STATE = f"{self.tmp}/models.json"
        self.codex = ["gpt-7-sol", "gpt-6.2-sol", "gpt-5.6-luna"]
        m.codex_list = lambda account: list(self.codex)
        m.agy_list = lambda: m.agy_ids(AGY)
        m.budget.machine_profile = lambda: "personal"

    def tearDown(self):
        m.STATE, m.codex_list, m.agy_list, m.budget.machine_profile = self.saved
        shutil.rmtree(self.tmp)


class Ranking(Base):
    def test_agy_measured_variants_first_newest_generation_first(self):
        self.assertEqual(m.agy_ids(AGY), ["gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-xenon"])
        self.assertEqual(m.agy_ids(AGY + "gemini-5-neon-low\tGemini 5 Neon\n")[0], "gemini-5-neon")
        # A new generation's unmeasured cheap tier never displaces the measured best.
        self.assertEqual(m.agy_ids(AGY + "gemini-4.1-flash-low\tFlash\n"),
                         ["gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4.1-flash", "gemini-4-xenon"])
        self.assertEqual(m.agy_ids("Error: Please sign in"), [])

    def test_claude_uses_aliases_that_track_releases(self):
        self.assertEqual(m.candidates("claude:personal", (), T), ["sonnet"])
        self.assertEqual(m.candidates("claude:work", (), T), ["sonnet", "haiku"])

    def test_agy_claude_takes_the_newest_opus_first(self):
        text = ("gemini-4-neon-high\tGemini 4 Neon (High)\nclaude-sonnet-5-5-low\tx\nclaude-opus-5-5-low\tx\n"
                "claude-opus-5-5-high\tx\nclaude-opus-6-medium\tx\nclaude-haiku-5-5\tx\n")
        self.assertEqual(m.agy_claude_ids(text), ["claude-opus-6", "claude-opus-5-5", "claude-sonnet-5-5",
                                                   "claude-haiku-5-5"])
        self.assertEqual(m.agy_claude_ids("gemini-4-neon-high\tx\n"), [])

    def test_codex_follows_the_accounts_priority(self):
        self.assertEqual(m.candidates("codex:work", (), T), ["gpt-7-sol", "gpt-6.2-sol"])

    def test_codex_puts_the_providers_most_capable_model_first(self):
        def entries(*pairs):
            return [{"slug": s, "description": d} for s, d in pairs]
        live = entries(("gpt-6.2-sol", "Fast, go-to model for coding and everyday work."),
                       ("gpt-6.2-astra", "Our most capable model for complex coding and professional work."),
                       ("gpt-6.1-sol", "Previous generation model for coding and everyday work."),
                       ("gpt-6-astra", "Previous generation model for complex coding and professional work."))
        self.assertEqual(m.codex_rank(live), ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-astra"])
        # The label moves to a new flagship, whatever its tier is called.
        moved = entries(("gpt-7-nova", "Our most capable model yet."), ("gpt-6.2-astra", "Previous flagship."))
        self.assertEqual(m.codex_rank(moved + live[:1])[0], "gpt-7-nova")
        # No descriptions: provider order, with the preferred tier first.
        self.assertEqual(m.codex_rank(entries(("gpt-new", ""), ("gpt-mid", None), ("gpt-5.6-luna", ""))),
                         ["gpt-new", "gpt-mid", "gpt-5.6-luna"])
        self.assertEqual(m.codex_rank(entries(("gpt-6.2-sol", ""), ("gpt-6.2-astra", ""))), ["gpt-6.2-astra", "gpt-6.2-sol"])
        # An older generation's preferred tier never jumps a newer model.
        self.assertEqual(m.codex_rank(entries(("gpt-7-nova", ""), ("gpt-6.2-astra", "")))[0], "gpt-7-nova")
        # "Most capable small model" is not the flagship.
        small = entries(("gpt-6.2-mini", "Our most capable small model."),
                        ("gpt-6.2-astra", "Our most capable model for complex work."))
        self.assertEqual(m.codex_rank(small), ["gpt-6.2-astra", "gpt-6.2-mini"])

    def test_fallbacks_follow_the_list_minus_retired_models(self):
        self.assertEqual(m.candidates("codex:work", ["gpt-5.6-luna", "gpt-4-old"], T),
                         ["gpt-7-sol", "gpt-6.2-sol", "gpt-5.6-luna", "gpt-4-old"])  # the last one always stays
        self.assertEqual(m.candidates("agy:personal", ["gemini-3.8-flash", "gemini-4-hydrogen"], T),
                         ["gemini-4-neon", "gemini-4-hydrogen"])

    def test_no_list_means_the_fallbacks(self):
        m.codex_list = lambda account: None
        self.assertEqual(m.candidates("codex:work", ["a", "b"], T), ["a", "b"])

    def test_another_persons_account_gets_nothing_for_a_scheduled_call(self):
        calls = []
        m.codex_list = lambda account: calls.append(account) or list(self.codex)
        with mock.patch.dict(os.environ, {"DELEGATE_SCHEDULED": "1"}):
            self.assertEqual(m.candidates("codex:personal2", ["gpt-6-luna"], T), [])
            self.assertEqual(m.tier_chain("codex:personal2", "balanced", ["gpt-6-luna"], T), [])
            self.assertEqual(m.candidates("agy:personal2", ["gemini-4-neon"], T), [])
            self.assertIsNone(m.listed("codex", "personal2", T), "the listing boundary refuses it too")
            self.assertEqual(m.tier_models("codex:personal2", T), {})
        self.assertEqual(calls, [])
        self.assertTrue(m.candidates("codex:personal2", ["gpt-6-luna"], T), "an ordinary call still gets models")

    def test_the_machines_profile_does_not_decide_which_models_another_persons_account_gets(self):
        """Runs start there on any machine that has its home (budget.available), so the profile must not hide its models."""
        got = {}
        for profile in ("personal", "work"):
            m.budget.machine_profile = lambda: profile
            got[profile] = [m.candidates(t, [], T) for t in ("agy:personal2", "codex:personal2")]
        self.assertTrue(all(got["work"]), got)
        self.assertEqual(got["work"], got["personal"])

    def test_a_failed_listing_never_replaces_a_fresh_one(self):
        m.candidates("codex:work", (), T)  # listed and stored
        with m.updating() as s:
            s["lists"]["codex:work"]["at"] = T  # as if a parallel run had just listed it
        m.codex_list = lambda account: None
        self.assertEqual(m.listed("codex", "work", T + m.LIST_TTL - 1), self.codex)


    def test_a_list_cached_under_an_older_ranking_is_listed_again(self):
        with m.updating() as s:  # what a machine holds from before the flagship ranking: sol first, no rank
            s["lists"] = {"codex:work": {"at": T, "models": ["gpt-6.2-sol", "gpt-6.2-astra"]}}
        m.codex_list = lambda account: m.codex_rank([
            {"slug": "gpt-6.2-sol", "description": "Fast, go-to model."},
            {"slug": "gpt-6.2-astra", "description": "Our most capable model."}])
        self.assertEqual(m.candidates("codex:work", (), T + 60), ["gpt-6.2-astra", "gpt-6.2-sol"])
        self.assertEqual(m.load()["lists"]["codex:work"]["rank"], m.RANK)


class Memory(Base):
    def test_refusal_skipped_for_a_week_then_retried(self):
        m.record("codex:work", "gpt-7-sol", "denied", T)
        m.record("codex:work", "gpt-6.2-sol", "denied", T)
        self.assertEqual(m.candidates("codex:work", ["gpt-6.2-sol", "gpt-5.6-luna"], T + DAY), ["gpt-5.6-luna"])
        self.assertEqual(m.candidates("codex:work", (), T + 8 * DAY), ["gpt-7-sol", "gpt-6.2-sol"])

    def test_a_refused_last_fallback_is_still_tried(self):
        for model in self.codex:
            m.record("codex:work", model, "denied", T)
        self.assertEqual(m.candidates("codex:work", ["gpt-5.6-luna"], T + DAY), ["gpt-5.6-luna"])

    def test_last_good_model_stays_as_fallback(self):
        m.record("codex:work", "gpt-5.6-luna", "ok", T)
        self.assertEqual(m.candidates("codex:work", (), T), ["gpt-7-sol", "gpt-6.2-sol", "gpt-5.6-luna"])
        m.record("codex:work", "gpt-7-sol", "denied", T)
        m.record("codex:work", "gpt-7-sol", "ok", T + 1)  # access granted later: no longer skipped
        self.assertEqual(m.candidates("codex:work", (), T + 1)[0], "gpt-7-sol")

    def test_lists_are_cached_and_failures_briefly(self):
        calls = []
        m.codex_list = lambda account: calls.append(account) or list(self.codex)
        m.candidates("codex:work", (), T)
        m.candidates("codex:work", (), T + 3600)
        self.assertEqual(len(calls), 1)
        m.candidates("codex:work", (), T + m.LIST_TTL + 1)
        self.assertEqual(len(calls), 2)
        m.codex_list = lambda account: calls.append(account) or None
        m.candidates("codex:personal", (), T)
        m.candidates("codex:personal", (), T + 60)
        self.assertEqual(len(calls), 3)
        m.candidates("codex:personal", (), T + m.FAIL_TTL + 1)
        self.assertEqual(len(calls), 4)

    def test_new_releases_reported_for_a_week_not_on_first_sight(self):
        m.candidates("codex:work", (), T)
        self.assertEqual(m.fresh_news(T), {})
        self.codex = ["gpt-7.1-sol"] + self.codex
        m.candidates("codex:work", (), T + m.LIST_TTL + 1)
        self.assertEqual(m.fresh_news(T + DAY), {"codex:work": ["gpt-7.1-sol"]})
        self.assertEqual(m.fresh_news(T + 9 * DAY), {})

    def test_records_from_parallel_runs_are_all_kept(self):
        with m.updating() as s:
            m_state_before = dict(s)
        m.record("codex:work", "gpt-7-sol", "denied", T)
        m.record("agy:personal", "gemini-4-neon", "ok", T)
        s = m.load()
        self.assertEqual(m_state_before, {})
        self.assertIn("gpt-7-sol", s["denied"]["codex:work"])
        self.assertEqual(s["good"]["agy:personal"], "gemini-4-neon")

    def test_corrupt_state_is_ignored(self):
        with open(m.STATE, "w") as f:
            f.write("[")
        self.assertEqual(m.candidates("codex:work", (), T), ["gpt-7-sol", "gpt-6.2-sol"])


TODAY_CODEX_WORK = ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra",
                    "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5"]
TODAY_CODEX_PERSONAL = ["gpt-6-luna", "gpt-5.6-luna"]
AGY_CLAUDE_TEXT = "claude-opus-5-5-low\tx\nclaude-opus-5-5-high\tx\nclaude-sonnet-5-5-low\tx\n"


class Kinds(Base):
    """What each kind of run gets on each target, from the live lists."""

    def setUp(self):
        super().setUp()
        self.lists = {"work": list(TODAY_CODEX_WORK), "personal": list(TODAY_CODEX_PERSONAL),
                      "personal2": list(TODAY_CODEX_WORK)}
        m.codex_list = lambda account: list(self.lists[account])
        self.saved_claude_list = m.agy_claude_list
        m.agy_claude_list = lambda: m.agy_claude_ids(AGY_CLAUDE_TEXT)

    def tearDown(self):
        m.agy_claude_list = self.saved_claude_list
        super().tearDown()

    def models(self, target, kind, now=T):
        return m.tier_chain(target, m.KINDS[kind][0], (), now)

    def test_the_kinds_name_a_tier_and_an_effort(self):
        self.assertEqual({k: v[:2] for k, v in m.KINDS.items()},
                         {"lookup": ("cheap", "low"), "review": ("balanced", "medium"), "audit": ("top", "high")})

    def test_the_matrix_of_todays_lists(self):
        want = {
            "claude:personal": ("haiku", "sonnet", "opus"),
            "claude:work": ("haiku", "sonnet", "opus"),
            "codex:work": ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.3-astra"),
            "codex:personal": ("gpt-6-luna", "gpt-6-luna", "gpt-6-luna"),  # a free account never takes the top
            "agy:personal": ("gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-neon"),
            "agy-claude:personal": ("claude-sonnet-5-5", "claude-sonnet-5-5", "claude-opus-5-5"),
            "claude:personal2": ("haiku", "sonnet", "sonnet"),  # shared: balanced at most
            "codex:personal2": ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.2-sol"),  # shared: balanced at most
        }
        for target, models in want.items():
            self.assertEqual([self.models(target, k)[0] for k in ("lookup", "review", "audit")], list(models), target)
        self.assertEqual(dict(m.matrix(["codex:work"], T))["codex:work"],
                         {"lookup": ("gpt-6-luna", "low"), "review": ("gpt-6.2-sol", "medium"),
                          "audit": ("gpt-6.3-astra", "high")})

    def test_a_lapsing_shared_week_lifts_the_cap_only_with_the_flag(self):
        self.assertEqual(self.models("claude:personal2", "audit")[0], "sonnet")
        with mock.patch.dict(os.environ, {"DELEGATE_SHARED_LAPSE": "1"}):
            self.assertEqual(self.models("claude:personal2", "audit")[0], "opus")
            self.assertEqual(self.models("codex:personal", "audit")[0], "gpt-6-luna")  # nothing else is lifted
        with mock.patch.dict(os.environ, {"DELEGATE_SHARED_LAPSE": "0"}):
            self.assertEqual(self.models("claude:personal2", "audit")[0], "sonnet")

    def test_a_refused_model_falls_through_to_the_tiers_below(self):
        self.assertEqual(self.models("codex:work", "audit"), ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna"])
        m.record("codex:work", "gpt-6.3-astra", "denied", T)
        self.assertEqual(self.models("codex:work", "audit", T + DAY), ["gpt-6.2-sol", "gpt-6-luna"])
        self.assertEqual(self.models("codex:work", "lookup", T + DAY), ["gpt-6-luna"])

    def test_a_new_flagship_becomes_top_without_an_edit(self):
        self.lists["work"] = ["gpt-7-nova"] + TODAY_CODEX_WORK  # the provider's ranking puts the new flagship first
        got = self.models("codex:work", "audit", T + m.LIST_TTL + 1)
        self.assertEqual(got[0], "gpt-7-nova")
        self.assertEqual(self.models("codex:work", "review", T + m.LIST_TTL + 1)[0], "gpt-6.2-sol")
        self.assertEqual(m.tier_models("agy:personal", T)["top"], "gemini-4-neon")  # agy: measured names lead

    def test_a_missing_tier_takes_the_nearest_lower_then_the_nearest_higher(self):
        self.lists["work"] = ["gpt-6.3-astra", "gpt-6.2-sol"]  # no cheap model
        self.assertEqual(m.tier_models("codex:work", T), {"cheap": "gpt-6.2-sol", "balanced": "gpt-6.2-sol",
                                                           "top": "gpt-6.3-astra"})
        self.assertEqual(m.fill({"top": "a"}), {"cheap": "a", "balanced": "a", "top": "a"})
        self.assertEqual(m.fill({"cheap": "c", "top": "a"}), {"cheap": "c", "balanced": "c", "top": "a"})

    def test_no_list_means_the_static_fallbacks(self):
        m.codex_list = lambda account: None
        self.assertEqual(m.tier_chain("codex:work", "top", ["a", "b"], T), ["a", "b"])

    def test_claude_work_remembers_a_quota_refusal_until_the_month_resets(self):
        self.assertFalse(m.quota_spent("claude:work", T))
        m.record("claude:work", "sonnet", "denied", T)
        self.assertEqual(self.models("claude:work", "audit", T + DAY), ["opus", "haiku"])  # opus not refused: still tried
        self.assertTrue(m.quota_spent("claude:work", T + DAY), "sonnet refused: reviews see it as spent")
        self.assertFalse(m.quota_spent("claude:work", T + DAY, tier="top"), "but opus may still answer an audit")
        m.record("claude:work", "opus", "denied", T)
        self.assertTrue(m.quota_spent("claude:work", T + DAY, tier="top"))
        for kind in ("lookup", "review", "audit"):
            self.assertEqual(self.models("claude:work", kind, T + 9 * DAY), ["haiku"], kind)  # past the week: still refused
        self.assertEqual(self.models("claude:work", "audit", T + 40 * DAY), ["opus", "sonnet", "haiku"])  # next month
        self.assertFalse(m.quota_spent("claude:work", T + 40 * DAY))
        self.assertFalse(m.quota_spent("claude:personal", T), "only the monthly-quota account")

    def test_an_opus_refusal_alone_does_not_spend_an_audit(self):
        m.record("claude:work", "opus", "denied", T)
        self.assertFalse(m.quota_spent("claude:work", T + DAY, tier="top"), "sonnet can still answer an audit")
        self.assertFalse(m.quota_spent("claude:work", T + DAY))
        self.assertEqual(self.models("claude:work", "audit", T + DAY), ["sonnet", "haiku"])

    def test_other_accounts_refusals_last_a_week(self):
        m.record("codex:work", "gpt-6.3-astra", "denied", T)
        self.assertEqual(self.models("codex:work", "audit", T + 8 * DAY)[0], "gpt-6.3-astra")

    def test_the_first_run_of_a_model_is_recorded_once_and_ends_its_news(self):
        self.models("codex:work", "audit", T)  # the first listing is the baseline
        self.lists["work"] = ["gpt-7-nova"] + TODAY_CODEX_WORK
        self.models("codex:work", "audit", T + m.LIST_TTL + 1)
        self.assertEqual(m.fresh_news(T + m.LIST_TTL + 2), {"codex:work": ["gpt-7-nova"]})
        m.record("codex:work", "gpt-7-nova", "denied", T + m.LIST_TTL + 3)
        m.record("codex:work", "gpt-7-nova", "ok", T + m.LIST_TTL + 9)
        first = m.load()["first"]["codex:work"]["gpt-7-nova"]
        self.assertEqual((first["outcome"], first["at"]), ("denied", T + m.LIST_TTL + 3))
        self.assertEqual(m.fresh_news(T + m.LIST_TTL + 10), {})

    def test_a_first_run_ends_the_news_of_a_list_shared_by_accounts(self):
        # agy lists are kept per tool ("agy", "agy-claude"), runs are recorded per target
        with m.updating() as s:
            s["new"] = {"agy": {"gemini-9-pro": T}, "agy-claude": {"claude-nova": T}}
        self.assertEqual(sorted(m.fresh_news(T + 1)), ["agy", "agy-claude"])
        m.record("agy:personal", "gemini-9-pro", "ok", T + 2)
        self.assertEqual(m.fresh_news(T + 3), {"agy-claude": ["claude-nova"]})
        m.record("agy-claude:personal", "claude-nova", "ok", T + 4)
        self.assertEqual(m.fresh_news(T + 5), {})

    def test_a_run_on_another_persons_account_gets_its_kinds_model_on_a_work_machine_too(self):
        m.budget.machine_profile = lambda: "work"
        for kind, want in (("lookup", "haiku"), ("review", "sonnet"), ("audit", "sonnet")):  # capped at balanced
            self.assertEqual(self.models("claude:personal2", kind)[0], want)
        self.assertEqual(dict(m.matrix(["claude:personal2"], T))["claude:personal2"]["lookup"][0], "haiku")


class Views(Base):
    """A panel's later lane on one account starts at another model: the same tier's older releases first."""

    def test_the_first_lane_is_the_tiers_best_and_a_later_one_an_older_release(self):
        self.assertEqual(m.view_chain("claude:personal", "top", 0, (), T)[:2], ["opus", "sonnet"])
        self.assertEqual(m.view_chain("claude:personal", "top", 1, (), T)[:2], ["claude-opus-5-5", "claude-opus-4-7"])
        self.assertEqual(m.view_chain("claude:personal", "balanced", 1, (), T)[0], "claude-sonnet-5-5")
        # the models passed over stay as fallbacks, so a retired id costs a try and never the lane
        self.assertEqual(set(m.view_chain("claude:personal", "top", 2, (), T)), set(m.view_chain("claude:personal", "top", 0, (), T))
                         | set(m.CLAUDE_OLDER["opus"]))
        self.assertEqual(m.view_chain("codex:personal", "balanced", 0, (), T)[0], "gpt-7-sol")
        self.assertEqual(m.view_chain("codex:personal", "balanced", 1, (), T)[0], "gpt-6.2-sol")

    def test_a_refused_older_model_is_skipped_and_the_view_wraps(self):
        m.record("claude:personal", "claude-opus-5-5", "denied", T)
        self.assertEqual(m.view_chain("claude:personal", "top", 1, (), T)[0], "claude-opus-4-7")
        one = m.view_chain("codex:personal", "cheap", 5, (), T)  # more lanes than models: it wraps, never empty
        self.assertTrue(one)

    def test_a_shared_or_work_account_has_no_older_views(self):
        for t in ("claude:work", "codex:work", "claude:personal2"):
            self.assertEqual(m.older_models(t, m.CLAUDE_TIER["top"] if t.startswith("claude") else "gpt-7-sol", T), [], t)
            self.assertEqual(m.view_chain(t, "balanced", 1, (), T), m.tier_chain(t, "balanced", (), T), t)

    def test_the_view_comes_from_the_environment_for_delegate_sh(self):
        env = {**os.environ, "DELEGATE_VIEW": "1", "HOME": self.tmp}
        out = subprocess.run([sys.executable, "-I", f"{SCRIPTS}/models.py", "--tier", "top", "claude:personal"], env=env,
                             capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(out[0], "claude-opus-5-5")


class WorkTierLimit(unittest.TestCase):
    """The shared work budget's phase 2 limits both work accounts to their lowest tier, whatever chose the model."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        for name in ("USED_FILE", "WORK_POOL_FILE"):
            self.addCleanup(setattr, m.budget, name, getattr(m.budget, name))
        m.budget.USED_FILE = os.path.join(self.d, "used.json")
        m.budget.WORK_POOL_FILE = os.path.join(self.d, "none.json")

    def spend(self, spent):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        m.budget.save_used("work", {"used": min(100, int(spent / 20)), "at": now.timestamp(), "reset": m.budget.next_month(now).timestamp(),
                                    "spent": spent, "budget": 2000})

    def test_a_models_tier_is_its_name_and_an_unknown_one_counts_as_top(self):
        self.assertEqual([m.model_tier("claude:work", x) for x in ("haiku", "sonnet", "opus", "claude-haiku-5-5", "mystery")],
                         ["cheap", "balanced", "top", "cheap", "top"])
        self.assertEqual([m.model_tier("codex:work", x) for x in ("gpt-5.6-luna", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-x", "o3")],
                         ["cheap", "balanced", "top", "top", "top"])

    def test_phase_1_lets_every_model_through_and_phase_2_only_the_lowest(self):
        every = ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-5.6-luna"]
        self.assertEqual(m.work_allow("codex:work", every), every)
        self.spend(2000)
        self.assertEqual(m.work_allow("codex:work", every), ["gpt-5.6-luna"], "the static fallbacks, a list with no tier names, DELEGATE_MODEL")
        self.assertEqual(m.work_allow("codex:work", ["gpt-6.2-astra"]), [], "nothing left fails the run, never a dearer model")
        self.assertEqual(m.work_allow("claude:work", ["opus", "sonnet", "haiku"]), ["haiku"])
        self.assertEqual(m.work_allow("claude:personal", ["opus"]), ["opus"], "personal accounts are not limited")

    def test_the_launcher_reads_the_limit_through_the_command_line(self):
        run = lambda *a: subprocess.run([sys.executable, os.path.join(SCRIPTS, "models.py"), *a], capture_output=True, text=True,  # noqa: E731
                                        env={**os.environ, "HOME": self.d}).stdout.strip()
        self.assertEqual(run("--work-cap", "claude:work"), "")
        os.makedirs(os.path.join(self.d, ".local/state/delegate"))
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        with open(os.path.join(self.d, ".local/state/delegate/used.json"), "w") as f:
            json.dump({"work": {"used": 100, "at": now.timestamp(), "reset": m.budget.next_month(now).timestamp(), "spent": 2000, "budget": 2000}}, f)
        self.assertEqual(run("--work-cap", "claude:work"), "cheap")
        self.assertEqual(run("--work-allow", "claude:work", "sonnet", "haiku"), "haiku")
        self.assertEqual(run("--work-allow", "codex:work", "gpt-6.2-astra"), "")

    def test_a_limit_that_cannot_be_read_is_a_failure_not_no_limit(self):
        # delegate.sh takes exit 0 with nothing printed to mean "no limit"
        code = ("import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); import budget\n"
                "def boom(*a): raise ValueError('unreadable')\n"
                "budget.work_tier_cap = boom\n"
                "runpy.run_path(sys.path[0] + '/models.py', run_name='__main__')\n")
        for argv in (["--work-cap", "claude:work"], ["--work-allow", "claude:work", "haiku"]):
            p = subprocess.run([sys.executable, "-c", code, SCRIPTS, *argv], capture_output=True, text=True,
                               env={**os.environ, "HOME": self.d})
            self.assertNotEqual(p.returncode, 0, argv)
            self.assertIn("unreadable", p.stderr)


class OneAgyListing(unittest.TestCase):
    def test_agy_and_agy_claude_share_one_listing_per_process_even_a_failed_one(self):
        calls = []
        saved = m.run
        self.addCleanup(setattr, m, "run", saved)
        self.addCleanup(m._AGY_TEXT.clear)
        m._AGY_TEXT.clear()
        m.run = lambda cmd, env=None: calls.append(cmd) or AGY
        self.assertEqual(m.agy_list()[0], "gemini-4-neon")
        self.assertEqual(m.agy_claude_list()[0], "claude-opus-5-5")
        self.assertEqual(len(calls), 1)
        m._AGY_TEXT.clear()
        calls.clear()
        m.run = lambda cmd, env=None: calls.append(cmd)  # hung or failed: None, asked once, not once per list
        self.assertIsNone(m.agy_list())
        self.assertIsNone(m.agy_claude_list())
        self.assertEqual(len(calls), 1)


class RunHelper(unittest.TestCase):
    def test_a_grandchild_holding_the_pipe_cannot_outlive_the_timeout(self):
        # an npm wrapper's child keeps stdout open after the wrapper is killed: the whole group must go
        saved = m.LIST_TIMEOUT
        self.addCleanup(setattr, m, "LIST_TIMEOUT", saved)
        m.LIST_TIMEOUT = 1
        start = time.time()
        self.assertIsNone(m.run(["sh", "-c", "sleep 30 & sleep 30"]))
        self.assertLess(time.time() - start, 10)
        self.assertEqual(m.run(["sh", "-c", "echo hi"]), "hi\n")
        self.assertIsNone(m.run(["sh", "-c", "echo hi; exit 1"]))
        self.assertIsNone(m.run(["/nonexistent-command"]))


if __name__ == "__main__":
    unittest.main()
