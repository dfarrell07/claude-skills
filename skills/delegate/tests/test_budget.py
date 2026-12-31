"""Timing rules and parsers in budget.py, on real CLI output captured 2026-11-24 and a fixed clock."""
import json
import contextlib
import io
import os
import re
import subprocess
import shutil
import sys
import atexit
import tempfile
import time
import unittest
from unittest import mock
import unittest.mock
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
for _k in [k for k in os.environ if k.startswith("DELEGATE_LIMIT")]:  # the tests see the defaults, not this machine's settings
    del os.environ[_k]
os.environ["DELEGATE_LIMITS_FILE"] = os.devnull
import budget as b  # noqa: E402


def _open_work_pool():
    """The production default sends phase 1 to codex:work only; these tests exercise routing among both work accounts."""
    d = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, d, True)
    path = os.path.join(d, "work-pool.json")
    with open(path, "w") as f:
        json.dump({"phases": {"1": {"accounts": ["codex:work", "claude:work"]}}}, f)
    b.WORK_POOL_FILE = path


_open_work_pool()

os.environ["TZ"] = "UTC"  # a shared account's work line counts local weekdays
time.tzset()
NOW = datetime(2026, 11, 24, 18, 38, tzinfo=timezone.utc)  # when the fixtures were captured
H = timedelta(hours=1)


b.USED_FILE = os.devnull  # never the owner's recorded figures
b.HITS_FILE = os.path.join(tempfile.mkdtemp(), "limit-hits.json")  # never this machine's recorded limits
b.RUNS_DIR = os.devnull  # nor this machine's run history


def fixture(name):
    with open(os.path.join(HERE, "fixtures", name)) as f:
        return f.read()


def week(left, t):
    return b.Pool("week", left, b.WEEK, NOW + t)


def five(left, t):
    return b.Pool("5h", left, b.H5, NOW + t)


def day(left, t):
    return b.Pool("1d", left, timedelta(days=1), NOW + t)


class Pace(unittest.TestCase):
    def test_fresh_pool_is_on_pace(self):
        self.assertAlmostEqual(b.pace(week(100, b.WEEK), NOW), 1.0)

    def test_a_week_is_paced_evenly(self):
        self.assertAlmostEqual(b.pace(week(50, b.WEEK / 2), NOW), 1.0)  # half left half way: on the line
        self.assertAlmostEqual(b.pace(week(40, b.WEEK / 2), NOW), 0.8)
        self.assertAlmostEqual(b.pace(week(60, b.WEEK / 2), NOW), 1.2)

    def test_ratio_climbs_toward_reset(self):
        self.assertAlmostEqual(b.pace(week(30, H), NOW), 50.4)  # 30% left, 1h to go: spend hard

    def test_other_windows_are_spent_evenly(self):
        month = b.Pool("30d", 50, timedelta(days=30), NOW + timedelta(days=15))
        self.assertAlmostEqual(b.pace(month, NOW), 1.0)
        day = b.Pool("1d", 25, b.DAY, NOW + 6 * H)
        self.assertAlmostEqual(b.pace(day, NOW), 1.0)

    def test_the_total_line_is_even(self):
        self.assertAlmostEqual(b.total_line(0), 0)
        self.assertAlmostEqual(b.total_line(1), 100)
        self.assertAlmostEqual(b.total_line(1, 95), 95)
        self.assertAlmostEqual(b.total_line(0.25), 25)
        xs = [i / 20 for i in range(21)]
        steps = [b.total_line(q) - b.total_line(p) for p, q in zip(xs, xs[1:])]
        self.assertTrue(all(abs(a - steps[0]) < 1e-9 for a in steps), "the same rate all week")

    def test_every_window_burns_down_evenly_against_its_own_reset(self):
        month = lambda left, x: b.Pool("30d", left, timedelta(days=30), NOW + timedelta(days=30) * (1 - x))
        for x in (0.1, 0.5, 0.9):
            self.assertAlmostEqual(b.pace(month(100 - 100 * x, x), NOW), 1.0)
            self.assertAlmostEqual(b.pace(week(100 - 100 * x, b.WEEK * (1 - x)), NOW), 1.0)
            self.assertAlmostEqual(b.pace(five(100 - 100 * x, b.H5 * (1 - x)), NOW), 1.0)

    def test_past_reset_is_a_full_unstarted_pool(self):
        p = week(0, -H)
        self.assertAlmostEqual(b.pace(p, NOW), 1.0)
        self.assertTrue(b.unstarted(p, NOW))


class Assess(unittest.TestCase):
    def test_5h_at_floor_blocks_and_says_when_it_rolls_over(self):
        verdict, r, why = b.assess([five(10, 2 * H), week(90, b.WEEK)], NOW)
        self.assertEqual(verdict, "blocked")
        self.assertIn("rolls over in 2h00m", why)

    def test_5h_near_floor_holds_and_clear_of_it_is_fine(self):
        verdict, r, why = b.assess([five(15, 2 * H), week(90, b.WEEK)], NOW)
        self.assertEqual((verdict, round(r, 2)), ("hold", 0.9))
        self.assertIn("near", why)
        self.assertEqual(b.assess([five(21, 2 * H), week(90, b.WEEK)], NOW)[0], "ok")

    def test_no_release_near_rollover(self):
        self.assertEqual(b.assess([five(5, timedelta(minutes=10))], NOW)[0], "blocked")

    def test_empty_long_pool_blocks(self):
        self.assertEqual(b.assess([week(0, 2 * H)], NOW)[0], "blocked")

    def test_behind_pace_holds(self):
        self.assertEqual(b.assess([week(25, b.WEEK / 2)], NOW)[0], "hold")  # R 0.5: past the even line
        self.assertEqual(b.assess([week(46, b.WEEK / 2)], NOW)[0], "ok")    # R 0.92: noise, not ahead
        self.assertEqual(b.assess([week(60, b.WEEK / 2)], NOW)[0], "ok")    # behind the plan

    def test_first_job_of_the_week_does_not_flip_to_hold(self):
        self.assertEqual(b.assess([week(97, b.WEEK - H)], NOW)[0], "ok")

    def test_worst_long_pool_decides(self):
        _, r, why = b.assess([week(90, b.WEEK), b.Pool("other", 20, b.WEEK, NOW + b.WEEK / 2)], NOW)
        self.assertAlmostEqual(r, 20 / 50)
        self.assertIn("other", why)

    def test_orchestrator_keeps_a_bigger_5h_floor_and_the_pace_line(self):
        self.assertEqual(b.assess([five(20, 2 * H)], NOW, orchestrator=True)[0], "blocked")
        self.assertEqual(b.assess([week(30, b.WEEK / 2)], NOW, orchestrator=True)[0], "hold")  # R 0.95
        self.assertEqual(b.assess([week(10, 2 * H)], NOW, orchestrator=True)[0], "ok")  # ends near zero

    def test_an_empty_pool_with_no_reset_time_blocks(self):
        for spent in (b.Pool("week", 0, b.WEEK, None), b.Pool("5h", 0, b.H5, None)):
            verdict, r, why = b.assess([week(90, b.WEEK), spent], NOW)
            self.assertEqual((verdict, r), ("blocked", None), spent.name)
            self.assertIn("no reset time", why)
        # a later reset is the pool that frees up last; an unknown one outlasts it
        self.assertIn("no reset time", b.assess([week(0, 2 * H), b.Pool("other", 0, b.WEEK, None)], NOW)[2])
    def test_a_nearly_spent_5h_pool_with_no_reset_time_is_held_to_the_floor(self):
        for left, want in ((2, "blocked"), (15, "hold"), (60, "ok")):
            verdict, r, why = b.assess([week(90, b.WEEK), b.Pool("5h", left, b.H5, None)], NOW)
            self.assertEqual(verdict, want, left)
            if left < 60:
                self.assertIn("no reset time", why)
        # a week with nothing known about it is still not paced (its time to go is unknown)
        self.assertEqual(b.assess([b.Pool("5h", 80, b.H5, NOW + 3 * H), b.Pool("week", 40, b.WEEK, None)], NOW)[0], "ok")

    def test_the_anchor_line_says_when_the_week_could_not_be_read(self):
        with mock.patch.object(b, "readings", return_value={b.ANCHOR: ("error: no reply", None)}), \
                mock.patch.object(b, "load_cache", return_value={}):
            got = {r["target"]: r for r in b.rows([b.ANCHOR], NOW)}
        self.assertIn("week not readable (error: no reply)", b.anchor_line(got, NOW))
        metered = {b.ANCHOR: {"pools": [], "verdict": "metered", "why": "no usage source: API-key auth"}}
        self.assertIn("week not readable (no usage source: API-key auth)", b.anchor_line(metered, NOW))


class Shared(unittest.TestCase):
    """Another person's account: totals only, owner idle, inside a share of the week that opens early."""

    def test_idle_owner_early_in_the_week(self):
        verdict, _, why = b.shared_assess([week(60, b.WEEK / 2)], NOW)  # no 5h window: none open, owner idle
        self.assertEqual(verdict, "spare")  # 40% used half way: behind the even line
        self.assertIn("40% used", why)
        verdict, _, why = b.shared_assess([week(97, b.WEEK - H)], NOW)  # 3% in the first hour: ahead of the line
        self.assertEqual(verdict, "ok")
        self.assertIn("3% used of a 25% share", why)
        self.assertEqual(b.shared_assess([week(90, b.WEEK - H)], NOW)[0], "ok")

    def test_owner_working_blocks(self):
        verdict, _, why = b.shared_assess([five(79, 3 * H), week(95, b.WEEK - H)], NOW)
        self.assertEqual(verdict, "blocked")
        self.assertIn("owner active", why)
        self.assertEqual(b.shared_assess([five(80, 3 * H), week(99.8, b.WEEK - H)], NOW)[0], "spare")

    def test_share_opens_early_then_holds_and_keeps_some_for_the_owner(self):  # personal content
        self.assertEqual(b.shared_assess([week(70, b.WEEK - H)], NOW)[0], "blocked")  # 30% used in the first hour
        self.assertEqual(b.shared_assess([week(60, b.WEEK / 2)], NOW)[0], "spare")    # 40% used: behind the 45% line
        self.assertEqual(b.shared_assess([week(50, b.WEEK / 2)], NOW)[0], "ok")       # 50%: up to 10 points over the line
        self.assertEqual(b.shared_assess([week(40, b.WEEK / 2)], NOW)[0], "blocked")  # 60% > the 55% share
        self.assertEqual(b.shared_assess([week(4, timedelta(days=3))], NOW)[0], "blocked")  # the owner keeps 5%

    def test_the_wide_5h_allowance_needs_the_models_own_week_on_the_line_too(self):
        sonnet = lambda left: b.Pool("week sonnet", left, b.WEEK, NOW + b.WEEK / 2, "sonnet")
        busy = five(50, 3 * H)  # 50% of the 5h window used: only an on-plan account may take a run
        self.assertEqual(b.shared_assess([busy, week(60, b.WEEK / 2), sonnet(60)], NOW)[0], "spare")  # both 40%: on plan
        self.assertEqual(b.shared_assess([busy, week(60, b.WEEK / 2), sonnet(50)], NOW)[0], "blocked")  # Sonnet 50%: not

    def test_fails_closed_without_a_weekly_reading(self):
        self.assertEqual(b.shared_assess([], NOW)[0], "blocked")
        self.assertEqual(b.shared_assess([five(100, b.H5)], NOW)[0], "blocked")
        self.assertEqual(b.shared_assess([b.Pool("week", 90, b.WEEK, None)], NOW)[0], "blocked")

    def test_a_model_only_window_is_not_the_account(self):
        opus = b.Pool("week opus", 5, b.WEEK, NOW + b.WEEK - H, "opus")
        self.assertEqual(b.shared_assess([week(99.8, b.WEEK - H), opus], NOW)[0], "spare")

    def test_a_reading_without_the_targets_own_pools_is_not_room(self):
        other = [b.Pool("Claude/GPT week", 0, b.WEEK, None)]
        self.assertEqual(b.judge("agy:personal", other, NOW)[0], "no Gemini pool reported")

    def test_a_spent_opus_window_with_no_reset_time_blocks_a_lapse(self):
        opus = b.Pool("week opus", 0, b.WEEK, None, "opus")
        verdict, _, why = b.shared_assess([week(80, 24 * H), opus], NOW)
        self.assertEqual(verdict, "blocked")
        self.assertIn("week opus", why)

    def test_the_sonnet_window_counts_since_shared_runs_use_sonnet(self):
        sonnet = b.Pool("week sonnet", 50, b.WEEK, NOW + b.WEEK - H, "sonnet")
        verdict, _, why = b.shared_assess([week(95, b.WEEK - H), sonnet], NOW)
        self.assertEqual(verdict, "blocked")
        self.assertIn("week sonnet", why)
        self.assertEqual(b.shared_assess([sonnet], NOW)[0], "blocked")  # an account-wide week is still required

    def test_each_weekly_window_against_its_own_week(self):
        late = week(60, timedelta(days=3))  # 40% used, 4 days in: well under its cap
        sonnet = b.Pool("week sonnet", 65, b.WEEK, NOW + b.WEEK - H, "sonnet")  # just reset: 35% > its 25% cap
        self.assertEqual(b.shared_assess([late, sonnet], NOW)[0], "blocked")
        unreset = b.Pool("week sonnet", 99, b.WEEK, None, "sonnet")
        self.assertEqual(b.shared_assess([week(95, b.WEEK - H), unreset], NOW)[0], "blocked")

    def test_5h_window_without_a_reset_blocks(self):
        self.assertEqual(b.shared_assess([b.Pool("session 5h", 50, b.H5, None), week(95, b.WEEK - H)], NOW)[0],
                         "blocked")

    MON = datetime(2026, 11, 23, 9, tzinfo=timezone.utc)  # a week running Monday 09:00 to Monday 09:00

    def at(self, days, hour=0):
        return self.MON.replace(hour=0) + timedelta(days=days, hours=hour)

    def used(self, percent, **kw):
        return b.Pool("week", 100 - percent, b.WEEK, self.MON + b.WEEK, **kw)

    def test_the_last_day_is_burned_down_to_the_owners_margin(self):
        """A week resetting within 36 hours lapses: work or personal content may use each 5h window down to 5% left,
        whatever the week's own caps and the owner's activity, and is picked first ("spare")."""
        wk = lambda used, hours: b.Pool("week", 100 - used, b.WEEK, self.at(6, 12) + timedelta(hours=hours))
        verdict, _, why = b.shared_assess([wk(5, 20)], self.at(6, 12))
        self.assertEqual(verdict, "spare")
        self.assertTrue(why.startswith("shared lapse"), why)
        self.assertEqual(b.shared_assess([wk(96, 20)], self.at(6, 12))[0], "spare", "past every cap")
        five_ = lambda left: b.Pool("5h", left, b.H5, self.at(6, 12) + 3 * H)
        self.assertEqual(b.shared_assess([five_(40), wk(5, 20)], self.at(6, 12))[0], "spare", "owner busy")
        self.assertEqual(b.lapse_of(b.shared_assess([five_(40), wk(5, 20)], self.at(6, 12))[2]).left_5h, 40)
        self.assertEqual(b.lapse_of(b.shared_assess([wk(5, 20)], self.at(6, 12))[2]).left_5h, 100, "no open window")
        verdict, _, why = b.shared_assess([five_(4), wk(5, 20)], self.at(6, 12))
        self.assertEqual(verdict, "blocked")
        self.assertIn("keeping 5%", why)
        later = b.Pool("week sonnet", 5, b.WEEK, self.at(6, 12) + 3 * 24 * H, "sonnet")  # its own week does not lapse
        verdict, _, why = b.shared_assess([wk(5, 20), later], self.at(6, 12))
        self.assertEqual(verdict, "blocked")
        self.assertIn("does not lapse", why)
        opus_ = b.Pool("week opus", 50, b.WEEK, self.at(6, 12) + 3 * 24 * H, "opus")
        self.assertIn("does not lapse", b.shared_assess([wk(5, 20), opus_], self.at(6, 12))[2])
        sonnet_ = b.Pool("week sonnet", 50, b.WEEK, self.at(6, 12) + 20 * H, "sonnet")  # lapsing too
        self.assertEqual(b.shared_assess([wk(5, 20), sonnet_], self.at(6, 12))[0], "spare")
        self.assertEqual(b.shared_assess([wk(96, 40)], self.at(6, 12))[0], "blocked", "40 hours out: the caps hold")
        self.assertEqual(b.shared_assess([wk(100, 20)], self.at(6, 12))[0], "blocked", "nothing left")

    def test_a_shared_week_about_to_reset_takes_no_run(self):
        week_ = b.Pool("week", 98, b.WEEK, self.at(5) + timedelta(minutes=10))
        self.assertEqual(b.shared_assess([week_], self.at(5))[0], "blocked")
        self.assertIn("about to reset", b.shared_assess([week_], self.at(5))[2])

    def test_a_spare_week_opens_more_of_each_5h_window_but_never_all(self):
        when = self.at(5)
        window = lambda used: b.Pool("5h", 100 - used, b.H5, when + H)
        self.assertEqual(b.shared_assess([window(60), self.used(5)], when)[0], "spare")
        self.assertEqual(b.shared_assess([window(61), self.used(5)], when)[0], "blocked")
        self.assertEqual(b.shared_assess([window(20), self.used(65)], when)[0], "ok")
        verdict, _, why = b.shared_assess([window(21), self.used(65)], when)  # on track: its owner's window
        self.assertEqual(verdict, "blocked")
        self.assertIn("owner active", why)

    def test_caller_on_the_shared_account_gets_the_stricter_rule(self):
        pools = [five(70, 2 * H), week(95, b.WEEK - H)]  # 30% used: over the shared limit already
        self.assertEqual(b.judge("claude:personal2", pools, NOW)[0], "blocked")
        pools = [week(80, timedelta(days=6))]  # inside the owner's share, but past this session's own pace line
        self.assertEqual(b.judge("claude:personal2", pools, NOW, own="claude:personal2")[0], "hold")

    def test_another_persons_agy_account_is_owner_first_too(self):
        g5 = b.Pool("Gemini 5h", 70, b.H5, NOW + 2 * H)  # 30% used: the owner is working
        gw = b.Pool("Gemini week", 95, b.WEEK, NOW + b.WEEK - H)
        self.assertEqual(b.judge("agy:personal2", [g5, gw], NOW)[0], "blocked")
        self.assertEqual(b.judge("agy:personal", [g5, gw], NOW)[0], "ok")  # the user's own: pace only
        g5 = b.Pool("Gemini 5h", 95, b.H5, NOW + 2 * H)
        self.assertEqual(b.judge("agy:personal2", [g5, gw], NOW)[0], "ok")

    def test_kick_uses_a_listed_model_once_the_pinned_one_is_gone(self):
        import models
        saved = models.listed, models.candidates
        try:
            models.listed = lambda tool, account, now: ["gemini-5-neon", "gemini-5-hydrogen"]
            models.candidates = lambda target, fallbacks=(), now=None: ["gemini-5-neon", "gemini-5-hydrogen",
                                                                        b.KICK_MODEL]
            self.assertEqual(b.kick_model(), "gemini-5-neon")
            models.listed = lambda tool, account, now: [b.KICK_MODEL, "gemini-4-neon"]
            self.assertEqual(b.kick_model(), b.KICK_MODEL)
            models.listed = lambda tool, account, now: None  # no list: the pin
            self.assertEqual(b.kick_model(), b.KICK_MODEL)
        finally:
            models.listed, models.candidates = saved

    def test_child_env_drops_credentials_that_switch_accounts(self):
        saved = dict(os.environ)
        try:
            os.environ.update(OPENAI_API_KEY="k", ANTHROPIC_API_KEY="k", SSH_AUTH_SOCK="/s", GH_TOKEN="g", AGY_ADC_AUTH="1",
                              CLAUDE_CODE_SESSION_ID="s", ANTIGRAVITY_AGENT="1", KEEP_ME="1")
            env = b.child_env({"CODEX_HOME": "/h"})
        finally:
            os.environ.clear()
            os.environ.update(saved)
        for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "SSH_AUTH_SOCK", "GH_TOKEN", "CLAUDE_CODE_SESSION_ID", "AGY_ADC_AUTH",
                  "ANTIGRAVITY_AGENT"):
            self.assertNotIn(k, env)
        self.assertEqual((env["KEEP_ME"], env["CODEX_HOME"]), ("1", "/h"))

    def test_a_probe_and_a_run_drop_the_same_variables(self):
        with open(os.path.join(HERE, "..", "scripts", "delegate.sh")) as f:
            (runs,) = re.findall(r"compgen -e \| grep -E '(\^\(.*?\))'", f.read())
        self.assertEqual(sorted(b.STRIP.pattern[2:-1].split("|")), sorted(runs[2:-1].split("|")))


class Run(unittest.TestCase):
    def test_a_probe_that_already_exited_still_gives_its_output_on_macos(self):
        # macOS answers killpg on a group whose processes have all exited with EPERM, not ESRCH: every agy probe there
        # read "error: PermissionError" although agy had answered.
        def eperm(pgid, sig):
            raise PermissionError(1, "Operation not permitted")
        saved = b.os.killpg
        self.addCleanup(setattr, b.os, "killpg", saved)
        b.os.killpg = eperm
        self.assertEqual(b.run([sys.executable, "-c", "print('usage 42%')"], timeout=20), "usage 42%\n")


class DayWindow(unittest.TestCase):
    """Codex reports a 1d limit beside its 7d one: a ceiling like the 5h window, not a budget to pace."""

    def test_a_day_beside_a_week_is_a_ceiling(self):
        # live 2026-12-08: 24% of the day spent in its first 20 minutes, 98% of the week left
        pools = [day(76, timedelta(hours=23, minutes=40)), week(98, timedelta(days=6, hours=23))]
        self.assertEqual(b.assess(pools, NOW)[0], "ok")
        self.assertEqual(b.assess([day(8, 20 * H), pools[1]], NOW)[0], "blocked")
        self.assertEqual(b.assess([day(15, 20 * H), pools[1]], NOW)[0], "hold")
        self.assertEqual(b.assess([day(76, 23 * H)], NOW)[0], "hold", "alone it is the budget: paced")

    def test_a_week_the_day_limit_cannot_spend_surges(self):
        pools = [day(76, 20 * H), week(98, timedelta(days=6))]
        why = b.surge(pools, NOW, 8)  # ~6 days x 8% can't spend 98%
        self.assertIn("1d", why)
        self.assertIsNone(b.surge([day(76, 20 * H), week(20, timedelta(days=6))], NOW, 8))
        self.assertEqual(b.judge("codex:personal", pools, NOW, None, {"w": 86400, "d5": 100, "dw": 8})[0], "surge")

    def test_a_surge_keeps_the_normal_floor_on_a_day_window(self):
        # one codex run took 65% of a day (2026-12-08): started at 11% left it would hit the limit midway
        learned = {"w": 86400, "d5": 100, "dw": 8}
        week_ = week(93, timedelta(days=6))
        self.assertEqual(b.judge("codex:personal", [day(11, 20 * H), week_], NOW, None, learned)[0], "hold")
        self.assertEqual(b.judge("codex:personal", [day(9, 20 * H), week_], NOW, None, learned)[0], "blocked")
        self.assertEqual(b.judge("codex:personal", [day(30, 20 * H), week_], NOW, None, learned)[0], "surge")

    def test_ratio_is_learned_from_a_day_window_and_dropped_when_the_window_changes(self):
        prev = [day(76, 20 * H), week(98, timedelta(days=6))]
        cur = [day(36, 20 * H), week(95, timedelta(days=6))]
        got = b.learn_ratio(prev, cur, {"d5": 50, "dw": 7})  # sums of an earlier 5h limit
        self.assertEqual(got, {"w": 86400, "d5": 40, "dw": 3})
        self.assertEqual(b.learn_ratio(prev, cur, got), {"w": 86400, "d5": 80, "dw": 6})

    def test_ratio_of_a_day_window_ignores_5h_sums(self):
        pools = [day(76, 20 * H), week(98, timedelta(days=6))]
        self.assertNotEqual(b.judge("codex:personal", pools, NOW, None, {"d5": 100, "dw": 8})[0], "surge")


class Order(unittest.TestCase):
    def test_verdict_then_ratio(self):
        got = b.order([("a", "hold", 0.5, ""), ("b", "ok", 1.1, ""), ("c", "blocked", None, ""),
                       ("d", "ok", 3.0, ""), ("e", "not set up", None, ""), ("f", "metered", None, "")])
        self.assertEqual([x[0] for x in got], ["d", "b", "f", "a", "c", "e"])

    def test_own_accounts_before_a_shared_one(self):
        got = b.order([("claude:personal2", "ok", 5.0, ""), ("claude:personal", "ok", 1.0, "")])
        self.assertEqual([x[0] for x in got], ["claude:personal", "claude:personal2"])

    def test_org_billed_targets_are_routable(self):
        self.assertEqual(b.judge("codex:work", "no usage source: API-key auth", NOW)[0], "metered")
        self.assertEqual(b.judge("claude:work", "no quota: Vertex", NOW)[0], "metered")
        self.assertTrue(b.judge("agy:personal2", "logged out: x", NOW)[0].startswith("logged out"))


class Local(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = b.HOME, b.subprocess.Popen, dict(os.environ)
        b.HOME = self.tmp

    def tearDown(self):
        b.HOME, b.subprocess.Popen = self.saved[:2]
        os.environ.clear()
        os.environ.update(self.saved[2])
        shutil.rmtree(self.tmp)

    def test_work_targets_that_cannot_sign_in_are_not_metered(self):
        os.environ.pop("ANTHROPIC_VERTEX_PROJECT_ID", None)
        self.assertTrue(b.claude("work", NOW).startswith("not set up"))
        os.environ["ANTHROPIC_VERTEX_PROJECT_ID"] = "p"
        self.assertTrue(b.claude("work", NOW).startswith(b.METERED))
        saved = b.subprocess.run
        self.addCleanup(setattr, b.subprocess, "run", saved)
        for rc, out, want in ((0, "API key configured - sk-x***\n", "no usage source"), (1, "Not logged in\n", "logged out")):
            b.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, rc, "", out)  # codex: on stderr
            self.assertTrue(b.codex_login(".codex").startswith(want), out)
        for msg in ("chatgpt authentication required", "codex account authentication required to read rate limits"):
            self.assertTrue(b.parse_codex({"error": {"message": msg}}).startswith(b.METERED), msg)  # then codex_login

    def test_a_target_marked_unusable_stays_so_past_refreshes(self):
        saved = b.collect
        self.addCleanup(setattr, b, "collect", saved)
        b.collect = lambda t, now: "no usage source: API-key auth"  # a local check that can't see a revoked key
        for t in ("codex:work", "claude:work"):
            b.mark_unusable(t, "logged out: a run failed: x", NOW)
            later = NOW + timedelta(seconds=b.CACHE_TTL + 60)
            got, _ = b.readings([t], later)[t]
            self.assertEqual(got, "logged out: a run failed: x", t)
            self.assertNotIn(b.judge(t, got, later)[0], b.RANK)
            got, _ = b.readings([t], NOW + timedelta(seconds=b.UNUSABLE_HOLD + 1))[t]
            self.assertTrue(got.startswith(b.METERED), t)  # the hold ends
            b.mark_unusable(t, "logged out: x", NOW)
            self.assertTrue(b.readings([t], NOW, refresh=True)[t][0].startswith(b.METERED))  # --fresh clears it

    def test_machine_profile_fails_closed_to_work(self):
        d = f"{self.tmp}/.local/share/laptop-setup"
        self.assertEqual(b.machine_profile(), "work")  # no file
        os.makedirs(d)
        for text, want in (("{", "work"), ("[]", "work"), ('{"profile": "work"}', "work"), ('{"profile": "Personal"}',
                           "work"), ('{"profile": "personal"}', "personal")):
            with open(f"{d}/machine.json", "w") as f:
                f.write(text)
            self.assertEqual(b.machine_profile(), want, text)
        self.assertEqual(b.here(b.GROUPS["personal"]), b.GROUPS["personal"])
        with open(f"{d}/machine.json", "w") as f:
            f.write('{"profile": "work"}')
        self.assertEqual(b.here(b.GROUPS["personal"]), b.GROUPS["personal"], "any account that exists here is used")

    def test_kick_waits_out_its_cooldown(self):
        launched = []
        b.subprocess.Popen = lambda cmd, **k: launched.append(cmd)
        saved, b.kick_model = b.kick_model, lambda family="gemini": f"{family}-model"  # no listing (it runs agy) here
        self.addCleanup(setattr, b, "kick_model", saved)
        self.assertTrue(b.kick("personal"))
        self.assertFalse(b.kick("personal"))  # rerun right after: the pool still reads unstarted
        self.assertTrue(b.kick("personal2"))
        self.assertTrue(b.kick("personal", "claude"), "the Claude/GPT week has its own clock and cooldown")
        self.assertEqual([c[2] for c in launched], ["agy:personal", "agy:personal2", "agy-claude:personal"])

    def test_caller_is_the_innermost_cli(self):
        for k in ("CLAUDECODE", "CODEX_THREAD_ID", "ANTIGRAVITY_AGENT"):
            os.environ.pop(k, None)
        os.environ["CLAUDE_CONFIG_DIR"] = f"{self.tmp}/.claude"
        self.assertEqual(b.caller(), ("other", None))
        os.environ["CLAUDECODE"] = "1"
        self.assertEqual(b.caller(), ("claude", "claude:personal"))
        os.environ["CODEX_THREAD_ID"] = "t"  # codex and Claude nested: Claude's own account is still never a target
        self.assertEqual(b.caller(), ("codex", "claude:personal"))
        os.environ["ANTIGRAVITY_AGENT"] = "1"
        self.assertEqual(b.caller(), ("agy", "claude:personal"))
        del os.environ["CLAUDECODE"]
        self.assertEqual(b.caller(), ("agy", None))

    def test_readings_are_cached_and_a_shared_account_is_never_read_unasked(self):
        calls = []
        os.makedirs(f"{self.tmp}/.claude-per2")  # enabled here
        b.collect, saved = (lambda t, now: calls.append(t) or [week(50, b.WEEK)]), b.collect
        try:
            got = b.readings(["codex:personal", "claude:personal2"], NOW)
            self.assertEqual(calls, ["codex:personal"])
            self.assertTrue(got["claude:personal2"][0].startswith("unread"))
            b.readings(["codex:personal"], NOW + timedelta(minutes=4))
            self.assertEqual(calls, ["codex:personal"])  # cached
            b.readings(["codex:personal"], NOW + timedelta(minutes=6))
            self.assertEqual(calls, ["codex:personal"] * 2)  # expired
            got = b.readings(["claude:personal2"], NOW, probe_shared=["claude:personal2"])
            self.assertEqual(calls[-1], "claude:personal2")
            self.assertEqual(got["claude:personal2"][0][0].left, 50)
        finally:
            b.collect = saved

    def test_a_damaged_reading_is_read_again_and_the_others_stand(self):
        """One entry of the wrong shape must not stop every command on the machine until the file is deleted."""
        b.collect, saved = (lambda t, now: [week(50, b.WEEK)]), b.collect
        self.addCleanup(setattr, b, "collect", saved)
        b.readings(["codex:personal", "agy:personal"], NOW)
        whole = b.load_cache()
        self.assertEqual(set(whole), {"codex:personal", "agy:personal"})
        pool, good = whole["codex:personal"]["pools"][0], whole["codex:personal"]
        bad = [None, "x", [], {}, {"pools": good["pools"]}, {"at": good["at"]}, {**good, "at": None}, {**good, "at": "1"},
               {**good, "pools": None}, {**good, "pools": [{}]}, {**good, "hold_until": "x"}, {**good, "hold_until": None},
               {**good, "ratio": []}, {**good, "ratio": {"d5": "x"}}, {**good, "last": 3}, {**good, "at": float("nan")},
               *({**good, "pools": [{**pool, k: v}]} for k, v in (("left", "x"), ("name", 1), ("window", 0), ("window", None),
                                                                  ("reset", "x"), ("reset", 1e300), ("model", 1)))]
        for entry in bad:
            with self.subTest(entry=entry):
                b.save_cache({**whole, "codex:personal": entry})
                self.assertEqual(b.load_cache(), {"agy:personal": whole["agy:personal"]})
                self.assertEqual(b.readings(["codex:personal"], NOW)["codex:personal"][0][0].left, 50)
                self.assertEqual(set(b.load_cache()), set(whole), "and written back whole")
        for text in ("[]", "null", "3", '"x"', "{"):
            with open(b.cache_path(), "w") as f:
                f.write(text)
            self.assertEqual(b.load_cache(), {})
        for extra in ({"hold_until": 5.0}, {"last": good["pools"]}, {"ratio": {"d5": 1.0, "dw": 2, "on": None}}, {"invalid": True},
                      {"pools": "logged out: x"}, {"pools": []}):
            b.save_cache({"codex:personal": {**good, **extra}})
            self.assertEqual(b.load_cache(), {"codex:personal": {**good, **extra}})

    def test_no_collect_returns_the_cache_and_collects_writes_and_kicks_nothing(self):
        """The view `tokens` and `where` print from (delegate-cli read_only) makes no request on any account."""
        calls = []
        os.makedirs(f"{self.tmp}/.claude-per2")
        b.collect, saved = (lambda t, now: calls.append(t) or [week(50, b.WEEK)]), b.collect
        self.addCleanup(setattr, b, "collect", saved)
        saved_save, b.save_cache = b.save_cache, lambda c: calls.append("save")
        self.addCleanup(setattr, b, "save_cache", saved_save)
        saved_kick, b.kick = b.kick, lambda *a, **k: calls.append("kick")
        self.addCleanup(setattr, b, "kick", saved_kick)
        b.NO_COLLECT = True
        self.addCleanup(setattr, b, "NO_COLLECT", False)
        got = b.readings(["codex:personal", "claude:personal2", "agy:personal2"], NOW, refresh=True,
                         probe_shared=["claude:personal2"])
        self.assertEqual(calls, [])
        self.assertTrue(got["codex:personal"][0].startswith("unread"), "no reading: unread, not collected")
        self.assertTrue(got["claude:personal2"][0].startswith("unread"))
        self.assertIn("not read on this machine yet", got["codex:personal"][0], "an ordinary account is not 'shared'")
        self.assertIn("shared account", got["claude:personal2"][0])

    def test_needs_read_is_the_rule_readings_follows(self):
        stamp = NOW.timestamp()
        fresh, old = {"at": stamp, "pools": []}, {"at": stamp - 7200, "pools": []}
        self.assertTrue(b.needs_read("codex:personal", None, stamp))
        self.assertFalse(b.needs_read("codex:personal", fresh, stamp))
        self.assertTrue(b.needs_read("codex:personal", old, stamp))
        self.assertTrue(b.needs_read("codex:personal", dict(fresh, invalid=True), stamp))
        self.assertFalse(b.needs_read("codex:personal", dict(old, hold_until=stamp + 60), stamp))  # under a sign-in hold
        saved, b.unmade = b.unmade, lambda t: False  # the account's home exists
        self.addCleanup(setattr, b, "unmade", saved)
        self.assertFalse(b.needs_read("claude:personal2", None, stamp), "a shared account is read only when asked to")
        self.assertTrue(b.needs_read("claude:personal2", None, stamp, probe=True))

    def test_an_error_reading_is_read_again_sooner_than_a_good_one(self):
        reads = []
        saved = b.collect
        self.addCleanup(setattr, b, "collect", saved)
        b.collect = lambda t, now: reads.append(t) or "error: TimeoutError"
        b.readings(["codex:personal"], NOW)
        b.readings(["codex:personal"], NOW + timedelta(seconds=b.ERROR_TTL - 5))
        self.assertEqual(len(reads), 1)  # still cached
        b.readings(["codex:personal"], NOW + timedelta(seconds=b.ERROR_TTL + 5))
        self.assertEqual(len(reads), 2)  # a one-off timeout does not hold the account out for five minutes
        b.collect = lambda t, now: reads.append(t) or "logged out: start a session and run /login"
        b.readings(["codex:personal"], NOW + timedelta(seconds=200))
        b.readings(["codex:personal"], NOW + timedelta(seconds=300))
        self.assertEqual(len(reads), 3)  # other statuses keep the normal TTL

    def test_an_invalidated_reading_is_read_again_at_once_but_a_hold_stays(self):
        reads = []
        saved = b.collect
        self.addCleanup(setattr, b, "collect", saved)
        b.collect = lambda t, now: reads.append(t) or [week(50, b.WEEK)]
        b.readings(["codex:personal"], NOW)
        b.invalidate("codex:personal")
        b.readings(["codex:personal"], NOW + timedelta(seconds=5))
        self.assertEqual(len(reads), 2)
        b.readings(["codex:personal"], NOW + timedelta(seconds=10))
        self.assertEqual(len(reads), 2)  # the new reading is valid again
        b.mark_unusable("codex:personal", "logged out: a run failed: x", NOW)
        b.invalidate("codex:personal")
        b.readings(["codex:personal"], NOW + timedelta(seconds=10))
        self.assertEqual(len(reads), 2)  # a sign-in hold is not cleared by a quota failure
        b.invalidate("agy:personal")  # no reading: nothing to do

    def test_a_short_hold_ends_sooner(self):
        saved = b.collect
        self.addCleanup(setattr, b, "collect", saved)
        b.collect = lambda t, now: "no usage source: API-key auth"
        b.mark_unusable("codex:work", "logged out: a run failed: 403", NOW, hold=b.SHORT_HOLD)
        self.assertTrue(b.SHORT_HOLD < b.UNUSABLE_HOLD)
        got, _ = b.readings(["codex:work"], NOW + timedelta(seconds=b.SHORT_HOLD - 60))["codex:work"]
        self.assertTrue(got.startswith("logged out"))
        got, _ = b.readings(["codex:work"], NOW + timedelta(seconds=b.SHORT_HOLD + 60))["codex:work"]
        self.assertTrue(got.startswith(b.METERED))

    def test_orchestrator_account(self):
        for env, want in [({"CLAUDE_CONFIG_DIR": f"{self.tmp}/.claude"}, "personal"),
                          ({"CLAUDE_CONFIG_DIR": f"{self.tmp}/.claude-per2"}, "personal2"),
                          ({"CLAUDE_CONFIG_DIR": f"{self.tmp}/.claude-other"}, None),
                          ({"CLAUDE_CONFIG_DIR": f"{self.tmp}/.claude", "CLAUDE_CODE_USE_VERTEX": "true"}, None)]:
            os.environ.pop("CLAUDE_CODE_USE_VERTEX", None)
            os.environ.update(env)
            self.assertEqual(b.orchestrator_account(), want, env)


    def test_a_failed_shared_read_keeps_its_last_pools_so_its_week_is_still_known(self):
        saved = b.available, b.caller, b.collect
        self.addCleanup(lambda: (setattr(b, "available", saved[0]), setattr(b, "caller", saved[1]),
                                 setattr(b, "collect", saved[2])))
        b.available, b.caller = (lambda t: True), (lambda: ("claude", "claude:personal"))
        t = "claude:personal2"
        os.makedirs(f"{self.tmp}/.claude-per2")
        b.collect = lambda t, now: [five(70, timedelta(hours=1)), week(90, timedelta(hours=45))]
        b.readings([t], NOW, probe_shared=[t])
        b.collect = lambda t, now: "error: You've hit your 5-hour limit"
        b.readings([t], NOW + timedelta(minutes=30), probe_shared=[t])
        b.readings([t], NOW + timedelta(minutes=50), probe_shared=[t])  # failing twice keeps the same last pools
        c = b.load_cache()[t]
        self.assertEqual(c["pools"], "error: You've hit your 5-hour limit")
        self.assertTrue(b.spare_possible(t, c, NOW + timedelta(hours=1)), "10% used late in its week")
        b.collect = lambda t, now: "logged out: run /login"
        b.readings([t], NOW + timedelta(hours=1), probe_shared=[t])
        self.assertFalse(b.spare_possible(t, b.load_cache()[t], NOW + timedelta(days=3)), "only a login fixes that")

    def test_a_probe_of_a_shared_account_is_marked_as_a_runs(self):
        saved, t = (b.collect, b.unmade), "claude:personal2"
        self.addCleanup(lambda: (setattr(b, "collect", saved[0]), setattr(b, "unmade", saved[1])))
        b.collect, b.unmade = lambda t, now: [week(80, timedelta(days=6))], lambda t: False
        b.readings([t], NOW, probe_shared=[t])
        self.assertTrue(b.load_cache()[t]["by_run"])

    def test_a_slow_read_keeps_a_sign_in_hold_written_meanwhile(self):
        saved, t = (b.collect, b.LOCAL), "codex:personal"
        self.addCleanup(lambda: (setattr(b, "collect", saved[0]), setattr(b, "LOCAL", saved[1])))

        def slow(target, now):
            b.save_cache({t: {"at": NOW.timestamp(), "pools": "logged out: x", "hold_until": NOW.timestamp() + 60},
                          "other": {"at": 1, "pools": "x"}})
            return [week(80, timedelta(days=6))]

        b.collect = slow
        b.readings([t], NOW)
        self.assertEqual(b.load_cache()[t]["pools"], "logged out: x")
        self.assertIn("other", b.load_cache(), "another process's entry survives")

    def test_a_held_shared_account_is_not_probed(self):
        saved, asked, t = (b.collect, b.unmade), [], "claude:personal2"
        self.addCleanup(lambda: (setattr(b, "collect", saved[0]), setattr(b, "unmade", saved[1])))
        b.collect, b.unmade = lambda t, now: asked.append(t) or "error: x", lambda t: False
        b.save_cache({t: {"at": 0, "pools": "logged out: x", "hold_until": NOW.timestamp() + 60}})
        b.readings([t], NOW, probe_shared=[t])
        self.assertEqual(asked, [])

    def test_an_unmade_personal2_home_reads_not_set_up_without_a_request(self):
        saved = b.collect
        self.addCleanup(setattr, b, "collect", saved)
        b.collect = lambda t, now: self.fail("no request")
        got = b.readings(["claude:personal2"], NOW, probe_shared=["claude:personal2"])["claude:personal2"]
        self.assertEqual(got, ("not set up (~/.claude-per2 missing)", None))

    def test_codex_personal2_is_a_shared_account_with_its_own_home(self):
        t = b.TARGETS["codex:personal2"]
        self.assertTrue(t.shared and t.other, "another person's account, owner first")
        saved = b.HOME
        self.addCleanup(setattr, b, "HOME", saved)
        with tempfile.TemporaryDirectory() as home:
            b.HOME = home
            self.assertTrue(b.unmade("codex:personal2"))
            got = b.readings(["codex:personal2"], NOW, probe_shared=["codex:personal2"])["codex:personal2"]
            self.assertEqual(got, ("not set up (~/.codex-personal2 missing)", None))
            os.makedirs(f"{home}/.codex-personal2")
            self.assertFalse(b.unmade("codex:personal2"))

    def test_a_single_long_window_is_paced_like_a_week_for_codex_personal2(self):
        month = b.Pool("30d", 100.0, timedelta(days=30), NOW + timedelta(days=30))  # as the account reads unused
        verdict, _, why = b.judge("codex:personal2", [month], NOW)
        self.assertIn(verdict, ("ok", "spare"), why)
        late = b.Pool("30d", 5.0, timedelta(days=30), NOW + timedelta(days=20))  # 95% used a third in: the owner's
        self.assertEqual(b.judge("codex:personal2", [late], NOW)[0], "blocked")

class Probes(unittest.TestCase):
    """What a read of the Claude and agy accounts costs: stubs only, no request is ever made."""
    RESULT = ('{"type":"result","is_error":false,"result":"ok","total_cost_usd":0.00041,"duration_ms":1873,'
              '"session_id":"s","apiKeySource":"oauth"}')

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = b.HOME, b.run, b.SAFE_MODE[0], dict(b.PROBE_STATS), b.kick, b.shutil.which
        b.HOME = self.tmp
        b.shutil.which = lambda tool: f"/stub/{tool}"  # the CLIs are stubs: this machine may have none of them
        self.kicks = []
        b.kick = lambda *a, **k: self.kicks.append(a)  # an unstarted pool would start a real agy run
        b.PROBE_STATS.clear()
        os.makedirs(f"{self.tmp}/.claude-per2")
        os.makedirs(f"{self.tmp}/.gemini")
        self.addCleanup(self.restore)

    def restore(self):
        b.HOME, b.run, b.SAFE_MODE[0] = self.saved[:3]
        b.PROBE_STATS.clear()
        b.PROBE_STATS.update(self.saved[3])
        b.kick = self.saved[4]
        b.shutil.which = self.saved[5]
        shutil.rmtree(self.tmp)

    def reply(self):
        return fixture("claude-probe.jsonl").rstrip().rsplit("\n", 1)[0] + "\n" + self.RESULT

    def test_the_probe_records_its_cost_and_time_and_nothing_else(self):
        stats = {}
        self.assertTrue(b.parse_claude_probe(self.reply(), stats))
        self.assertEqual(stats, {"total_cost_usd": 0.00041, "duration_ms": 1873})
        stats = {}
        b.parse_claude_probe(fixture("claude-probe.jsonl"), stats)  # a result without them
        self.assertEqual(stats, {})
        bad = '{"type":"result","total_cost_usd":"x","duration_ms":true}'
        b.parse_claude_probe(self.reply() + "\n" + bad, stats)
        self.assertEqual(stats, {"total_cost_usd": 0.00041, "duration_ms": 1873})
        self.assertTrue(b.parse_claude_probe("[1]\n" + self.reply()))  # a line that is not an object is skipped

    def test_a_claude_probe_skips_hooks_and_claude_md_and_keeps_its_stats(self):
        calls = []
        b.run = lambda cmd, env=None, timeout=90, stop=None, cwd=None: calls.append((cmd, env, cwd)) or self.reply()
        got = b.claude("personal2", NOW)
        self.assertEqual(got[0].name, "week")
        cmd, env, cwd = calls[0]
        self.assertIn("--safe-mode", cmd)
        self.assertNotIn("--bare", cmd)  # --bare would skip the OAuth login the probe reads
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], f"{self.tmp}/.claude-per2")
        self.assertEqual(cwd, f"{self.tmp}/.cache/delegate/probe")
        st = b.PROBE_STATS[("claude", "personal2")]
        self.assertEqual((st["total_cost_usd"], st["duration_ms"]), (0.00041, 1873))
        self.assertIsInstance(st["secs"], float)
        self.assertEqual(set(st), {"total_cost_usd", "duration_ms", "secs"})

    def test_a_claude_that_rejects_the_flag_gets_the_plain_probe_and_is_not_asked_again(self):
        calls = []

        def run(cmd, env=None, **kw):
            calls.append(cmd)
            return "error: unknown option '--safe-mode'\n" if "--safe-mode" in cmd else self.reply()

        b.run = run
        self.assertEqual(b.claude("personal2", NOW)[0].name, "week")
        self.assertEqual(["--safe-mode" in c for c in calls], [True, False])
        b.claude("personal2", NOW)
        self.assertEqual(["--safe-mode" in c for c in calls], [True, False, False])
        # another failure is not a reason to ask twice
        b.SAFE_MODE[0] = True
        calls.clear()
        b.run = lambda cmd, env=None, **kw: calls.append(cmd) or '{"type":"result","is_error":true,"result":"API Error: 529"}'
        self.assertTrue(b.claude("personal2", NOW).startswith("error: API Error"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(b.PROBE_STATS.get(("claude", "personal2"), {}).get("total_cost_usd"), None)

    def test_a_logged_out_reading_under_safe_mode_is_checked_by_the_plain_probe(self):
        out_logged = fixture("claude-probe-loggedout.jsonl")
        calls = []

        def run(cmd, env=None, **kw):
            calls.append("--safe-mode" in cmd)
            return out_logged if "--safe-mode" in cmd else self.reply()

        b.run = run
        got = b.claude("personal2", NOW)
        self.assertEqual(got[0].name, "week")  # the login safe mode could not see is there
        self.assertEqual(calls, [True, False])
        self.assertFalse(b.SAFE_MODE[0], "remembered")
        self.assertEqual(b.PROBE_STATS[("claude", "personal2")]["duration_ms"], 1873)
        b.claude("personal2", NOW)
        self.assertEqual(calls, [True, False, False])
        # logged out for real: both probes say so, and that is the reading (the plain probe's, once)
        b.SAFE_MODE[0] = True
        calls.clear()
        b.run = lambda cmd, env=None, **kw: calls.append("--safe-mode" in cmd) or out_logged
        self.assertTrue(b.claude("personal2", NOW).startswith("logged out"))
        self.assertEqual(calls, [True, False])
        self.assertTrue(b.SAFE_MODE[0], "not the flag's doing: it stays")
        # the false reading never reaches the cache or a hold
        b.SAFE_MODE[0] = True
        t = "claude:personal2"
        b.run = lambda cmd, env=None, **kw: out_logged if "--safe-mode" in cmd else self.reply()
        b.readings([t], NOW, probe_shared=[t])
        c = b.load_cache()[t]
        self.assertIsInstance(c["pools"], list)
        self.assertNotIn("hold_until", c)

    def test_reuse_at_exactly_the_age_and_the_runs_30_seconds(self):
        stamp = NOW.timestamp()
        c = {"at": stamp - 30, "pools": [], "by_run": True}
        self.assertTrue(b.reusable(c, stamp, b.SHARED_RUN_REUSE), "30 s old: still under the run's window")
        self.assertFalse(b.reusable({**c, "at": stamp - 30.001}, stamp, b.SHARED_RUN_REUSE))
        self.assertTrue(b.reusable({**c, "at": stamp - b.SHARED_PROBE_MAX_AGE}, stamp, b.SHARED_PROBE_MAX_AGE))
        self.assertFalse(b.reusable({**c, "at": stamp - b.SHARED_PROBE_MAX_AGE - 1}, stamp, b.SHARED_PROBE_MAX_AGE))
        self.assertTrue(b.reusable({**c, "at": stamp}, stamp, 30), "just read")
        self.assertFalse(b.reusable({**c, "at": stamp + 1}, stamp, 30), "a clock that stepped back")
        self.assertFalse(b.reusable(c, stamp, 0), "no reuse asked")
        self.assertFalse(b.reusable({**c, "by_run": False}, stamp, 30), "only a run's own reading")
        self.assertEqual(b.SHARED_RUN_REUSE, 30)

    def test_a_cli_that_is_not_installed_reads_as_not_set_up(self):
        b.shutil.which = lambda tool: None
        os.environ["ANTHROPIC_VERTEX_PROJECT_ID"] = "proj"
        self.addCleanup(os.environ.pop, "ANTHROPIC_VERTEX_PROJECT_ID", None)
        b.run = lambda *a, **k: self.fail("no CLI to run")
        for t in ("claude:personal", "claude:work", "codex:personal", "agy:personal", "agy-claude:personal"):
            got = b.collect(t, NOW)
            self.assertTrue(got.startswith("not set up (") and "not found on PATH" in got, (t, got))
            self.assertTrue(got.startswith(b.LOGIN_PROBLEMS))  # not an error: no new read within 60 s
        b.shutil.which = lambda tool: "/stub/claude" if tool == "claude" else None
        self.assertTrue(b.collect("claude:work", NOW).startswith("no quota"))

    def test_a_claude_probe_waits_at_most_the_probe_timeout(self):
        seen = []
        b.run = lambda cmd, env=None, timeout=90, stop=None, cwd=None: seen.append(timeout) or ""
        b.collect("claude:personal2", NOW)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {b.PROBE_TIMEOUT})
        self.assertEqual(b.PROBE_TIMEOUT, 45)

    def test_a_probe_that_hangs_is_a_timeout_not_an_empty_reply(self):
        hang = [sys.executable, "-c", "import time; time.sleep(30)"]
        start = time.time()
        with self.assertRaises(subprocess.TimeoutExpired):
            b.run(hang, timeout=1)
        self.assertLess(time.time() - start, 10)
        said = [sys.executable, "-c", "import time; print('partial', flush=True); time.sleep(30)"]
        self.assertEqual(b.run(said, timeout=1), "partial\n")  # what it did say is still the reading
        b.run = lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("claude", 45))
        for t, tool in (("claude:personal2", "claude"), ("agy:personal", "agy")):
            got = b.collect(t, NOW)
            self.assertEqual(got, f"error: {tool} did not answer in time", got)

    def test_a_probe_with_no_figures_leaves_no_stats_behind(self):
        b.PROBE_STATS[("claude", "personal2")] = {"total_cost_usd": 9}
        b.run = lambda *a, **k: ""
        self.assertTrue(b.claude("personal2", NOW).startswith("error"))
        self.assertNotIn(("claude", "personal2"), b.PROBE_STATS)

    def test_the_cache_keeps_the_probes_cost_without_the_reply(self):
        t = "claude:personal2"
        b.run = lambda *a, **k: self.reply()
        b.readings([t], NOW, probe_shared=[t])
        c = b.load_cache()[t]
        self.assertEqual(c["probe"]["duration_ms"], 1873)
        self.assertNotIn("session_id", json.dumps(c))
        self.assertNotIn("oauth", json.dumps(c))

    def test_agy_and_agy_claude_share_one_usage_read(self):
        calls = []
        b.run = lambda cmd, env=None, **kw: calls.append(cmd) or fixture("agy-usage.tsv")
        got = b.readings(["agy:personal", "agy-claude:personal"], NOW)
        self.assertEqual(len(calls), 1)
        self.assertEqual([p.name for p in got["agy:personal"][0]], [p.name for p in got["agy-claude:personal"][0]])
        cache = b.load_cache()
        self.assertTrue(all(isinstance(cache[t]["pools"], list) for t in ("agy:personal", "agy-claude:personal")))
        calls.clear()
        b.readings(["agy:personal", "agy-claude:personal"], NOW + timedelta(seconds=10))
        self.assertEqual(calls, [])  # cached: neither reads again

    def test_the_agy_collector_reads_its_fixtures(self):
        b.run = lambda *a, **k: fixture("agy-loggedout.txt")
        self.assertTrue(b.agy("personal", NOW).startswith("logged out"))
        b.run = lambda *a, **k: "nothing useful"
        self.assertTrue(b.agy("personal", NOW).startswith("error: no usage figures"))
        self.assertTrue(b.agy("personal2", NOW).startswith("not set up"))  # no ~/.gemini-per2 here

    def test_the_codex_collector_asks_app_server_once(self):
        os.makedirs(f"{self.tmp}/.codex-personal")
        fake = f"{self.tmp}/bin"
        os.makedirs(fake)
        reply = json.dumps(json.loads(fixture("codex-ratelimits.json")))
        with open(f"{fake}/codex", "w") as f:
            f.write("#!/usr/bin/env python3\nimport sys\nfor line in sys.stdin:\n"
                    "    if '\"id\": 2' in line:\n"
                    f"        print({reply!r}, flush=True)\n        break\n")
        os.chmod(f"{fake}/codex", 0o755)
        saved = os.environ["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", saved)
        os.environ["PATH"] = f"{fake}:{saved}"
        got = b.codex("personal", NOW)
        self.assertEqual([(p.name, p.left) for p in got], [("30d", 0.0)])
        self.assertTrue(b.codex("personal2", NOW).startswith("not set up"))

    def test_an_error_keeps_status_and_code_and_nothing_of_a_response_body(self):
        for text in ("fetch failed: 401 Unauthorized; body={\"message\": \"SECRET\", \"code\": \"token_expired\"}",
                     "fetch failed: GET https://x/" + "u" * 90 + " 599: SECRET",
                     "fetch failed: 401 Unauthorized at https://x/cb?code=SECRET; body={}"):
            got = b.short_error(text)
            self.assertNotIn("SECRET", got)
            self.assertRegex(got, "^fetch failed: [45][0-9][0-9]")

    def test_the_error_code_is_read_only_after_the_status(self):
        got = b.short_error("GET https://x/cb?code=oauth_secret failed: 401 Unauthorized; body={}")
        self.assertNotIn("oauth_secret", got)
        got = b.short_error('failed: 403 Forbidden; body={"message":"bad code from upstream","code":"account_suspended"}')
        self.assertTrue(got.endswith("(account_suspended)"), got)
        self.assertIsInstance(b.parse_codex({"error": {"message": None}}), str)

    def test_authorization_codes_are_never_error_codes(self):
        for text in ("GET /callback?code=oauth_secret 401 Unauthorized",
                     "GET https://x/cb?code=oauth_secret failed: 401 Unauthorized",
                     "fetch failed: 401 Unauthorized at https://x/cb?code=oauth_secret",
                     'fetch failed: 401 Unauthorized; body={"message":"wrong code=oauth_secret"}',
                     'fetch failed: 401 Unauthorized; body={"message":"https://x/cb?code=oauth_secret"}'):
            self.assertNotIn("oauth_secret", b.short_error(text))

    def test_an_expired_codex_token_is_renewed_by_codex_and_the_limits_read_again(self):
        os.makedirs(f"{self.tmp}/.codex-personal")
        fake = f"{self.tmp}/bin"
        os.makedirs(fake, exist_ok=True)
        with open(f"{fake}/codex", "w") as f:  # an app-server: expired until account/read asks it to renew
            f.write("""#!/usr/bin/env python3
import json, os, sys
renewed = False
for line in sys.stdin:
    msg = json.loads(line)
    out = {"id": msg.get("id")}
    if msg.get("method") == "account/read":
        renewed = msg["params"] == {"refreshToken": True} and not os.environ.get("NEVER_RENEWS")
        out["result"] = {"account": None}
    elif msg.get("method") == "account/rateLimits/read" and not renewed:
        out["error"] = {"message": "failed to fetch codex rate limits: 401 Unauthorized; code token_expired"}
    elif msg.get("method") == "account/rateLimits/read":
        out["result"] = {"rateLimits": {"primary": {"usedPercent": 25, "windowDurationMins": 10080}}}
    elif msg.get("method") != "initialize":
        continue
    print(json.dumps(out), flush=True)
""")
        os.chmod(f"{fake}/codex", 0o755)
        saved = os.environ["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", saved)
        os.environ["PATH"] = f"{fake}:{saved}"
        self.assertEqual([(p.name, p.left) for p in b.codex("personal", NOW)], [("7d", 75.0)])
        stuck = b.child_env
        self.addCleanup(setattr, b, "child_env", stuck)
        b.child_env = lambda extra: {**stuck(extra), "NEVER_RENEWS": "1"}
        got = b.codex("personal", NOW)
        self.assertEqual(got, "error: codex 401 token_expired, not renewed: run "
                              "`CODEX_HOME=~/.codex-personal codex login`")

    def test_a_long_codex_error_keeps_its_status_and_code_and_drops_the_body(self):
        err = ("failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage failed: 403 Forbidden; "
               'content-type=application/json; body={"error": {"message": "secret words", "code": "account_suspended"}}')
        self.assertEqual(b.parse_codex({"error": {"message": err}}),
                         "error: failed to fetch codex rate limits: 403 Forbidden (account_suspended)")
        self.assertEqual(b.parse_codex({"error": {"message": "x" * 100}}), "error: " + "x" * 80)

    def test_a_weekly_only_codex_plan_is_paced_without_a_short_window(self):
        week_only = b.parse_codex({"result": {"rateLimits": {"primary": {
            "usedPercent": 10, "windowDurationMins": 10080, "resetsAt": int((NOW + timedelta(days=1)).timestamp())}}}})
        old = {"d5": 100, "dw": 15, "w": 86400}  # learned on a plan that had a 1d window
        self.assertIsNone(b.window_week(week_only))
        self.assertIsNone(b.surge(week_only, NOW, b.ratio_of(old, week_only)))
        self.assertEqual(b.learn_ratio(week_only, week_only, old), old)
        self.assertEqual(b.judge("codex:personal", week_only, NOW)[0], "ok")

    def test_a_codex_that_never_answers_reads_as_a_timeout_not_as_no_limits(self):
        os.makedirs(f"{self.tmp}/.codex-personal")
        fake = f"{self.tmp}/bin"
        os.makedirs(fake, exist_ok=True)
        with open(f"{fake}/codex", "w") as f:
            f.write("#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
        os.chmod(f"{fake}/codex", 0o755)
        saved = os.environ["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", saved)
        os.environ["PATH"] = f"{fake}:{saved}"
        timeout = b.PROBE_TIMEOUT
        self.addCleanup(setattr, b, "PROBE_TIMEOUT", timeout)
        b.PROBE_TIMEOUT = 1
        self.assertEqual(b.collect("codex:personal", NOW), "error: codex did not answer in time")

    def test_a_shared_reading_under_the_reuse_age_is_not_taken_again(self):
        t, asked = "claude:personal2", []
        saved = b.collect
        self.addCleanup(setattr, b, "collect", saved)
        b.collect = lambda t, now: asked.append(t) or [week(80, timedelta(days=6))]
        b.readings([t], NOW, probe_shared=[t], reuse=30)
        self.assertEqual(len(asked), 1)
        b.readings([t], NOW + timedelta(seconds=29), probe_shared=[t], reuse=30)
        self.assertEqual(len(asked), 1, "under 30 s: used again")
        b.readings([t], NOW + timedelta(seconds=31), probe_shared=[t], reuse=30)
        self.assertEqual(len(asked), 2, "older: read afresh")
        b.readings([t], NOW + timedelta(seconds=32), probe_shared=[t])
        self.assertEqual(len(asked), 3, "no reuse asked: always read")
        b.readings([t], NOW + timedelta(seconds=100), probe_shared=[t], reuse=b.SHARED_PROBE_MAX_AGE)
        self.assertEqual(len(asked), 3, "the pick's window is the display's stale age")
        b.readings([t], NOW + timedelta(seconds=32 + b.SHARED_PROBE_MAX_AGE + 1), probe_shared=[t],
                   reuse=b.SHARED_PROBE_MAX_AGE)
        self.assertEqual(len(asked), 4)
        late = NOW + timedelta(seconds=32 + 2 * b.SHARED_PROBE_MAX_AGE + 5)  # its last read is then over the age
        self.assertEqual(b.rows([t], late)[0]["verdict"], "stale")

    def test_a_voided_or_failed_shared_reading_is_never_reused(self):
        t, asked = "claude:personal2", []
        saved = b.collect
        self.addCleanup(setattr, b, "collect", saved)
        got = [[week(80, timedelta(days=6))]]
        b.collect = lambda t, now: asked.append(t) or got[0]
        b.readings([t], NOW, probe_shared=[t], reuse=30)
        b.invalidate(t)  # a run hit its quota
        b.readings([t], NOW + timedelta(seconds=5), probe_shared=[t], reuse=30)
        self.assertEqual(len(asked), 2)
        got[0] = "error: TimeoutError"
        b.readings([t], NOW + timedelta(seconds=60), probe_shared=[t], reuse=30)
        b.readings([t], NOW + timedelta(seconds=70), probe_shared=[t], reuse=30)
        self.assertEqual(len(asked), 4, "an error is read again")
        got[0] = "logged out: run /login"
        b.readings([t], NOW + timedelta(seconds=200), probe_shared=[t], reuse=30)
        b.readings([t], NOW + timedelta(seconds=210), probe_shared=[t], reuse=30)
        self.assertEqual(len(asked), 5, "a login problem inside the window is not asked twice")


class Parsers(unittest.TestCase):
    def test_agy(self):
        pools = b.parse_agy(fixture("agy-usage.tsv"))
        self.assertEqual([p.name for p in pools], ["Gemini week", "Gemini 5h", "Claude/GPT week", "Claude/GPT 5h"])
        self.assertEqual([p.window for p in pools], [b.WEEK, b.H5, b.WEEK, b.H5])

    def test_agy_reset_times_are_read_as_utc(self):
        for text in ("2026-12-20T14:00:00+02:00", "2026-12-20T12:00:00Z", "2026-12-20T12:00:00"):  # none: UTC
            pool, = b.parse_agy(f"Gemini Models\tWeekly Limit Remaining\t40%\t{text}\n")
            self.assertEqual(pool.reset, datetime(2026, 12, 20, 12, tzinfo=timezone.utc), text)
            self.assertEqual(pool.reset.utcoffset(), timedelta(0), text)

    def test_agy_a_pool_line_of_an_unknown_shape_fails_the_whole_reading(self):
        # a 5-field "Five Hour" line must not drop that pool and leave the weekly one reading as room
        lines = fixture("agy-usage.tsv").splitlines()
        lines[1] = lines[1].replace("\t0%", "\textra\t0%")
        out = b.parse_agy("\n".join(lines) + "\n")
        self.assertIsInstance(out, str)
        self.assertTrue(out.startswith("error: no usage figures"))

    def test_a_partial_or_changed_reading_is_not_room(self):
        weekly = "Gemini Models\tWeekly Limit Remaining\t73%\t2026-12-01T15:55:09Z\n"
        for line in ("Gemini Models\tFive Hour", "Gemini Models\tFive Hour Limit Remaining\t\t",
                     "Gemini Models\tFive Hour Limit Remaining\t0\t", "Gemini Models\t5-Hour Limit Remaining\t3%\t",
                     "Gemini Models\tFive Hour Limit Remaining\tnan%\t"):
            with self.subTest(line):
                self.assertIsInstance(b.parse_agy(weekly + line + "\n"), str)
        own = {"limitName": "x", "primary": {"windowDurationMins": 300, "usedPercent": 1}}
        for main in (None, {"primary": None, "secondary": None}):
            with self.subTest(main=main):
                self.assertIsInstance(b.parse_codex({"result": {"rateLimitsByLimitId": {"codex": main, "x": own}}}), str)

    def test_agy_a_pool_line_cut_to_three_fields_fails_the_reading(self):
        # even a "disabled" pool must keep its trailing tab; a line that lost it is a shape change, not a pool to skip
        out = "Gemini Models\tFive Hour Limit Remaining\tdisabled\nGemini Models\tWeekly Limit Remaining\t73%\t2026-12-01T15:55:09Z\n"
        self.assertTrue(b.parse_agy(out).startswith("error: no usage figures"))

    def test_agy_live_case_is_blocked_on_its_5h_pool(self):
        pools = [p for p in b.parse_agy(fixture("agy-usage.tsv")) if b.routed("agy", p)]
        verdict, _, why = b.assess(pools, NOW)
        self.assertEqual(verdict, "blocked")
        self.assertIn("Gemini 5h", why)

    def test_agy_unstarted_pools_and_kick(self):
        pools = b.parse_agy(fixture("agy-usage.tsv"))
        self.assertEqual([p.name for p in pools if b.unstarted(p, NOW)], ["Claude/GPT week", "Claude/GPT 5h"])
        self.assertFalse(b.kicks("agy", pools, NOW))  # the Gemini target: its own week is running
        self.assertTrue(b.kicks("agy", pools, NOW, family="claude"))  # agy-claude's has not started
        gem = b.Pool("Gemini week", 100, b.WEEK, NOW + b.WEEK)
        self.assertTrue(b.kicks("agy", [gem], NOW))
        self.assertFalse(b.kicks("codex", [gem], NOW))
        self.assertFalse(b.kicks("agy", [b.Pool("Gemini 5h", 100, b.H5, NOW + b.H5)], NOW))  # weekly only
        self.assertFalse(b.kicks("agy", [gem, b.Pool("Gemini 5h", 0, b.H5, None)], NOW))  # spent: the request would fail

    def test_agy_blank_reset_is_an_unstarted_pool(self):
        pools = b.parse_agy(fixture("agy-usage-blank.tsv"), now=NOW)  # agy prints no time until a window's first use
        self.assertEqual([p.name for p in pools], ["Gemini week", "Claude/GPT week", "Claude/GPT 5h"])
        self.assertEqual([p.name for p in pools if b.unstarted(p, NOW)], ["Claude/GPT week", "Claude/GPT 5h"])
        self.assertTrue(b.kicks("agy", pools, NOW, family="claude"))
        full = [p for p in pools if p.name == "Claude/GPT week"][0]
        self.assertEqual(full.reset, NOW + b.WEEK)
        mixed = b.parse_agy("Gemini Models\tFive Hour Limit Remaining\t2%\t\n"
                            "Gemini Models\tWeekly Limit Remaining\t90%\t2026-12-01T15:55:09Z\n", now=NOW)
        self.assertEqual(b.judge_reading("agy:personal", mixed, NOW)[0], "blocked")
        self.assertIsNone(mixed[0].reset)
        spent = b.parse_agy("A\tFive Hour Limit Remaining\t0%\t\nB\tWeekly Limit Remaining\t100%\t\n", now=NOW)
        self.assertEqual(b.assess(spent, NOW)[0], "blocked")  # nothing left with no time is still nothing left

    def test_agy_logged_out(self):
        with unittest.mock.patch.object(b.sys, "platform", "linux"):  # a Mac adds the file token store (tested below)
            hint = b.parse_agy(fixture("agy-loggedout.txt"), "personal2")
        self.assertTrue(hint.startswith("logged out"))
        self.assertIn("DBUS_SESSION_BUS_ADDRESS=unix:path=/dev/null agy --gemini_dir=$HOME/.gemini-per2", hint)

    def test_agy_personal2_env_has_no_keyring_and_a_file_token_store_on_a_mac(self):
        for platform, want in (("darwin", "1"), ("linux", None)):
            with unittest.mock.patch.object(b.sys, "platform", platform):
                env = b.agy_env("personal2")
                self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/dev/null")
                self.assertEqual(env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"), want, platform)
                self.assertNotIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", b.agy_env("personal"))
                hint = b.parse_agy(fixture("agy-loggedout.txt"), "personal2")
                self.assertEqual("AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1" in hint, platform == "darwin")

    def test_codex_30_day_window(self):
        pools = b.parse_codex(json.loads(fixture("codex-ratelimits.json")))
        self.assertEqual(len(pools), 1)
        self.assertEqual((pools[0].name, pools[0].left, pools[0].window), ("30d", 0.0, timedelta(days=30)))

    def test_codex_api_key(self):
        reply = {"error": {"message": "chatgpt authentication required to read rate limits"}}
        self.assertTrue(b.parse_codex(reply).startswith("no usage source"))

    def test_codex_model_limit_does_not_block_the_target(self):
        reply = {"result": {"rateLimitsByLimitId": {"codex": {"primary": {
            "usedPercent": 10, "windowDurationMins": 43200, "resetsAt": 1795716627}}, "x": {"limitName": "gpt-x",
            "primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1795716627}}}}}
        pools = b.parse_codex(reply)
        self.assertEqual([p.name for p in pools if b.routed("codex", p)], ["30d"])
        self.assertEqual(pools[1].name, "gpt-x 7d")

    def test_claude_probe_weekly_only(self):
        (p,) = b.parse_claude_probe(fixture("claude-probe.jsonl"))
        self.assertEqual((p.name, round(p.left), p.window, p.model), ("week", 78, b.WEEK, None))
        self.assertEqual(p.reset, datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc))

    def test_claude_probe_5h_and_model_windows(self):
        pools = b.parse_claude_probe(fixture("claude-probe-5h.jsonl"))
        self.assertEqual([(p.name, round(p.left), p.window, p.model) for p in pools],
                         [("session 5h", 17, b.H5, None), ("week", 60, b.WEEK, None), ("week opus", 10, b.WEEK, "opus")])
        self.assertEqual([p.name for p in pools if b.routed("claude", p)], ["session 5h", "week"])

    def test_a_reset_time_of_zero_is_no_reset_time_not_the_epoch(self):
        """resetsAt 0 would otherwise stay the int 0 and, after the cache round trip, become 1970."""
        rl = '{"type":"rate_limit_event","rate_limit_info":{"unifiedWindows":%s}}'
        (p,) = b.parse_claude_probe(rl % '{"seven_day":{"utilization":0.1,"resetsAt":0}}')
        self.assertIsNone(p.reset)
        self.assertIsNone(b.from_json(b.to_json([p]))[0].reset)
        (q,) = b.parse_codex({"result": {"rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": 0}}}}})
        self.assertIsNone(q.reset)
        cached = {"name": "week", "left": 20, "window": b.WEEK.total_seconds(), "model": None}
        for entry in ({**cached, "reset": 0}, {**cached, "reset": None}, cached):  # 0: written by the old parsers
            (c,) = b.from_json([entry])
            self.assertIsNone(c.reset)
            self.assertEqual(b.fresh(c, NOW).left, 20)  # not taken for a window long past, so full again

    def test_a_lapse_reason_keeps_the_reset_expiry_it_used(self):
        pools = [b.Pool("week", 30, b.WEEK, NOW + timedelta(days=3)), b.Pool("5h", 100, b.H5, NOW + timedelta(hours=4))]
        expiry = NOW + timedelta(hours=5)  # a launch compares with this, not with a second read
        with unittest.mock.patch.object(b, "reset_lapse", return_value=expiry), \
                unittest.mock.patch.object(b, "reset_extra", return_value=50.0):
            why = b.judge("claude:personal2", pools, NOW)[2]
        self.assertEqual(b.lapse_of(why), b.Lapse(100, True, expiry))
        with unittest.mock.patch.object(b, "reset_lapse", return_value=None), \
                unittest.mock.patch.object(b, "reset_extra", return_value=0.0):
            self.assertIsNone(b.lapse_of(b.judge("claude:personal2", pools, NOW)[2]))

    def test_claude_probe_fails_closed_on_anything_odd(self):
        rl = '{"type":"rate_limit_event","rate_limit_info":{"unifiedWindows":%s}}'
        week_ok = '{"seven_day":{"utilization":0.1,"resetsAt":1796720400}}'
        err = '{"type":"result","is_error":true,"result":"API Error: 500"}'
        self.assertTrue(b.parse_claude_probe(rl % week_ok + "\n" + err).startswith("error"))
        null5h = '{"seven_day":{"utilization":0.1,"resetsAt":1796720400},"five_hour":{"utilization":null}}'
        self.assertTrue(b.parse_claude_probe(rl % null5h).startswith("error"))
        bare_err = '{"type":"result","is_error":true}'
        self.assertTrue(b.parse_claude_probe(rl % week_ok + "\n" + bare_err).startswith("error"))
        nan = '{"seven_day":{"utilization":NaN,"resetsAt":1796720400}}'
        self.assertTrue(b.parse_claude_probe(rl % nan).startswith("error"))
        rejected = '{"seven_day":{"utilization":0.5,"resetsAt":1796720400,"status":"rejected"}}'
        (p,) = b.parse_claude_probe(rl % rejected)
        self.assertEqual(p.left, 0)
        # At its limit claude may also report an error result: the rejected window is still the reading
        limit_err = '{"type":"result","is_error":true,"result":"You\'ve hit your limit"}'
        (p,) = b.parse_claude_probe(rl % rejected + "\n" + limit_err)
        self.assertEqual((p.left, p.name), (0, "week"))
        self.assertTrue(b.parse_claude_probe(limit_err).startswith("error"))  # an error with no windows stays one

    def test_claude_probe_failures(self):
        self.assertTrue(b.parse_claude_probe(fixture("claude-probe-loggedout.jsonl")).startswith("logged out"))
        self.assertTrue(b.parse_claude_probe("").startswith("error"))
        self.assertTrue(b.parse_claude_probe('{"type":"result","is_error":true,"result":"API Error: 529"}')
                        .startswith("error: API Error"))
        # personal2 is optional: with no home here it is not set up, and no probe runs
        home, b.HOME = b.HOME, tempfile.mkdtemp()  # a machine that has a real ~/.claude-per2 must not probe it here
        try:
            self.assertEqual(b.claude("personal2", NOW), "not set up (~/.claude-per2 missing)")
        finally:
            shutil.rmtree(b.HOME)
            b.HOME = home


class AgyClaude(unittest.TestCase):
    def test_runs_on_agy_and_is_judged_by_its_claude_pools(self):
        t = b.TARGETS["agy-claude:personal"]
        self.assertEqual((t.tool, t.account, t.family, t.group), ("agy", "personal", "claude", "personal"))
        gem = b.Pool("Gemini week", 31.0, timedelta(days=7), None)
        cl = b.Pool("Claude/GPT week", 100.0, timedelta(days=7), None)
        self.assertEqual([p.name for p in (gem, cl) if b.routed("agy", p, "claude")], ["Claude/GPT week"])
        self.assertEqual([p.name for p in (gem, cl) if b.routed("agy", p)], ["Gemini week"])

    def test_the_other_persons_claude_pool_is_read_only_and_shares_their_login(self):
        t = b.TARGETS["agy-claude:personal2"]
        self.assertEqual((t.tool, t.account, t.family, t.group, t.other, t.shared),
                         ("agy", "personal2", "claude", "personal", True, False))
        self.assertEqual(b.login_of(t.id), "agy:personal2")
        self.assertEqual(b.login_of("agy-claude:personal"), "agy:personal")
        self.assertEqual([b.borrowed(x) for x in (t.id, "agy:personal2", "claude:personal2")], [True, False, False])

    def test_a_row_holds_only_the_pools_its_target_draws_on(self):
        """agy and agy-claude share a login and its reading, not pools; a single-model limit stays."""
        read = [b.Pool(n, 41.0, b.WEEK, None, m) for n, m in (("Gemini week", None), ("Claude/GPT week", None), ("week opus", "opus"))]
        want = {"agy:personal": ["Gemini week", "week opus"], "agy-claude:personal": ["Claude/GPT week", "week opus"],
                "claude:personal": ["Gemini week", "Claude/GPT week", "week opus"]}
        with unittest.mock.patch.object(b, "readings", lambda ts, *a: {t: (read, 5) for t in ts}):
            self.assertEqual({x["target"]: [p.name for p in x["pools"]] for x in b.rows(list(want), NOW)}, want)

    def test_an_unstarted_pool_with_a_zero_reset_survives_the_cache(self):
        now = datetime.now(timezone.utc)
        cl = b.Pool("Claude/GPT week", 100.0, timedelta(days=7), datetime.fromtimestamp(0, timezone.utc))
        back = b.from_json(json.loads(json.dumps(b.to_json([cl]))))
        self.assertEqual(b.judge("agy-claude:personal", back, now)[0], "ok")

    def test_no_claude_pool_read_means_no_run(self):
        gem = b.Pool("Gemini week", 31.0, timedelta(days=7), None)
        self.assertEqual(b.judge("agy-claude:personal", [gem], datetime.now(timezone.utc))[0],
                         "no Claude/GPT pool reported")
        self.assertEqual(b.TARGETS["agy-claude:personal"].kind, "agy-claude")

class Pacing(unittest.TestCase):
    def test_capacity_counts_partial_windows_and_keeps_the_learned_ratio(self):
        w = week(95, 6 * b.DAY)
        for short in ([], [five(100, 5 * H)], [five(100, 4 * H)], [five(0, -H)]):
            pools = short + [w]
            pace = b.pacing(w, pools, NOW, 3)
            self.assertEqual((pace["state"], pace["lost"], pace["estimated"]), ("lapsing", 8, False))
            self.assertEqual(pace["detail"], "8% can no longer be used before the reset")
            faster = b.pacing(w, pools, NOW, 8)
            self.assertEqual(faster["state"], "behind")
        self.assertAlmostEqual(pace["marker_left"], b.SURGE_AT * 3 * 28.8 * .95)
        self.assertAlmostEqual(pace["target_used"], 100 - pace["marker_left"])

    def test_a_partly_fitting_last_window_counts_whole(self):
        w = week(95, 6 * b.DAY)
        self.assertEqual(b.pacing(w, [five(100, 2 * H), w], NOW, 3)["lost"], 5)
        self.assertEqual(b.pacing(w, [day(50, 2 * H), w], NOW, 8)["lost"], 43)
        self.assertEqual(b.pacing(w, [day(50, 2 * H), w], NOW, None)["lost"], 0)

    def test_any_empty_account_limit_wins(self):
        w = week(0, H)
        month = b.Pool("month", 90, 30 * b.DAY, NOW + 2 * b.DAY)
        for spent in (w, five(0, H), day(0, H)):
            pools = [spent, month]
            self.assertEqual(b.account_pacing((p, b.pacing(p, pools, NOW, None)) for p in pools)["level"], "blocked")
        month.left = 0
        w.left = 7
        self.assertEqual(b.account_pacing((p, b.pacing(p, pools, NOW, None)) for p in pools)["level"], "blocked")

    def test_short_window_capacity_is_weekly(self):
        month = b.Pool("month", 90, 30 * b.DAY, NOW + 3 * b.DAY)
        pools = [five(50, H), week(40, 3 * b.DAY), month]
        for k in (None, 3):
            pace = b.pacing(month, pools, NOW, k)
            self.assertEqual((pace["lost"], pace["estimated"], pace["target_used"]), (0, False, 90))

    def test_estimated_margin_after_parsing_claude_usage(self):
        for used, state in ((0.68, "lapsing"), (0.68001, "behind")):
            window = {"utilization": used, "resetsAt": (NOW + 15 * H).timestamp()}
            w, = b.parse_claude_probe(json.dumps({"type": "rate_limit_event",
                "rate_limit_info": {"unifiedWindows": {"seven_day": window}}}))
            self.assertEqual(b.pacing(w, [w], NOW, None)["state"], state)

    def test_open_room_and_estimate_margin(self):
        w = week(11, H)
        short = five(50, 2 * H)
        self.assertEqual(b.pacing(w, [short, w], NOW, 8)["lost"], 7)
        for left, state in ((15, "behind"), (16, "lapsing")):
            w = week(left, H)
            pace = b.pacing(w, [w], NOW, None)
            self.assertTrue(pace["estimated"])
            self.assertEqual((pace["state"], pace["lost"]), (state, left - 8))

    def test_certain_loss_requires_a_spent_window(self):
        w = week(40, H)
        for other in (day(0, H), five(0, 2 * H), b.Pool("month", 0, 30 * b.DAY, NOW + b.DAY)):
            self.assertEqual(b.pacing(w, [other, w], NOW, None)["lost"], 40)
            self.assertEqual(b.pacing(w, [other, w], NOW, None)["state"], "lapsing")
        self.assertEqual(b.pacing(w, [day(4, 2 * H), w], NOW, None)["lost"], 0)
        self.assertEqual(b.pacing(w, [day(0, H / 2), w], NOW, None)["lost"], 0)

    def test_no_short_limit_and_excluded_pools(self):
        for size in (b.DAY, b.WEEK, 30 * b.DAY):
            p = b.Pool("budget", 95, size, NOW + H)
            pace = b.pacing(p, [p], NOW, 3)
            self.assertEqual((pace["state"], pace["lost"], pace["estimated"]), ("behind", 0, False))
        for p in (b.Pool("week opus", 80, b.WEEK, NOW + H, "opus"), five(10, H)):
            self.assertIsNone(b.pacing(p, [p], NOW, None))
        for p in (b.Pool("week", 80, b.WEEK, None), week(None, H)):
            self.assertIsNone(b.pacing(p, [p], NOW, None))
        self.assertEqual(b.pacing(week(100, b.WEEK), [], NOW, 3)["state"], "unstarted")
        self.assertEqual(b.pacing(week(1, H / 6), [], NOW, 3)["state"], "behind")
        self.assertIsNone(b.surge([week(90, H / 6)], NOW, 3))


class Surge(unittest.TestCase):
    """Use it or lose it: a week that only hard use of its remaining 5h windows can spend."""

    def test_most_of_a_week_left_a_day_before_reset_surges(self):
        # 72% left, 45h to reset, no window open: ~8.5 windows x 15% ~ 128% spendable; 72 > 0.5 * 128
        self.assertIn("surge", b.surge([week(72, timedelta(hours=45))], NOW, 15))
        self.assertIsNone(b.surge([week(60, timedelta(hours=45))], NOW, 15))
        self.assertIsNone(b.surge([week(72, timedelta(hours=45))], NOW, None), "no ratio: no surge")

    def test_hysteresis_keeps_a_surge_until_well_spent(self):
        on = (NOW + timedelta(hours=45)).timestamp()  # the reset of the week that surged
        self.assertIsNone(b.surge([week(40, timedelta(hours=45))], NOW, 15))
        self.assertIsNotNone(b.surge([week(40, timedelta(hours=45))], NOW, 15, was=on))
        self.assertIsNone(b.surge([week(30, timedelta(hours=45))], NOW, 15, was=on))
        self.assertIsNone(b.surge([week(40, timedelta(hours=45))], NOW, 15, was=on - b.WEEK.total_seconds()),
                          "a surge last week is not this week's")

    def test_a_lapsed_week_never_surges(self):  # a read then would start the owner's next week
        self.assertIsNone(b.surge([week(90, -timedelta(hours=1))], NOW, 15))
        self.assertIsNone(b.surge([week(90, timedelta(minutes=10))], NOW, 15), "too close to the reset")

    def test_an_open_window_counts_only_what_is_left_of_it(self):
        pools = [five(10, timedelta(hours=4)), week(40, timedelta(hours=9))]
        # 0.05 of this window + 0.95 of the 5h after it: ~15% spendable, 40% left
        self.assertIsNotNone(b.surge(pools, NOW, 15))

    def test_week_use_counts_when_the_5h_figure_did_not_move(self):
        prev = [five(60, 2 * H), week(50, timedelta(days=4))]
        cur = [five(60, 2 * H), week(49, timedelta(days=4))]  # whole percents: the week ticked, the window did not
        self.assertEqual(b.learn_ratio(prev, cur, {"d5": 40, "dw": 4}), {"d5": 40, "dw": 5})

    def test_ratio_learned_within_a_window_and_from_a_new_one(self):
        prev = [five(80, timedelta(hours=3)), week(70, timedelta(days=2))]
        cur = [five(50, timedelta(hours=3)), week(65.5, timedelta(days=2))]
        self.assertEqual(b.learn_ratio(prev, cur, {"on": True}), {"on": True, "d5": 30, "dw": 4.5})
        idle = [week(70, timedelta(days=2))]
        opened = [five(60, timedelta(hours=4, minutes=30)), week(64, timedelta(days=2))]
        at = (NOW - timedelta(hours=1)).timestamp()
        self.assertEqual(b.learn_ratio(idle, opened, {}, at), {"d5": 40, "dw": 6})
        self.assertEqual(b.learn_ratio(idle, opened, {}, NOW.timestamp()), {}, "window opened before the reading")
        self.assertEqual(b.learn_ratio(idle, opened, {}, (NOW - timedelta(hours=6)).timestamp()), {},
                         "a whole window may have come and gone in between")
        self.assertEqual(b.learn_ratio(prev, [five(0, timedelta(hours=3)), week(60, timedelta(days=2))], {}), {},
                         "a spent window under-counts")
        self.assertEqual(b.learn_ratio(prev, [cur[0], week(65, timedelta(days=3))], {}), {}, "another week")

    def test_ratio_needs_enough_use_and_stays_in_bounds(self):
        self.assertIsNone(b.ratio_of({"d5": 30, "dw": 9}), "too little use seen")
        self.assertEqual(b.ratio_of({"d5": 100, "dw": 12}), 12.0)
        self.assertIsNone(b.ratio_of({"d5": 100, "dw": 70}))
        self.assertIsNone(b.ratio_of(None))

    def test_judge_says_surge_except_for_the_callers_own_account(self):
        pools, learned = [week(72, timedelta(hours=45))], {"d5": 100, "dw": 15}
        self.assertEqual(b.judge("claude:personal2", pools, NOW, None, learned)[0] != "surge", True, "another person's never")
        self.assertEqual(b.judge("codex:personal", pools, NOW, None, learned)[0], "surge")
        self.assertNotEqual(b.judge("codex:personal", pools, NOW, "codex:personal", learned)[0], "surge")
        self.assertNotEqual(b.judge(b.ANCHOR, pools, NOW, None, learned)[0], "surge", "the anchor is the last resort, never first")

    def test_a_surge_beats_the_pace_hold(self):
        held = [five(80, timedelta(hours=2)), week(30, timedelta(hours=100))]
        self.assertEqual(b.assess(held, NOW)[0], "hold")
        self.assertEqual(b.assess(held, NOW, floor=5, surging=True)[0], "ok")

    def test_another_persons_account_never_surges(self):
        gemini = b.Pool("Gemini week", 72, b.WEEK, NOW + timedelta(hours=45))
        for t, pool in (("claude:personal2", week(72, timedelta(hours=45))), ("agy:personal2", gemini)):
            self.assertNotEqual(b.judge(t, [pool], NOW, None, {"d5": 100, "dw": 15})[0], "surge", t)


class Spare(unittest.TestCase):
    """Whether a run should try the shared account first, from its cached reading alone."""

    def setUp(self):
        saved = b.available, b.caller, b.unmade
        self.addCleanup(lambda: (setattr(b, "available", saved[0]), setattr(b, "caller", saved[1]),
                                 setattr(b, "unmade", saved[2])))
        b.available, b.unmade = (lambda t: True), (lambda t: False)
        b.caller = lambda: ("claude", "claude:personal")

    def can(self, pools, now=NOW, **extra):
        c = {"at": NOW.timestamp(), "pools": b.to_json(pools), **extra}
        return b.spare_possible("claude:personal2", c, now)

    def test_early_in_the_week_and_inside_the_share(self):
        self.assertFalse(b.spare_possible("claude:personal2", None, NOW), "never read: its reset day is unknown")
        c = {"at": NOW.timestamp(), "pools": "error: timed out"}
        self.assertFalse(b.spare_possible("claude:personal2", c, NOW), "nor after only failed reads")
        self.assertTrue(self.can([week(90, timedelta(days=6))]))
        self.assertTrue(self.can([five(10, 2 * H), week(90, timedelta(days=6))]), "a cached 5h window: read again")
        self.assertFalse(self.can([week(40, timedelta(days=6))]), "past its share so far")
        self.assertTrue(self.can([week(60, timedelta(days=6))], NOW + timedelta(days=3)), "the line has grown")
        self.assertTrue(self.can([week(90, timedelta(hours=45))]), "quiet late in its week: spare")
        self.assertFalse(self.can([week(12, timedelta(hours=45))]), "past the owner's share")
        self.assertTrue(self.can([week(20, -H)]), "a new week")
        self.assertFalse(self.can([week(90, timedelta(days=6))], hold_until=NOW.timestamp() + 60))

    def test_the_hint_needs_a_runs_reading_with_room_in_it(self):
        def hint(pools, now=NOW, by_run=True):
            c = {"at": NOW.timestamp(), "pools": b.to_json(pools), **({"by_run": True} if by_run else {})}
            return b.spare_hint("claude:personal2", c, now)

        early = week(90, timedelta(days=2))  # 10% used five days in: behind the line
        self.assertTrue(hint([early]))
        self.assertFalse(hint([week(80, timedelta(days=6))]), "open to personal content only: no hint")
        self.assertFalse(hint([early], by_run=False), "left by an older version's budget or nudge")
        self.assertFalse(hint([five(30, 2 * H), early]), "its window is full enough: a run would refuse it")
        self.assertTrue(hint([five(30, 2 * H), early], NOW + 3 * H), "that window has rolled over")
        self.assertFalse(hint("error: You've hit your 5-hour limit"))
        self.assertFalse(hint([week(1, timedelta(days=6))], NOW + timedelta(days=7)), "a week no one has read")
        self.assertFalse(b.spare_hint("claude:personal2", None, NOW))

    def test_only_a_shared_account_usable_here_that_is_not_the_callers(self):
        pools = {"at": NOW.timestamp(), "pools": b.to_json([week(80, timedelta(days=6))])}
        for t in ("claude:personal", "agy:personal2"):
            self.assertFalse(b.spare_possible(t, pools, NOW), t)
        b.caller = lambda: ("claude", "claude:personal2")
        self.assertFalse(b.spare_possible("claude:personal2", pools, NOW), "the caller's own account")
        b.caller = lambda: ("claude", "claude:personal")
        b.unmade = lambda t: True
        self.assertFalse(b.spare_possible("claude:personal2", None, NOW), "no home here")
        b.unmade = lambda t: False
        b.available = lambda t: False
        self.assertFalse(b.spare_possible("claude:personal2", pools, NOW), "work machine")


class Recorded(unittest.TestCase):
    """The owner's figure for an org-billed account (`delegate used`)."""

    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.addCleanup(setattr, b, "USED_FILE", b.USED_FILE)
        b.USED_FILE = os.path.join(d, "state", "used.json")
        self.at = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        self.reset = datetime(2027, 1, 1, tzinfo=timezone.utc)

    def record(self, used, target="codex:work"):
        b.save_used(target, {"used": used, "at": self.at.timestamp(), "reset": self.reset.timestamp()})

    def judged(self, now):
        return b.judge("codex:work", "no usage source: API-key auth", now)

    def test_a_figures_file_that_cannot_be_read_is_none_to_readers_and_never_rewritten(self):
        self.record(60)
        path = b.USED_FILE
        for bad in ("{bad", "", "[1]", "nope", '{"a": null, "a": {"used": 1}}'):
            with open(path, "w") as f:
                f.write(bad)
            if "twice" not in bad and '"a": null' not in bad:  # a repeated key is read (the last one) but never rewritten
                self.assertEqual(b.load_used(), {}, bad)
            with self.assertRaises(b.UsedUnreadable):
                b.load_used(strict=True)
            for write in (lambda: self.record(10), lambda: b.save_used_many({"work": None}),
                          lambda: b.save_week("codex:work", {"used": 5, "at": 1, "reset": 2}),
                          lambda: b.save_month({"used": 5, "at": 1, "reset": 2})):
                with self.assertRaises(b.UsedUnreadable, msg=bad):
                    write()
                with open(path) as f:
                    self.assertEqual(f.read(), bad)
        os.remove(path)
        self.assertEqual(b.load_used(strict=True), {})  # none yet is not a broken file

    def test_ahead_of_the_month_holds_and_stays_held_until_the_reset(self):
        self.record(60)
        for now in (self.at, self.at + timedelta(days=15), self.reset - H):
            verdict, r, why = self.judged(now)
            self.assertEqual(verdict, "hold", now)
            self.assertAlmostEqual(r, 0.4 * 31 / 21.5, places=2)
        self.assertIn("budget 60% used", why)
        self.assertEqual(self.judged(self.reset)[:2], ("metered", None))

    def test_on_pace_ranks_as_no_figure_does_and_used_up_blocks(self):
        self.record(20)
        self.assertEqual(self.judged(self.at)[:2], ("metered", None))
        self.record(100)  # the shared budget is spent: phase 2, both work accounts run freely on their lowest models
        verdict, r, why = self.judged(self.at)
        self.assertEqual((verdict, r), ("metered", None))
        self.assertIn("lowest models only", why)
        b.save_used("codex:work", None)
        self.assertEqual(self.judged(self.at), ("metered", None, "no usage source: API-key auth"))

    def test_a_fresh_monthly_figure_far_under_the_line_is_spent_and_an_old_one_is_not(self):
        self.record(2)  # barely used at the start of the month: the even line is far ahead of it
        verdict, r, why = self.judged(self.at)
        self.assertEqual(verdict, "ok")
        self.assertGreater(r, 1.3)
        self.assertEqual(self.judged(self.at + timedelta(hours=b.RECORDED_FRESH_H + 1))[:2], ("metered", None))

    def test_figures_recorded_at_once_keep_each_other(self):
        # Two sessions record different accounts together: each reads the file before the other writes it.
        import threading
        load = b.load_used

        def slow_load(**kw):
            data = load(**kw)
            time.sleep(0.3)
            return data

        self.addCleanup(setattr, b, "load_used", load)
        b.load_used = slow_load
        threads = [threading.Thread(target=self.record, args=(10, t)) for t in ("codex:work", "claude:work")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(load()), ["claude:work", "codex:work"])

    def record_week(self, used, reset=None):
        reset = reset or self.at + timedelta(days=2)
        b.save_used("codex:work", {"used": used, "at": self.at.timestamp(), "reset": reset.timestamp(), "period": "week"})

    def test_a_weekly_figure_under_the_line_is_spent_while_fresh_and_is_ignored_when_old(self):
        self.record_week(40)  # 60% left with two days to go: far behind the even line
        verdict, r, why = self.judged(self.at)
        self.assertEqual(verdict, "ok")
        self.assertGreater(r, 1.5)
        self.assertIn("week's allowance 40% used", why)
        self.assertIn("under-used", why)
        old = self.judged(self.at + timedelta(hours=b.RECORDED_FRESH_H + 1))
        self.assertEqual(old[:2], ("metered", None))  # too old to promote an account
        self.assertIn("refresh it with `delegate used`", old[2])

    def test_a_weekly_figure_ahead_of_the_line_holds_and_one_on_it_ranks_as_no_figure(self):
        self.record_week(95, self.at + timedelta(days=5))  # only 5% left with five days to go
        self.assertEqual(self.judged(self.at)[0], "hold")
        line = b.total_line(2 / 7)  # two days into the week
        self.record_week(line, self.at + timedelta(days=5))
        self.assertEqual(self.judged(self.at)[:2], ("metered", None))

    def test_a_weekly_allowance_counts_beside_the_monthly_budget(self):
        self.record(20, "work")  # the month is on pace
        self.record_week(100)
        self.assertEqual(self.judged(self.at)[0], "blocked")
        self.assertIn("week's allowance 100% used", self.judged(self.at)[2])
        self.assertEqual(b.judge("claude:work", "no quota: Vertex", self.at)[:2], ("metered", None), "not its allowance")
        self.record_week(40)  # under-used with two days to go
        self.assertEqual(self.judged(self.at)[0], "ok")
        self.record(60, "work")  # the month now holds both accounts, whatever the week has left
        self.assertEqual(self.judged(self.at)[0], "hold")
        self.assertIn("budget 60% used", self.judged(self.at)[2])

    def test_a_weekly_allowance_past_its_reset_leaves_the_month_to_decide(self):
        self.record(60, "work")
        self.record_week(100, self.at + H)
        self.assertEqual(self.judged(self.at)[0], "blocked")
        self.assertEqual(self.judged(self.at + 2 * H)[0], "hold")

    def test_a_live_limit_already_reached_outranks_a_recorded_hold(self):
        self.record_week(95, self.at + timedelta(days=5))  # behind pace: a hold
        live = lambda left: [b.Pool("5h", left, b.H5, self.at + H), b.Pool("week", 50, b.WEEK, self.at + timedelta(days=5))]
        self.assertEqual(b.judge("codex:work", live(0), self.at)[0], "blocked")
        self.assertIn("week's allowance", b.judge("codex:work", live(90), self.at)[2], "else the recorded hold stands")

    def test_of_two_figures_that_both_say_spend_the_week_is_judged(self):
        self.record(5, "work")  # both under-used; the week lapses first
        self.record_week(40)
        self.assertEqual(b.recorded_entry("codex:work", self.at)["period"], "week")

    def test_of_two_holding_figures_the_slower_pace_is_judged(self):
        self.record(60, "work")
        self.record_week(95, self.at + timedelta(days=5))
        week = b.recorded("codex:work", self.at, b.load_used()["codex:work"])
        self.assertEqual(self.judged(self.at), week)

    def test_of_two_figures_that_both_say_spend_an_earlier_month_reset_wins(self):
        self.reset = self.at + timedelta(days=4)
        self.record(20, "work")
        self.record_week(5, self.at + timedelta(days=5))
        self.assertNotIn("period", b.recorded_entry("codex:work", self.at))

    def test_the_phase_comes_from_the_figure_being_judged(self):
        self.record(60, "work")  # what another session left; the caller read a spent budget a moment before
        spent = {"used": 100, "at": self.at.timestamp(), "reset": self.reset.timestamp()}
        self.assertIn("past the budget", b.recorded("codex:work", self.at, spent)[2])

    def test_a_figure_leaves_a_login_problem_and_other_accounts_alone(self):
        self.record(60)
        self.assertEqual(b.judge("codex:work", "logged out", self.at)[0], "logged out")
        self.assertEqual(b.judge("claude:work", "no quota: Vertex", self.at)[0], "hold", "one budget for both work accounts")
        self.assertEqual(b.judge("codex:personal", "no usage source", self.at)[0], "metered", "not a work account")

    def test_a_short_month_is_paced_the_same_east_of_utc(self):
        self.addCleanup(time.tzset)
        self.addCleanup(os.environ.__setitem__ if "TZ" in os.environ else os.environ.pop,
                        "TZ", os.environ.get("TZ"))
        os.environ["TZ"] = "Asia/Tokyo"
        time.tzset()
        self.at = datetime(2027, 2, 10, 12, 0, tzinfo=timezone.utc)
        self.reset = b.next_month(self.at)
        self.record(42)  # a 31-day window would call it on pace
        self.assertEqual(self.judged(self.at)[0], "hold")

    def test_month_arithmetic(self):
        self.assertEqual(b.month_before(datetime(2027, 3, 31)), datetime(2027, 2, 28))
        self.assertEqual(b.month_before(datetime(2027, 1, 1)), datetime(2026, 12, 1))
        self.assertEqual(b.next_month(datetime(2026, 12, 10, 12, tzinfo=timezone.utc)).date().isoformat(), "2027-01-01")


class WorkPool(unittest.TestCase):
    """claude:work and codex:work draw on one dollar budget: phase 1 routes to codex:work only, phase 2 (budget spent) to both,
    on their lowest model tiers."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        for name in ("USED_FILE", "WORK_POOL_FILE"):
            self.addCleanup(setattr, b, name, getattr(b, name))
        b.USED_FILE = os.path.join(self.d, "state", "used.json")
        b.WORK_POOL_FILE = os.path.join(self.d, "no-such-file.json")  # the shipped rule
        self.now = datetime.now(timezone.utc)
        self.reset = b.next_month(self.now)

    def spend(self, spent, budget=2000, **split):
        b.save_used("work", {"used": min(100, int(100 * spent / budget)), "at": self.now.timestamp(),
                             "reset": self.reset.timestamp(), "spent": spent, "budget": budget, **split})

    def config(self, obj):
        b.WORK_POOL_FILE = os.path.join(self.d, "work-pool.json")
        with open(b.WORK_POOL_FILE, "w") as f:
            json.dump(obj, f)

    def test_phase_1_routes_to_codex_work_only_and_a_name_still_works(self):
        self.assertEqual(b.work_phase(self.now), 1, "no figure: the budget is not known to be spent")
        self.assertEqual(b.group_targets("internal"), ["codex:work"])
        self.assertIn("codex:work", b.group_targets("open"))
        self.assertNotIn("claude:work", b.group_targets("open"))
        self.assertTrue(b.content_ok("claude:work", "internal"), "the data rule is unchanged, so a script naming it still runs")
        self.spend(1999.99)
        self.assertEqual(b.work_phase(self.now), 1)

    def test_phase_2_uses_both_accounts_on_their_lowest_tier(self):
        self.spend(2000, claude=400, codex=1600)
        self.assertEqual(b.work_phase(self.now), 2)
        self.assertEqual(sorted(t for t in b.group_targets("internal")), ["claude:work", "codex:work"])
        self.assertEqual((b.work_tier_cap("claude:work"), b.work_tier_cap("codex:work"), b.work_tier_cap("claude:personal")),
                         ("cheap", "cheap", None))
        import models
        self.assertEqual(models.tier_chain("claude:work", "top", (), self.now.timestamp()), ["haiku"], "Haiku only on work Claude")
        self.assertEqual(models.cap_of("claude:work"), "cheap")
        self.assertEqual(models.cap_of("codex:personal2"), "balanced", "a shared account keeps its own cap")
        for target in ("claude:work", "codex:work"):  # both on hold or blocked together would be wrong: it is unlimited now
            verdict, r, why = b.recorded(target, self.now)
            self.assertEqual((verdict, r), ("metered", None))
            self.assertIn("lowest models only", why)
        self.assertIn("$2,000 of $2,000; claude $400, codex $1,600", why)

    def test_no_cap_in_phase_1_and_the_phase_ends_at_the_month_reset(self):
        import models
        self.assertIsNone(b.work_tier_cap("codex:work"))
        self.assertEqual(models.tier_chain("claude:work", "top", (), self.now.timestamp())[0], "opus")
        self.spend(2500)
        self.assertEqual(b.work_phase(self.now), 2)
        self.assertEqual(b.work_phase(self.reset + timedelta(seconds=1)), 1, "a new month, a new budget")

    def test_a_read_quota_does_not_lift_the_pools_hold(self):
        self.now = self.now.replace(day=3)  # pinned early: near a month's end 95% spent is not ahead
        self.spend(1900)  # 95% spent early in the month: behind pace
        held = b.recorded("claude:work", self.now)
        self.assertEqual(held[0], "hold")
        pools = [b.Pool("week", 90, b.WEEK, self.now + timedelta(days=5))]
        self.assertEqual(b.judge("codex:work", pools, self.now)[0], "hold")
        self.assertNotEqual(b.judge("codex:personal", pools, self.now)[0], "hold")

    def test_a_config_with_an_infinite_budget_or_a_non_object_phase_map_warns_and_keeps_the_defaults(self):
        for text in ('{"budget_usd": 1e999}', '{"phases": []}', '{"budget_usd": 1e9}'):
            b.WORK_POOL_FILE = os.path.join(self.d, "w.json")
            with open(b.WORK_POOL_FILE, "w") as f:
                f.write(text)
            err = io.StringIO()
            b.WARNED.clear()
            with contextlib.redirect_stderr(err):
                self.assertEqual(b.work_config(), b.WORK_DEFAULT, text)
                self.assertEqual(b.work_config(), b.WORK_DEFAULT, text)
            self.assertEqual(err.getvalue().count("ignored"), 1, "said once, however often it is asked: " + text)

    def test_one_pool_is_paced_once_and_holds_both_accounts_together(self):
        self.spend(1200)  # 60% used early in the month
        self.assertEqual(b.recorded("codex:work", self.now)[0], b.recorded("claude:work", self.now)[0])

    def test_the_older_per_account_figure_is_the_pool(self):
        b.save_used("codex:work", {"used": 100, "at": self.now.timestamp(), "reset": self.reset.timestamp()})
        self.assertEqual(b.work_phase(self.now), 2)
        self.assertEqual(b.recorded("claude:work", self.now)[0], "metered")
        b.save_used("claude:work", {"used": 10, "at": self.now.timestamp() + 60, "reset": self.reset.timestamp()})
        self.assertEqual(b.work_phase(self.now), 1, "the newest one stands")

    def test_the_rule_is_config_not_code(self):
        self.config({"budget_usd": 500, "switch_at_pct": 80,
                     "phases": {"1": {"accounts": ["claude:work"]}, "2": {"accounts": ["codex:work"], "tiers": {"codex:work": ["balanced"]}}}})
        self.assertEqual(b.work_config()["budget_usd"], 500)
        self.assertEqual(b.group_targets("internal"), ["claude:work"])
        self.spend(400, budget=500)  # 80%
        self.assertEqual(b.work_phase(self.now), 2)
        self.assertEqual(b.group_targets("internal"), ["codex:work"])
        self.assertEqual((b.work_tier_cap("codex:work"), b.work_tier_cap("claude:work")), ("balanced", None))
        self.spend(399, budget=500)
        self.assertEqual(b.work_phase(self.now), 1)

    def test_a_bad_config_key_is_ignored_with_a_line_and_the_default_stands(self):
        self.config({"budget_usd": -5, "switch_at_pct": 500, "phases": {"1": {"accounts": ["agy:personal"]}, "3": {}, "2": {"tiers": {"claude:work": ["huge"]}}}})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cfg = b.work_config()
        self.assertEqual(cfg, b.WORK_DEFAULT)
        for key in ("budget_usd", "switch_at_pct", "phase 1 accounts", "phase '3'", "phase 2 tiers"):
            self.assertIn(key, err.getvalue())
        with open(b.WORK_POOL_FILE, "w") as f:
            f.write("not json")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(b.work_config(), b.WORK_DEFAULT)


class HeldSpacing(unittest.TestCase):
    """The work budget is read about daily, so the runs delegate starts in between count against it, and a hold spaces them."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        for name in ("USED_FILE", "WORK_POOL_FILE", "RUNS_DIR"):
            self.addCleanup(setattr, b, name, getattr(b, name))
        b.USED_FILE = os.path.join(self.d, "state", "used.json")
        b.WORK_POOL_FILE = os.path.join(self.d, "no-such-file.json")
        b.RUNS_DIR = os.path.join(self.d, "runs")
        os.makedirs(b.RUNS_DIR)
        b._RUN_PLANS.clear()
        self.now = datetime(2026, 12, 17, 21, 0, tzinfo=timezone.utc)  # 90% spent with 14 days left: well behind the line
        self.at = self.now - timedelta(hours=20)
        self.reset = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.n = 0

    def figure(self, used=90, **extra):
        b.save_used("work", {"used": used, "at": self.at.timestamp(), "reset": self.reset.timestamp(),
                             "spent": 20 * used, "budget": 2000, **extra})

    def run_started(self, ago, targets=("codex:work",)):
        """A run folder as delegate makes it: named by its UTC start, with a plan.json."""
        when = self.now - ago
        self.n += 1
        d = os.path.join(b.RUNS_DIR, f"{when:%Y%m%dT%H%M%S}-{self.n:06x}")
        os.makedirs(d)
        with open(os.path.join(d, "plan.json"), "w") as f:
            json.dump({"targets": list(targets), "started": when.timestamp()}, f)

    def test_runs_since_the_figure_count_against_it_and_the_text_says_so(self):
        self.figure(90)
        before = b.recorded("codex:work", self.now)
        self.assertNotIn("delegated runs", before[2])
        for i in range(20):
            self.run_started(timedelta(hours=1, minutes=i))
        verdict, r, why = b.recorded("codex:work", self.now)
        self.assertEqual(verdict, "hold")
        self.assertIn("budget 91% used", why)  # 90 plus 20 runs of $0.75 on $2,000
        self.assertIn("plus 20 delegated runs since (about $15 counted)", why)
        self.assertLess(r, before[1], "the same time left with less budget is further behind the line")
        self.assertEqual(b.recorded("claude:work", self.now)[2], why, "one budget, both accounts")

    def test_runs_before_the_figure_other_accounts_and_a_weekly_allowance_do_not_count(self):
        self.figure(90)
        self.run_started(timedelta(hours=30))  # before the figure: already in it
        self.run_started(timedelta(hours=2), ("codex:personal",))
        self.run_started(timedelta(hours=2), ("agy:personal", "claude:personal"))
        self.assertNotIn("delegated runs", b.recorded("codex:work", self.now)[2])
        self.run_started(timedelta(hours=2), ("codex:work", "claude:work"))  # a plan may name both
        self.assertIn("plus 2 delegated runs", b.recorded("codex:work", self.now)[2])
        b.save_used_many({"work": None, "codex:work": {"used": 50, "at": self.at.timestamp(), "period": "week",
                                                       "reset": (self.now + timedelta(days=3)).timestamp()}})
        self.assertNotIn("delegated runs", b.recorded("codex:work", self.now)[2], "a weekly allowance is a share, not dollars")
        self.assertEqual(b.hold_gap("codex:work", self.now), 0)

    def test_enough_runs_since_the_figure_block_the_account_until_the_next_figure(self):
        self.figure(98)
        for i in range(30):
            self.run_started(timedelta(hours=1, minutes=i))
        self.assertEqual(b.recorded("codex:work", self.now)[0], "hold", "99.1%: not yet")
        for i in range(30, 60):
            self.run_started(timedelta(hours=1, minutes=i))
        self.assertEqual(b.recorded("codex:work", self.now)[0], "blocked", "past 100% on the figure plus its runs")
        self.at = self.now - timedelta(minutes=1)  # the next reading has them in it
        self.figure(99)
        self.assertEqual(b.recorded("codex:work", self.now)[0], "hold")

    def test_a_hold_spaces_runs_so_what_is_left_lasts_to_the_reset(self):
        self.figure(90)  # $200 left
        self.assertEqual(b.hold_gap("codex:work", self.now), 0, "no run since the figure: one may go")
        self.run_started(timedelta(minutes=1))
        gap = b.hold_gap("codex:work", self.now)
        span = (self.reset - self.now).total_seconds()
        spacing = span * b.RUN_COST_USD / (200 - b.RUN_COST_USD)  # the room left over the time left, a run's cost each
        self.assertAlmostEqual(gap, spacing - 60, delta=5)
        self.assertGreater(gap, 3600, "about a run every few hours: what an even burn of the last $200 allows")
        self.assertEqual(b.hold_gap("claude:work", self.now), gap, "one budget")

    def test_a_run_long_enough_ago_leaves_no_gap_and_only_a_held_work_account_has_one(self):
        self.figure(90)
        self.run_started(timedelta(hours=19))
        self.assertEqual(b.hold_gap("codex:work", self.now), 0)
        self.assertEqual(b.hold_gap("codex:personal", self.now), 0)
        self.figure(10)  # on pace: not on hold, so not spaced
        self.run_started(timedelta(minutes=1))
        self.assertNotEqual(b.recorded("codex:work", self.now)[0], "hold")
        self.assertEqual(b.hold_gap("codex:work", self.now), 0)

    def test_an_own_account_ahead_of_its_week_is_spaced(self):
        week = b.Pool("week", 50, b.WEEK, self.now + timedelta(days=6, hours=20), None)
        cache = {"codex:personal": {"pools": b.to_json([week])}}
        with mock.patch.object(b, "load_cache", lambda: cache):
            self.assertEqual(b.hold_gap("codex:personal", self.now), 0, "no run yet: one may go")
            self.run_started(timedelta(minutes=10), ("codex:personal",))
            span = timedelta(days=6, hours=20).total_seconds()
            self.assertAlmostEqual(b.hold_gap("codex:personal", self.now), span * b.RUN_COST_PCT / 50 - 600, delta=5)
            self.assertEqual(b.hold_gap("codex:personal2", self.now), 0, "another person's account has its own rules")
            cache["codex:personal"]["pools"][0]["left"] = 1
            self.assertEqual(b.hold_gap("codex:personal", self.now), span)
            cache["codex:personal"]["pools"][0]["left"] = 100
            self.assertEqual(b.hold_gap("codex:personal", self.now), 0, "not ahead of an even spend")

    def test_no_figure_unreadable_runs_or_a_weekly_entry_make_no_gap_and_no_error(self):
        self.assertEqual(b.hold_gap("codex:work", self.now), 0)
        self.assertEqual(b.work_run_starts(0), [])
        self.figure(90)
        d = os.path.join(b.RUNS_DIR, f"{self.now:%Y%m%dT%H%M%S}-bad")
        os.makedirs(d)
        with open(os.path.join(d, "plan.json"), "w") as f:
            f.write("{not json")
        os.makedirs(os.path.join(b.RUNS_DIR, f"{self.now:%Y%m%dT%H%M%S}-empty"))
        self.assertEqual(b.hold_gap("codex:work", self.now), 0)
        b.RUNS_DIR = os.devnull
        self.assertEqual(b.work_run_starts(0), [])

    def test_the_run_cost_is_a_knob_and_a_cost_budget_in_the_figure_is_used(self):
        import limits
        self.assertIn("RUN_COST_USD", limits.KNOBS)
        b.save_used("work", {"used": 90, "at": self.at.timestamp(), "reset": self.reset.timestamp(), "spent": 450, "budget": 500})
        for i in range(12):
            self.run_started(timedelta(hours=1, minutes=i))
        self.assertIn("budget 92% used", b.recorded("codex:work", self.now)[2])  # 12 runs of $0.75 on $500 is 1.8 points


    def test_a_weekly_allowance_that_holds_harder_does_not_lift_the_monthly_spacing(self):
        self.figure(90)
        self.run_started(timedelta(minutes=1))
        monthly = b.hold_gap("codex:work", self.now)
        self.assertGreater(monthly, 3600)
        week = {"used": 99, "at": self.at.timestamp(), "period": "week", "reset": (self.now + timedelta(days=3)).timestamp()}
        b.save_used("codex:work", week)
        self.assertEqual(b.recorded_entry("codex:work", self.now)["period"], "week", "the weekly figure is the one that holds")
        self.assertEqual(b.hold_gap("codex:work", self.now), monthly)

    def test_the_exact_spend_is_used_not_the_rounded_percent(self):
        b.save_used("work", {"used": 99, "at": self.at.timestamp(), "reset": self.reset.timestamp(), "spent": 1999.75, "budget": 2000})
        self.run_started(timedelta(hours=1))
        self.assertEqual(b.recorded("codex:work", self.now)[0], "blocked", "$1,999.75 and a $0.75 run is past $2,000")
        self.assertEqual(b.hold_gap("codex:work", self.now), 0)
        b.save_used("work", {"used": 99, "at": self.at.timestamp(), "reset": self.reset.timestamp(), "spent": 1990, "budget": 2000})
        self.assertEqual(b.recorded("codex:work", self.now)[0], "hold")
        gap = b.hold_gap("codex:work", self.now)
        room = 2000 - 1990 - b.RUN_COST_USD  # not the 20 a floored 99% would leave
        self.assertAlmostEqual(gap, (self.reset - self.now).total_seconds() * b.RUN_COST_USD / room - 3600, delta=5)

    def test_the_exact_spend_sets_the_pace_even_with_no_run_since(self):
        self.now = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)  # a little past half the month: 55% is on pace, 55.5% not
        self.at = self.now - timedelta(hours=1)
        b.save_used("work", {"used": 55, "at": self.at.timestamp(), "reset": self.reset.timestamp(), "spent": 1110, "budget": 2000})
        verdict, _, why = b.recorded("codex:work", self.now)
        self.assertEqual(verdict, "hold", "55.5% of the month spent: behind pace (the floored 55% would not be)")
        self.assertNotIn("delegated runs since", why)
        b.save_used("work", {"used": 50, "at": self.at.timestamp(), "reset": self.reset.timestamp(), "spent": 1000, "budget": 2000})
        self.assertEqual(b.recorded("codex:work", self.now)[0], "metered")

    def test_a_retry_that_moved_to_a_work_account_counts_and_a_folder_that_changes_is_read_again(self):
        self.figure(90)
        self.run_started(timedelta(hours=2), ("codex:personal",))
        self.assertEqual(b.work_run_starts(self.at.timestamp()), [])
        folder = os.path.join(b.RUNS_DIR, sorted(os.listdir(b.RUNS_DIR))[0])
        when = (self.now - timedelta(hours=1)).timestamp()
        with open(os.path.join(folder, "attempt-1.json"), "w") as f:
            json.dump({"target": "claude:work", "started": when}, f)
        os.utime(folder, ns=(0, os.stat(folder).st_mtime_ns + 10**9))  # a coarse clock may not move it
        self.assertEqual(b.work_run_starts(self.at.timestamp()), [when])
        with open(os.path.join(folder, "attempt-2.json"), "w") as f:
            json.dump({"target": "codex:personal", "started": when}, f)
        with open(os.path.join(folder, "attempt-3.json"), "w") as f:
            f.write("nonsense")
        os.utime(folder, ns=(0, os.stat(folder).st_mtime_ns + 10**9))
        self.assertEqual(b.work_run_starts(self.at.timestamp()), [when], "another account's attempt, and a bad file, count nothing")

    def test_a_plan_written_at_the_reservation_counts_before_the_run_has_its_other_fields(self):
        self.figure(90)
        d = os.path.join(b.RUNS_DIR, f"{self.now:%Y%m%dT%H%M%S}-aaaaaa")
        os.makedirs(d)
        with open(os.path.join(d, "plan.json"), "w") as f:
            json.dump({"targets": ["codex:work"], "started": self.now.timestamp()}, f)
        self.assertEqual(len(b.work_run_starts(self.at.timestamp())), 1)
        self.assertGreater(b.hold_gap("codex:work", self.now + timedelta(seconds=1)), 3600)


class ErrorReading(unittest.TestCase):
    def test_an_account_whose_reading_is_an_error_has_no_holding_pool(self):
        with mock.patch.object(b, "load_cache", return_value={"codex:personal": {"pools": "error: no reply"}}):
            self.assertIsNone(b.own_long_pool("codex:personal", NOW))


class Feed(unittest.TestCase):
    """A usage reader's result file (references/usage-feed.md)."""

    NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)  # half an hour after the fixture's reading

    def read(self, text=None, **change):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "result.json")
        if text is None:
            got = {**json.loads(fixture("usage-feed.json")), **change}
            text = json.dumps({k: v for k, v in got.items() if v is not ...})
        with open(path, "w") as f:
            f.write(text)
        return b.read_feed(path, self.NOW)

    def test_the_fixture_reads_as_dollars_split_time_and_reset(self):
        got = self.read(fixture("usage-feed.json"))
        self.assertEqual((got["spent"], got["budget"], got["split"]), (1234.56, 2000.0, {"claude": 234.56, "codex": 1000.0}))
        self.assertEqual(got["at"], datetime(2026, 12, 16, 9, 30, tzinfo=timezone.utc))
        self.assertEqual(got["reset"], datetime(2027, 1, 1).astimezone())

    def test_optional_keys_and_a_small_overshoot(self):
        got = self.read(claude_usd=..., codex_usd=None, resets=..., spent_usd=2100, extra="ignored")
        self.assertEqual((got["spent"], got["split"], got["reset"]), (2100.0, {}, b.next_month(got["at"])))

    def test_exactly_ten_percent_over_is_still_believed(self):
        got = self.read(spent_usd=1.243, budget_usd=1.13, claude_usd=..., codex_usd=...)  # 1.13 * 1.1 in floats
        self.assertEqual((got["spent"], got["budget"]), (1.24, 1.13))

    def test_anything_doubtful_is_refused_with_the_reason(self):
        cases = [
            ({"spent_usd": ...}, "spent_usd"), ({"spent_usd": "1234"}, "spent_usd"), ({"spent_usd": True}, "spent_usd"),
            ({"spent_usd": -1}, "spent_usd"), ({"spent_usd": float("nan")}, "spent_usd"),
            ({"budget_usd": ...}, "budget_usd"), ({"budget_usd": 0}, "budget_usd"), ({"budget_usd": float("inf")}, "budget_usd"),
            ({"spent_usd": 2201, "claude_usd": ..., "codex_usd": ...}, "far above"),
            ({"claude_usd": 1000}, "add up"), ({"codex_usd": "x"}, "codex_usd"),
            ({"spent_usd": 0, "claude_usd": 0.01, "codex_usd": ...}, "add up"), ({"resets": "2027-1-1"}, "resets"),
            ({"spent_usd": 2200.01, "claude_usd": ..., "codex_usd": ...}, "far above"),
            ({"budget_usd": 0.004, "spent_usd": 0, "claude_usd": ..., "codex_usd": ...}, "more than 0"),
            ({"as_of": ...}, "as_of"), ({"as_of": "2026-12-16T09:30:00"}, "as_of"), ({"as_of": 1797000000}, "as_of"),
            ({"as_of": "2026-12-16T10:30:00Z"}, "future"), ({"as_of": "2026-12-15T09:00:00Z"}, "1d 1h old"),
            ({"resets": "soon"}, "resets"), ({"resets": 20270101}, "resets"),
            ({"resets": "2026-12-16"}, "running month"), ({"resets": "2027-02-01"}, "running month"),
            ({"error": "no access\x1b[31m to the source"}, "the reader reported: no access[31m to the source"),
        ]
        for change, why in cases:
            with self.subTest(change=change), self.assertRaises(ValueError) as cm:
                self.read(**change)
            self.assertIn(why, str(cm.exception))
        for text, why in (("", "JSON object"), ("[1]", "JSON object"), ("[" * 30000, "JSON object"),
                          ("```json\n{}\n```", "JSON object"),
                          (fixture("usage-feed.json").replace("{", '{"spent_usd": 1500, ', 1), "twice"),
                          ("{" + " " * b.FEED_MAX_BYTES + "}", "too large")):
            with self.subTest(text=text[:20]), self.assertRaises(ValueError) as cm:
                self.read(text)
            self.assertIn(why, str(cm.exception))
        with self.assertRaisesRegex(ValueError, "cannot read"):
            b.read_feed("/nonexistent/result.json", self.NOW)

    def test_a_reading_from_just_past_midnight_does_not_open_the_next_month_early(self):
        got = {**json.loads(fixture("usage-feed.json")), "as_of": "2027-01-01T00:01:00Z"}
        del got["resets"]
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                unittest.mock.patch.object(b, "month_before", lambda d: datetime(2027, 1, 1)), \
                self.assertRaisesRegex(ValueError, "running month"):
            json.dump(got, f)
            f.flush()
            b.read_feed(f.name, datetime(2026, 12, 31, 23, 58, tzinfo=timezone.utc))

    def test_last_months_reading_is_not_this_months(self):
        self.NOW = datetime(2027, 1, 1, 12, 0).astimezone()
        late = (datetime(2026, 12, 31, 20, 0).astimezone()).isoformat()
        for resets in ("2027-02-01", ..., "2027-01-01"):
            with self.subTest(resets=resets), self.assertRaisesRegex(ValueError, "running month"):
                self.read(as_of=late, resets=resets)


class Plan(unittest.TestCase):
    def test_a_weekly_window_is_on_ahead_of_or_behind_the_line(self):
        half = b.WEEK / 2
        line = b.total_line(0.5)
        for used, state in ((line, "on"), (line + 6, "ahead"), (line - 6, "behind"), (line + 4, "on")):
            got = b.plan(week(100 - used, half), NOW)
            self.assertEqual(got["state"], state, used)
            self.assertEqual((got["line"], got["used"]), (round(line), round(used)))

    def test_per_day_is_what_finishes_the_week_at_its_reset(self):
        self.assertEqual(b.plan(week(98, timedelta(days=2)), NOW)["per_day"], 49)
        self.assertEqual(b.plan(week(30, timedelta(minutes=5)), NOW)["per_day"], 30, "in the last day: all of what is left")

    def test_other_pools_have_no_plan(self):
        self.assertIsNone(b.plan(five(50, 2 * H), NOW))
        self.assertIsNone(b.plan(b.Pool("30d", 50, timedelta(days=30), NOW + timedelta(days=15)), NOW))
        self.assertIsNone(b.plan(b.Pool("week sonnet", 50, b.WEEK, NOW + b.WEEK / 2, "sonnet"), NOW))


LNOW = datetime(2026, 12, 29, 18, 0, tzinfo=timezone.utc)
CODEX_FULL = "FAIL codex:personal: ...e to Plus to continue using Codex (https://x), or try again at Dec 30th, 2026 4:46 AM. ERROR: You've hit your usage limit."
AGY_FULL = 'FAIL agy-claude:personal: ... quota reached. Please switch to Gemini models. Resets in 104h0m25s.","status":"RESOURCE_EXHAUSTED"'


class LimitHit(unittest.TestCase):
    """A run told its limit is reached keeps that target out until the reset, whatever a usage feed says."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(setattr, b, "HITS_FILE", b.HITS_FILE)
        b.HITS_FILE = os.path.join(self.tmp, "cache", "limit-hits.json")
        self.room = [b.Pool("week", 90, b.WEEK, LNOW + timedelta(days=3)), b.Pool("5h", 90, b.H5, LNOW + 2 * H)]  # plenty left

    def test_the_reset_is_read_from_each_clis_own_words(self):
        self.assertEqual(b.parse_reset(CODEX_FULL, LNOW), datetime(2026, 12, 30, 4, 46, tzinfo=timezone.utc))
        self.assertEqual(b.parse_reset(AGY_FULL, LNOW), LNOW + timedelta(hours=104, seconds=25))
        self.assertEqual(b.parse_reset("hit your limit · resets 3pm", NOW), datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc) + timedelta(days=1))
        self.assertEqual(b.parse_reset("resets 5:30pm (Europe/Berlin)", NOW), datetime(2026, 11, 25, 16, 30, tzinfo=timezone.utc))
        self.assertEqual(b.parse_reset("resets Jan 2, 3pm (America/New_York)", LNOW), datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc))
        self.assertEqual(b.parse_reset("resets Dec 28, 9:30am (UTC)", LNOW), datetime(2027, 12, 28, 9, 30, tzinfo=timezone.utc), "next year")
        self.assertIsNone(b.parse_reset("resets Foo 2, 3pm", LNOW))
        self.assertIsNone(b.parse_reset("resets Feb 30, 3pm", LNOW))
        self.assertEqual(b.parse_reset("limit reached|1795000000", NOW), datetime.fromtimestamp(1795000000, timezone.utc))
        here = LNOW.astimezone()  # codex's same-day form has no date: the next occurrence of that clock time, local
        for delta in (timedelta(hours=3), -timedelta(hours=3)):
            at = here + delta
            text = "try again at %d:%02d %s." % (at.hour % 12 or 12, at.minute, "AM" if at.hour < 12 else "PM")
            want = (at.replace(second=0, microsecond=0) + (timedelta(days=1) if delta < timedelta(0) else timedelta(0))).astimezone(timezone.utc)
            self.assertEqual(b.parse_reset(text, LNOW), want, text)
        for text in ("rate limit, try again in 20s", "quota exceeded", "resets in", "resets 13pm", "try again at Foo 3rd, 2026 4:46 AM"):
            self.assertIsNone(b.parse_reset(text, NOW), text)

    def test_a_bare_clock_time_counts_a_dst_change_before_it(self):
        self.addCleanup(time.tzset)
        self.addCleanup(os.environ.__setitem__ if "TZ" in os.environ else os.environ.pop, "TZ", os.environ.get("TZ"))
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        now = datetime(2026, 3, 8, 6, 0, tzinfo=timezone.utc)  # 01:00 EST; the clocks go forward at 02:00 that night
        want = datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)  # 3:30 AM is then EDT (UTC-4)
        self.assertEqual(b.parse_reset("try again at 3:30 AM.", now), want)
        self.assertEqual(b.parse_reset("hit your limit - resets 3:30am", now), want)
        fall = datetime(2026, 11, 1, 4, 30, tzinfo=timezone.utc)  # 00:30 EDT; the clocks go back at 02:00
        self.assertEqual(b.parse_reset("resets 3:30am", fall), datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc))
        second = datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)  # 01:30 EST, the second time the 1 o'clock hour comes
        self.assertEqual(b.parse_reset("resets 1:45am", second), datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc), "not 45 min ago")
        self.assertEqual(b.parse_reset("resets Jan 2, 3pm", LNOW), datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc), "dated, no zone")
        first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)  # 01:30 EDT, the first time the 1 o'clock hour comes
        want = datetime(2026, 11, 1, 6, 15, tzinfo=timezone.utc)  # 1:15 is next in 45 minutes (EST), not tomorrow
        self.assertEqual(b.parse_reset("resets 1:15am", first), want)
        self.assertEqual(b.parse_reset("resets 1:15am (America/New_York)", first), want)
        gap = datetime(2026, 3, 8, 7, 10, tzinfo=timezone.utc)  # 03:10 EDT, after the clocks skipped 02:00-03:00
        self.assertEqual(b.parse_reset("resets 2:30am", gap), datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc), "2:30 is tomorrow, not in 20 min")
        self.assertEqual(b.parse_reset("resets 2:30am (America/New_York)", gap), datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc))

    def test_dated_reset_in_the_repeated_hour(self):
        first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
        text = "resets Nov 1, 1:15am (America/New_York)"
        self.assertEqual(b.parse_reset(text, first), datetime(2026, 11, 1, 6, 15, tzinfo=timezone.utc))
        self.assertTrue(b.record_limit_hit("agy:personal", text, first))

    def test_tomorrows_clock_time_is_skipped_by_dst(self):
        evening = datetime(2026, 3, 8, 1, tzinfo=timezone.utc)  # March 7, 8pm EST
        self.assertEqual(b.parse_reset("resets 2:30am (America/New_York)", evening),
                         datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc))

    def test_a_target_that_hit_its_limit_is_blocked_until_the_reset_over_a_good_reading(self):
        self.assertEqual(b.judge("codex:personal", self.room, LNOW)[0], "ok")
        self.assertTrue(b.record_limit_hit("codex:personal", CODEX_FULL, LNOW))
        verdict, _, why = b.judge("codex:personal", self.room, LNOW)
        self.assertEqual(verdict, "blocked")
        self.assertIn("hit its limit in a run, resets in 10h46m", why)
        self.assertEqual(b.judge("codex:personal", self.room, LNOW + timedelta(hours=11))[0], "ok", "the reset has passed")
        self.assertEqual(b.judge("claude:personal", self.room, LNOW)[0], "ok", "another target is not held")

    def test_only_a_wait_that_can_be_a_reset_is_recorded(self):
        for text in ("rate limit, try again in 20s", "resets in 30s", "hit your usage limit", "resets in 40d", "quota"):
            self.assertFalse(b.record_limit_hit("codex:personal", text, LNOW), text)
        self.assertEqual(b.load_hits(), {})

    def test_a_broken_or_foreign_hits_file_holds_nothing(self):
        os.makedirs(os.path.dirname(b.hits_path()))
        for content in ("{", "[]", '{"codex:personal": 5, "claude:personal": {"until": "x"}}'):
            with open(b.hits_path(), "w") as f:
                f.write(content)
            self.assertIsNone(b.limit_hit("codex:personal", LNOW), content)
            self.assertIsNone(b.limit_hit("claude:personal", LNOW), content)

    def test_a_fresh_look_clears_what_was_recorded_for_the_targets_it_reads(self):
        b.record_limit_hit("codex:personal", CODEX_FULL, LNOW)
        b.record_limit_hit("agy-claude:personal", AGY_FULL, LNOW)
        b.clear_limit_hits(["codex:personal"])
        self.assertIsNone(b.limit_hit("codex:personal", LNOW))
        self.assertIsNotNone(b.limit_hit("agy-claude:personal", LNOW))

    def test_only_the_owners_fresh_look_clears_a_recorded_limit(self):
        b.record_limit_hit("codex:personal", CODEX_FULL, LNOW)
        saved = b.readings
        self.addCleanup(setattr, b, "readings", saved)
        b.readings = lambda targets, *a, **k: {t: (self.room, 0) for t in targets}
        b.rows(["codex:personal"], LNOW, refresh=False)
        b.rows(["codex:personal"], LNOW, refresh=True)  # a run's own refresh (owner_ok before a named start) keeps it
        self.assertIsNotNone(b.limit_hit("codex:personal", LNOW))
        b.fresh_rows(["claude:personal"], LNOW)  # another target's look leaves it
        self.assertIsNotNone(b.limit_hit("codex:personal", LNOW))
        b.fresh_rows(["codex:personal"], LNOW)
        self.assertIsNone(b.limit_hit("codex:personal", LNOW))

    def test_an_old_hit_is_dropped_when_another_is_recorded(self):
        b.record_limit_hit("codex:personal", CODEX_FULL, LNOW)
        b.record_limit_hit("agy-claude:personal", AGY_FULL, LNOW + timedelta(hours=11))
        self.assertEqual(list(b.load_hits()), ["agy-claude:personal"])


class SharedTarget(unittest.TestCase):
    """Another person's account: the tick follows the line delegate routes by, the last 36 hours included."""

    def line(self, hours_left):
        return b.aim_line(week(50, hours_left * H), NOW, True)

    def test_the_share_line_then_straight_to_all_of_it_in_the_lapse(self):
        lapse = b.SHARED_LAPSE_HOURS
        start = 90 * (1 - lapse / 168)
        self.assertAlmostEqual(self.line(95), 90 * (73 / 168))  # not the even spend, 43
        self.assertAlmostEqual(self.line(lapse), start)
        self.assertAlmostEqual(self.line(lapse - 0.001), start, places=1)  # no jump where the caps lift
        self.assertAlmostEqual(self.line(lapse / 2), (start + 100) / 2)
        self.assertAlmostEqual(self.line(0), 100)
        self.assertAlmostEqual(b.aim_line(week(50, 95 * H), NOW), 100 * 73 / 168)  # your own stays even

    def test_no_lapse_leaves_the_share_line(self):
        with unittest.mock.patch.object(b, "SHARED_LAPSE_HOURS", 0):
            self.assertAlmostEqual(self.line(1), 90 * 167 / 168)

    def test_pacing_and_plan_use_it(self):
        w = week(60, 95 * H)  # 40 used: on the share line's 39, under the even 43
        pace = b.pacing(w, [w], NOW, 8, other=True)
        self.assertEqual((pace["word"], round(pace["target_used"])), ("on pace", 39))
        self.assertEqual(b.plan(w, NOW, True)["line"], 39)
        w.left = 84
        self.assertEqual(b.pacing(w, [w], NOW, 8, other=True)["word"], "underused")

    def test_an_open_declared_reset_lifts_the_share_line(self):
        roomy, spent = [week(60, 40 * H)], [week(35, 40 * H)]
        with unittest.mock.patch.object(b, "reset_extra", lambda t, now: 0.0):
            with unittest.mock.patch.object(b, "reset_lapse", lambda t, now: NOW + 20 * H):
                self.assertFalse(b.share_paced("claude:personal2", roomy, NOW))
                self.assertTrue(b.share_paced("claude:personal2", spent, NOW))  # too little kept: routing keeps the caps
            with unittest.mock.patch.object(b, "reset_lapse", lambda t, now: None):
                self.assertTrue(b.share_paced("claude:personal2", roomy, NOW))
                self.assertFalse(b.share_paced("claude:personal", roomy, NOW))

    def test_a_week_over_its_share_is_the_reason_before_a_busy_5h(self):
        verdict, _, why = b.shared_assess([five(40, 2 * H), week(20, 117 * H)], NOW)
        self.assertEqual(verdict, "blocked")
        self.assertIn("share so far", why)

    def test_a_rolled_over_window_never_binds(self):
        pools = [five(100, -1 * H), week(100, 95 * H)]
        got = b.summary(pools, [None, None], "ok", "", 0, NOW)
        self.assertEqual([(r["at"], r["binds"]) for r in got["resets"]], [(pools[1].reset.timestamp(), True)])

    def test_summary_never_shows_a_short_window_as_the_week_and_names_the_model_week(self):
        pools = [five(100, 2 * H), b.Pool("week", 0, b.WEEK, None)]
        self.assertEqual(b.summary(pools, [None, None], "blocked", "", 0, NOW)["state"], "unknown")
        pools = [five(90, 2 * H), week(60, 20 * H), b.Pool("week sonnet", 10, b.WEEK, NOW + 130 * H, "sonnet")]
        got = b.summary(pools, [None] * 3, "blocked", "shared lapse: week sonnet does not lapse and is 90% used", 0, NOW)
        self.assertEqual([r["at"] for r in got["resets"] if r["binds"]], [pools[2].reset.timestamp()])

    def test_a_reading_from_before_a_rollover_counts_as_a_full_week(self):
        pools = [five(70, 2 * H), week(10, -1 * H)]
        paces = [None, dict(target_used=0.0, marker_left=100.0, level="good")]
        got = b.summary(pools, paces, "ok", "", 0, NOW)
        self.assertEqual((got["left"], got["target"]), (1.0, 1.0))
        self.assertEqual([r["at"] for r in got["resets"]], [pools[0].reset.timestamp()])
        self.assertEqual(b.total_of([(pools, paces)], NOW), {"left": 1.0, "target": 1.0})

    def test_a_shared_tick_rises_only_for_a_certain_loss(self):
        for left, hours in ((90, 60), (90, 10)):
            w = week(left, hours * H)
            pools = [five(100, 5 * H), w]
            own, other = b.pacing(w, pools, NOW, 8), b.pacing(w, pools, NOW, 8, other=True)
            self.assertEqual(other["lost"], own["lost"])
            self.assertEqual(other["target_used"], max(b.aim_line(w, NOW, True), min(own["lost"] + 100 - left, 100)))

    def test_a_widget_summary_per_account_and_together(self):
        pools = [five(87, 2 * H), week(84, 95 * H)]
        paces = [b.pacing(p, pools, NOW, 8, other=True) for p in pools]
        got = b.summary(pools, paces, "spare", "", 0, NOW)
        self.assertEqual((got["state"], got["left"], got["level"], got["blocked"], got["stale"]),
                         ("ok", 0.84, "warn", False, False))
        self.assertAlmostEqual(got["target"], paces[1]["marker_left"] / 100)
        self.assertEqual([r["binds"] for r in got["resets"]], [False, True])
        spent = [week(0, 24 * H)]
        epaces = [b.pacing(spent[0], spent, NOW, 8)]
        total = b.total_of([(pools, paces), (spent, epaces), ("unread: x", []), ([five(50, H)], [None])], NOW)
        self.assertAlmostEqual(total["left"], 0.42)  # a spent one counts, one with no long window does not
        self.assertAlmostEqual(total["target"], (got["target"] + 24 / 168) / 2)
        self.assertIsNone(b.total_of([], NOW))
        self.assertEqual(b.summary("unread: x", [], "stale", "", None, NOW)["state"], "unknown")

    def test_a_spent_window_or_the_named_limit_binds(self):
        pools = [five(0, 4 * H), week(58, 95 * H)]
        got = b.summary(pools, [None, b.pacing(pools[1], pools, NOW, 8)], "blocked", "", 7201, NOW)
        self.assertEqual((got["blocked"], got["stale"], [r["binds"] for r in got["resets"]]), (True, True, [True, False]))
        pools = [five(30, 2 * H), week(39, 95 * H)]
        got = b.summary(pools, [None, None], "blocked", "shared: week 61% used", 0, NOW)
        self.assertEqual([r["binds"] for r in got["resets"]], [False, True])


if __name__ == "__main__":
    unittest.main()
