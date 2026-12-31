"""delegate-cli: target choice, snapshots, refusals and wait, offline (stub readings, a throwaway repository)."""
import argparse
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import itertools
import json
import math
import os
import time
import shutil
import signal
import subprocess
import sys
import atexit
import tempfile
import threading
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)
for _k in [k for k in os.environ if k.startswith("DELEGATE_LIMIT")]:  # the tests see the defaults, not this machine's settings
    del os.environ[_k]
os.environ["DELEGATE_LIMITS_FILE"] = os.devnull
os.environ["DELEGATE_RESETS_FILE"] = os.path.join(tempfile.mkdtemp(), "no-resets.json")  # not this machine's declared resets
_home = tempfile.mkdtemp()  # nothing of this machine: a live run's slot files and cached readings changed results
atexit.register(shutil.rmtree, _home, True)
os.environ["HOME"] = _home
_loader = importlib.machinery.SourceFileLoader("delegate_cli", os.path.join(SCRIPTS, "delegate-cli"))
_spec = importlib.util.spec_from_loader("delegate_cli", _loader)
cli = importlib.util.module_from_spec(_spec)
_loader.exec_module(cli)
b = cli.b
render = cli.render
fence = cli.fence
real_plan_facts = render.plan_facts


def _open_work_pool():
    """The production default sends phase 1 to codex:work only; these tests exercise routing among both work accounts."""
    d = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, d, True)
    path = os.path.join(d, "work-pool.json")
    with open(path, "w") as f:
        json.dump({"phases": {"1": {"accounts": ["codex:work", "claude:work"]}}}, f)
    b.WORK_POOL_FILE = path


_open_work_pool()

NOW = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)
b.USED_FILE = os.devnull  # never the owner's recorded figures
b.HITS_FILE = os.path.join(tempfile.mkdtemp(), "limit-hits.json")  # never this machine's recorded limits
b.RUNS_DIR = os.devnull  # nor this machine's run history
_leases = tempfile.mkdtemp()
atexit.register(shutil.rmtree, _leases, True)
cli.LEASES = os.path.join(_leases, "leases.json")  # nor the leases a session here holds right now
b.unmade = lambda t: t == "codex:personal2"  # which optional homes exist is the machine's: here only claude's does
cli.box_usable = lambda: True  # bubblewrap works here, whatever this machine has


def row(target, verdict="ok", r=1.0, why="", age=0):
    age = None if verdict.startswith("unread") else age  # as readings() reports a never-read shared account
    return {"target": target, "verdict": verdict, "r": r, "why": why, "age": age, "pools": [], "own": False}


def assume_linux(case):
    """The picks assume Linux: on a Mac agy:personal is left out (keychain_only)."""
    patch = unittest.mock.patch.object(sys, "platform", "linux")
    patch.start()
    case.addCleanup(patch.stop)


def b_render(rs, now, width):
    return render.render(rs, [], now, 'test', 'claude:personal', b, width=width)


def lapse_why(text, left=None, expiry=None):
    """A shared account's lapse reason as judge() makes it: the sentence and the Lapse facts behind it."""
    return b.Why(text, b.Lapse(left, "a usage reset expires in" in text, expiry))


class Tokens(unittest.TestCase):
    def setUp(self):
        self.saved = b.rows, b.caller, b.machine_profile, b.with_models
        self.profile = "work"
        self.rs = []
        self.read_targets = []
        b.machine_profile = lambda: self.profile
        b.caller = lambda: ("claude", "claude:personal")
        def rows(targets, now, refresh=False, **kw):
            self.read_targets += list(targets)
            return [x for x in self.rs if x["target"] in targets]
        b.rows = rows
        b.with_models = lambda rs: [dict(x, model="test-model") for x in rs]
        self.plans = unittest.mock.patch.object(render, "plan_facts", lambda *a, **k: {})  # never the real CLI or cache
        self.plans.start()
        self.addCleanup(self.plans.stop)

    def tearDown(self):
        b.rows, b.caller, b.machine_profile, b.with_models = self.saved

    def output(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_tokens(list(args))
        return out.getvalue()

    def test_default_view_flags_under_use_not_near_limits_and_fits_100_columns(self):
        now = datetime.now(timezone.utc)
        low = b.Pool("Gemini 5h", 5, b.H5, now + timedelta(hours=1))  # 95% used inside its window: the budget at work
        behind = b.Pool("week", 98, b.WEEK, now + timedelta(days=2))  # 2% used, target 71%: quota that will lapse
        self.rs = [dict(row("claude:personal"), pools=[behind]), dict(row("codex:personal"), pools=[low, behind])]
        out = self.output()
        self.assertNotIn("\033", out)  # not a TTY
        self.assertTrue(all(len(ln) <= 100 for ln in out.splitlines()))
        self.assertIn("NEEDS ACTION", out)
        self.assertIn("claude:personal: week: will lapse", out)
        self.assertNotIn("Gemini", out.split("\n\n")[1] if "NEEDS ACTION" in out else "")  # near a limit: not a flag
        self.assertIn("can no longer be used", out)
        self.assertIn("Bar:  = used so far", out)  # the legend is on the page

    def test_accounts_are_grouped_by_harness_then_account_in_every_view(self):
        now = datetime.now(timezone.utc)
        ids = ["codex:work", "agy:personal2", "claude:work", "codex:personal", "agy-claude:personal", "claude:personal2",
               "codex:personal2", "agy:personal", "claude:personal", "agy-claude:personal2"]
        left = {t: 10 + 8 * i for i, t in enumerate(ids)}  # each account its own figure: a plan must stay with its account
        name = lambda t: "Claude/GPT week" if t.startswith("agy-claude") else "Gemini week" if t.startswith("agy") else "week"
        self.rs = [dict(row(t), pools=[b.Pool(name(t), left[t], b.WEEK, now + timedelta(days=3))]) for t in ids]
        want = ["claude:personal", "claude:personal2", "claude:work", "agy:personal", "agy-claude:personal", "agy:personal2",
                "agy-claude:personal2", "codex:personal", "codex:personal2", "codex:work"]
        got = json.loads(self.output("--json"))["accounts"]
        self.assertEqual([x["target"] for x in got], want)
        self.assertEqual([round(x["pools"][0]["left"]) for x in got], [left[t] for t in want])
        out = self.output()
        heads = [ln.split()[0] for ln in out.splitlines() if ln.split() and ln.split()[0] in want]
        self.assertEqual(heads[:len(want)], want, out)
        self.assertEqual(sorted(want, key=b.harness_key), want)

    def test_logged_out_accounts_keep_the_same_grouping(self):
        self.rs = [row(t, "logged out: run login") for t in ("codex:personal", "agy:personal", "claude:personal")]
        self.assertEqual([x["target"] for x in json.loads(self.output("--json"))["unauthenticated"]],
                         ["claude:personal", "agy:personal", "codex:personal"])

    def test_ahead_is_neutral_and_never_an_alarm(self):
        now = datetime.now(timezone.utc)
        fast = b.Pool("week", 30, b.WEEK, now + b.WEEK / 2)  # 70% used at the halfway point: empty at ~71% of the week
        j = render.judge(fast, now, b, False)
        self.assertEqual(j["state"], "ahead")
        self.assertAlmostEqual(j["delta"], 20, delta=1)
        self.assertLess(j["out_at"], fast.reset)  # said as a note, not an action
        self.assertEqual(render.judge(b.Pool("week", 38, b.WEEK, now + b.WEEK / 2), now, b, False).get("out_at"), None)
        self.assertEqual(render.judge(b.Pool("week", 52, b.WEEK, now + b.WEEK / 2), now, b, False)["state"], "on")
        fast5 = b.Pool("5h", 5, b.H5, now + b.H5 * 0.5)  # a short window refills: no note either
        self.assertEqual(render.judge(fast5, now, b, True).get("out_at"), None)
        out = render.render([dict(row("agy:personal"), pools=[fast, fast5])], [], now, "t", "", b, width=100, color=True)
        self.assertNotIn("NEEDS ACTION", out)  # nothing is wrong
        self.assertNotIn("RUNS OUT", out)
        self.assertIn("overused", out)
        self.assertIn("at this pace it empties about", out)
        self.assertNotIn("\033[31", out)  # no red anywhere
        short = render.judge(b.Pool("5h", 100, b.H5, now + b.H5 * 0.4), now, b, True)
        self.assertIn(short["state"], ("on", "idle"))
        under = render.judge(b.Pool("week", 100, b.WEEK, now + b.WEEK * 0.2), now, b, False)
        self.assertEqual(under["state"], "lapsing")
        self.assertLess(under["delta"], -50)
        self.assertEqual(render.judge(b.Pool("week", 0, b.WEEK, now + b.WEEK / 2), now, b, False)["state"], "empty")

    def test_spent_day_is_certain_loss_even_without_a_ratio(self):
        now = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
        week = b.Pool("7d", 42, b.WEEK, now + timedelta(hours=1, minutes=21))
        day = b.Pool("1d", 0, b.DAY, now + timedelta(hours=19))
        x = dict(row("codex:personal", "blocked"), pools=[day, week])
        out = render.render([x], [], now, "t", "", b)
        self.assertIn("42% can no longer be used before the reset", " ".join(out.split()))
        self.assertIn("NEEDS ACTION", out)
        day.left = 5
        out = render.render([x], [], now, "t", "", b)
        self.assertNotIn("catch up", out)
        self.assertIn("use can resume when the 1-day window resets", " ".join(out.split()))
        self.assertIn("in 19h", out)
        self.assertNotIn("will lapse", out)

    def test_capped_week_edge_cases(self):
        now = datetime.now(timezone.utc)
        day = b.Pool("1d", 0, b.DAY, now + timedelta(hours=19))
        # a week with no reset time beside a spent day window: "unknown", never a crash
        noreset = b.Pool("7d", 42, b.WEEK, None)
        self.assertEqual({j["pool"].name: j for j in render.judge_account(dict(row("codex:personal"), pools=[day, noreset]), b, now)}["7d"]["state"], "unknown")
        # an account-wide short window at its floor also caps a model-only week; a different model's does not
        week = b.Pool("opus 7d", 42, b.WEEK, now + timedelta(hours=1), "opus")
        general = b.Pool("7d", 90, b.WEEK, now + timedelta(hours=1))
        self.assertTrue(b.spend_blocked(week, [day, general, week], now))
        other = b.Pool("sonnet 1d", 0, b.DAY, now + timedelta(hours=19), "sonnet")
        self.assertFalse(b.spend_blocked(week, [other, general, week], now))
        # agy: another family's spent 5h window does not cap the Gemini week
        gw, cg = b.Pool("Gemini week", 2, b.WEEK, now + timedelta(hours=1)), b.Pool("Claude/GPT 5h", 0, b.H5, now + timedelta(hours=4))
        gem5 = b.Pool("Gemini 5h", 0, b.H5, now + timedelta(hours=4))
        self.assertFalse(b.spend_blocked(gw, [cg, gw], now))
        self.assertTrue(b.spend_blocked(gw, [gem5, gw], now))
        self.assertTrue(b.spend_blocked(gw, [b.Pool("Gemini 5h", 0, b.H5, None), gw], now))  # spent, no time given
        # Claude's own names differ ("session 5h", "week"): the 5h at its floor still caps the week
        cw, c5 = b.Pool("week", 42, b.WEEK, now + timedelta(hours=1)), b.Pool("session 5h", 0, b.H5, now + timedelta(hours=4))
        self.assertTrue(b.spend_blocked(cw, [c5, cw], now))
        # a surge lowers the 5h floor: a window above that is still spendable, so the week is not capped
        c5.left = b.SURGE_KEEP_5H + 1  # below the 10% floor but above what a surge keeps back
        self.assertFalse(b.spend_blocked(cw, [c5, cw], now))
        # advice: a week that is only capped is not "behind"
        adv = cli.account_advice(dict(row("codex:personal"), pools=[day, b.Pool("7d", 42, b.WEEK, now + timedelta(hours=1))]), now)
        self.assertEqual(adv.get("urgency", 0), 0)

    def test_only_behind_on_a_long_window_is_styled_to_be_noticed(self):
        now = datetime.now(timezone.utc)
        behind = b.Pool("week", 70, b.WEEK, now + b.WEEK / 2)  # 30% used, 20 behind: yellow, not red
        idle5 = b.Pool("5h", 100, b.H5, now + b.H5 * 0.4)
        out = render.render([dict(row("claude:personal"), pools=[behind, idle5])], [], now, "t", "", b, width=100, color=True)
        lines = [ln for ln in out.splitlines() if "used " in ln and "target " in ln and "%" in ln]
        week = [ln for ln in lines if "week" in ln]
        five = [ln for ln in lines if "5-hour" in ln]
        self.assertTrue(week and all("\033[33;1m" in ln for ln in week))  # the week: yellow, bold
        self.assertTrue(five and all("\033[33;1m" in ln for ln in five))  # loud idle window
        self.assertIn("target pace", out)  # the legend says what the words mean

    def test_a_per_model_sub_limit_is_never_far_behind(self):
        now = datetime.now(timezone.utc)
        sub = b.Pool("opus week", 100, b.WEEK, now + b.WEEK / 2, "opus")  # unused model sub-limit, half the week gone
        j = render.judge(sub, now, b, False)
        self.assertNotIn("pacing", j)

    def test_alarms_fire_only_when_there_is_something_to_catch_up_on(self):
        now = datetime.now(timezone.utc)
        idle5 = b.Pool("5h", 100, b.H5, now + b.H5 * 0.4)
        # an on-target week with an unused 5h window: nothing to catch up on, so no ACT NOW
        onwk = b.Pool("week", 50, b.WEEK, now + b.WEEK / 2)
        out = render.render([dict(row("claude:personal"), pools=[onwk, idle5])], [], now, "t", "", b, width=100, color=False)
        self.assertNotIn("ACT NOW", out)
        # a week well behind plus an unused 5h window: the idle window is the way to catch up
        behind = b.Pool("week", 80, b.WEEK, now + b.WEEK / 2)
        out = render.render([dict(row("claude:personal"), pools=[behind, idle5])], [], now, "t", "", b, width=100, color=False)
        self.assertIn("ACT NOW", out)
        # banked resets only raise the alarm when delegate is not sending the account work for lack of room
        res = [{"target": "claude:personal2", "kind": "full", "count": 3, "expires": now + timedelta(hours=5)}]
        for verdict, alarm in (("blocked", True), ("reserved", True), ("hold", False), ("metered", False), ("stale", False)):
            warn = render.attention([dict(row("claude:personal2", verdict), pools=[])], [],
                                    {"claude:personal2": []}, now, b=b, banked={"claude:personal2": res})
            self.assertEqual(any("banked" in t for _, t in warn), alarm, verdict)

    def test_a_budget_figure_nothing_renews_is_called_out(self):
        """From the row's own reading, whatever route text the decision gives: a held, a busy and a paced-run-due account
        all say it; a fresh figure, an account delegate is using and no decision say nothing."""
        now = datetime.now(timezone.utc)
        old = "budget 90% used as of 12-17, resets in 6d04h (read by slack-ai-budget-help, 8d old: no newer reading yet)"
        fresh = old.replace(", 8d old: no newer reading yet", "")
        one = old.replace("8d old", "1d old")
        no = {"state": "no", "why": "on hold (" + old + "); its next run is due in 2h"}
        due = {"state": "ok", "why": "behind pace: takes a run now and then", "held": True}
        busy = {"state": "busy", "why": "another run holds it"}
        for verdict, why, route, said in (("hold", old, no, "8 days old"), ("hold", old, due, "8 days old"),
                                          ("hold", old, busy, "8 days old"), ("hold", one, no, "1 day old"),
                                          ("hold", old, {"state": "ok", "why": "room"}, None), ("hold", fresh, no, None),
                                          ("hold", old, None, None), ("blocked", old, no, "8 days old"),
                                          # the figure is not what keeps these back: another reason, or nothing
                                          ("metered", old, no, None), ("metered", old, busy, None),
                                          ("metered", old, {"state": "left out", "why": "this session's own account"}, None),
                                          ("hold", old, {"state": "left out", "why": "this session's own account"}, None)):
            warn = render.attention([dict(row("codex:work", verdict, why=why), pools=[])], [], {"codex:work": []}, now, b=b,
                                    routes={"codex:work": route} if route else {})
            text = " ".join(t for _, t in warn if "budget figure" in t)
            self.assertEqual(bool(text), said is not None, (verdict, route, text))
            if said:
                self.assertIn(said, text)
                self.assertIn("slack-ai-budget-help", text)
            self.assertEqual("paced run" in text, said is not None and verdict == "hold", (verdict, route))

    def test_banked_lines_stay_inside_the_width(self):
        now = datetime.now(timezone.utc)
        e = {"target": "claude:personal2", "kind": "full", "count": 3, "expires": now - timedelta(days=3)}
        out = render.render([dict(row("claude:personal2"), pools=[b.Pool("week", 50, b.WEEK, now + b.WEEK / 2)])], [], now,
                            "t", "", b, width=100, color=False, banked={"claude:personal2": [e]})
        self.assertTrue(all(len(ln) <= 100 for ln in out.splitlines()), max(map(len, out.splitlines())))

    def test_every_account_summary_is_a_plain_sentence(self):
        now = datetime.now(timezone.utc)
        reset = now + timedelta(hours=16, minutes=40)
        pools = [b.Pool("1d", 0, b.DAY, reset), b.Pool("Gemini 5h", 7, b.H5, reset), b.Pool("week", 40, b.WEEK, now + b.WEEK / 2)]
        cases = [  # (verdict, why as budget.py words it) -> what the sentence must say
            ("blocked", "1d 0% <= 10% floor, rolls over in 16h40m", ["1-day window has 0% left", "keeps the last 10% unspent", "refills", "(in 16h40m)"]),
            ("blocked", "Gemini 5h 7% <= 10% floor, rolls over in 16h40m", ["Gemini 5-hour window has 7% left", "refills"]),
            ("hold", "1d 15% near its 10% floor, rolls over in 16h40m", ["On hold", "1-day window is down to 15%", "only when no other account has room"]),
            ("blocked", "Claude/GPT week empty, resets in 3d16h", ["Claude/GPT weekly window is used up", "usable again when it resets", "3d16h"]),
            ("hold", "week", ["On hold", "weekly window", "even spend", "target catches up"]),
            ("ok", "week", ["Available", "paced on its weekly window"]),
            ("surge", "surge: week 70% left, resets in 2d3h; its 5h windows can spend about 30% by then (1 window ~ 5% of the week): use each down to 20%", ["Use it hard", "weekly window has 70% left", "even run down to 20% left"]),
            ("blocked", "shared: no complete weekly reading", ["another person's account", "could not be read in full"]),
            ("blocked", "shared: week is about to reset", ["about to reset", "next week's quota"]),
            ("blocked", "shared lapse: 5h 90% used, keeping 20% left", ["5-hour window is 90% used", "keeps 20% for the owner"]),
            ("blocked", "shared lapse: week does not lapse and is 60% used", ["does not run out soon", "left for the owner"]),
            ("spare", lapse_why("shared lapse: week 10% used, resets in 8h: use each 5h window down to 30% left", 80), ["Use it", "resets in 8h", "5-hour window down to 30% left"]),
            ("blocked", "shared: owner active (5h 70% used), rolls over in 2h", ["its owner is using it", "5-hour window is 70% used", "refills"]),
            ("blocked", "shared: week 44% used > 33% share so far", ["weekly window is 44% used", "past the 33% share"]),
            ("ok", "shared: week 10% used of a 33% share so far", ["Available", "inside the 33% share"]),
            ("reserved", "anchor reserve: week 25% left <= the 30% floor kept for sessions and the scheduler, resets in 2d", ["your sessions run on", "last 30%", "week resets"]),
            ("reserved", "anchor reserve: no week reading, so no run may take it", ["could not be read", "your sessions run on"]),
            ("blocked", "week's allowance 100% used ($50 of $50) as of 12-10, resets in 3d (recorded figure)", ["Not used", "100% used", "as of 12-10", "used up"]),
            ("hold", "budget 80% used as of 12-10, resets in 9d (recorded figure, 5d old: refresh it with `delegate used`): behind pace", ["On hold", "5 days old", "falls back in line"]),
            ("ok", "week's allowance 10% used as of 12-14, resets in 5d (read by timer): under-used, use it", ["Available", "under-used"]),
            ("ok", "budget 20% used, plus 3 delegated runs since (about $3 counted) as of 12-29, resets in 9d (read by timer): under-used, use it",
             ["Available", "its budget was 20% used, plus 3 delegated runs since (about $3), as of 12-29", "under-used"]),
            ("hold", "budget 80% used ($1600 of $2000), plus 1 delegated runs since (about $1 counted) as of 12-29, resets in 9d "
                     "(recorded figure): behind pace", ["On hold", "was 80% used ($1600 of $2000), plus 1 delegated runs since", "falls back in line"]),
            ("metered", "budget 90% used as of 12-14, resets in 2d (recorded figure): past the budget, lowest models only", ["cheapest models"]),
            ("stale", "week", ["usage reading is old"]),
            ("logged out: run /login", "", ["Logged out", "cannot use it until then"]),
            ("not set up (no agy login)", "", ["Not set up", "until then"]),
            ("error: no usage figures", "", ["Could not be read", "skips it"]),
        ]
        for verdict, why, want in cases:
            x = dict(row("claude:personal2", verdict, why=why), pools=pools)
            text = render.summary(x, now)
            for w in want:
                self.assertIn(w, text, f"{verdict}: {why}")
            for jargon in ("floor", "<=", "rolls over", "R="):
                self.assertNotIn(jargon, text, f"{verdict}: {why}")
            self.assertTrue(text[0].isupper() and text.endswith("."), text)
        # the page uses it for the heading, wrapped within 100 columns
        out = render.render([dict(row("codex:personal", "blocked", why="1d 0% <= 10% floor, rolls over in 16h40m"), pools=pools)],
                            [], now, "t", "", b, width=100)
        self.assertIn("codex:personal  Paused: its 1-day window has 0% left", out)
        self.assertNotIn("floor", out)
        self.assertTrue(all(len(ln) <= 100 for ln in out.splitlines()))

    def test_banked_resets_are_shown_and_an_idle_short_window_is_loud_only_when_it_matters(self):
        now = datetime.now(timezone.utc)
        red = "\033[31;1m"
        h5 = b.Pool("5h", 100, b.H5, now + b.H5 * 0.4)  # nothing used: "idle", the internal name for this
        week_ahead = b.Pool("week", 56, b.WEEK, now + b.WEEK * 0.75)  # 44% used, 18 ahead: nothing to catch up on
        week_behind = b.Pool("week", 100, b.WEEK, now + b.WEEK * 0.75)  # nothing used, well behind
        soon = {"target": "claude:personal2", "kind": "full", "count": 3, "expires": now + timedelta(hours=5)}
        gone = dict(soon, expires=now - timedelta(hours=17))
        held = row("claude:personal2", "blocked", why="shared: week 44% used > 33% share so far")
        # held by delegate with live banked resets: say what they are and that they are being lost
        out = render.render([dict(held, pools=[h5, week_ahead])], [], now, "t", "", b, width=100, color=True,
                            banked={"claude:personal2": [soon]})
        self.assertIn("3 banked full resets (refills the 5-hour window and the weekly limit): expire", out)
        self.assertIn("they are lost unless used", out)
        self.assertTrue(any("<< ACT NOW" in ln for ln in out.splitlines()))  # within 2 days
        self.assertFalse(any(red in ln and "5-hour" in ln and "nothing used in this window" in ln for ln in out.splitlines()),
                         "the week is ahead, so the idle 5-hour window loses nothing that matters")
        # an expired declaration is said once, dimly, not dropped
        out = render.render([dict(held, pools=[h5, week_ahead])], [], now, "t", "", b, width=100, banked={"claude:personal2": [gone]})
        self.assertIn("ran out", out)
        self.assertIn("17h00m ago", out)
        self.assertNotIn("NEEDS ACTION", out)
        # a usable account with an idle 5-hour window and a week that is behind: loud
        ok = row("claude:personal2", "ok")
        out = render.render([dict(ok, pools=[h5, week_behind])], [], now, "t", "", b, width=100, color=True)
        self.assertTrue(any("5-hour" in ln and "used 0%" in ln for ln in out.splitlines()))
        self.assertIn("nothing used in this window", out)
        # a usable account whose week is ahead: not an alarm
        out = render.render([dict(ok, pools=[h5, week_ahead])], [], now, "t", "", b, width=100, color=True)
        self.assertNotIn(red + "5-hour", out)
        self.assertNotIn("nothing used in this window", out)
        self.assertNotIn("idle", out)  # the internal name never reaches the page
        self.assertIn("room left unused is lost then", out)

    def test_models_each_account_sends_work_to_and_what_answered_lately(self):
        now = datetime.now(timezone.utc)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        log = os.path.join(d, "runs.jsonl")
        def rec(days, *res):
            return json.dumps({"at": (now - timedelta(days=days)).isoformat(timespec="seconds"), "results": list(res)})
        with open(log, "w") as f:
            f.write("\n".join([
                rec(1, {"target": "claude:personal2", "ok": True, "model": "opus"}, {"target": "claude:personal2", "ok": True, "model": "opus"},
                    {"target": "claude:personal2", "ok": True, "model": "sonnet"}, {"target": "codex:personal", "ok": False, "fail": "quota"}),
                rec(30, {"target": "claude:personal2", "ok": True, "model": "haiku"}),  # too old
                "not json", "{}"]) + "\n")
        got = cli.recent_models(now, path=log)
        self.assertEqual(got, {"claude:personal2": {"opus": 2, "sonnet": 1}})  # failures and old runs do not count
        self.assertEqual(cli.recent_models(now, path=os.path.join(d, "none")), {})
        acc = [dict(row("claude:personal2"), pools=[]), dict(row("codex:personal"), pools=[])]
        models = {"claude:personal2": {"kinds": {"lookup": "haiku", "review": "sonnet", "audit": "sonnet"}, "recent": got["claude:personal2"]},
                  "codex:personal": {"kinds": {"lookup": "gpt-6-luna", "review": "gpt-6-luna", "audit": "gpt-6-luna"}, "recent": {}}}
        out = render.render(acc, [], now, "t", "", b, width=100, models=models)
        self.assertIn("model by kind of job: lookup haiku, review sonnet, audit sonnet", out)
        self.assertIn("answered in the last 7 days: opus x2, sonnet x1", out)
        self.assertIn("model by kind of job: always gpt-6-luna", out)
        self.assertIn("answered in the last 7 days: no runs", out)
        flat = " ".join(out.split())
        self.assertIn("an agent picks how demanding the job is (lookup, review or audit), not a model", flat)
        self.assertIn("DELEGATE_MODEL forces one model, but only when every account in the run is the same CLI and model family", flat)
        self.assertTrue(all(len(ln) <= 100 for ln in out.splitlines()))
        self.assertNotIn("Models:", render.render(acc, [], now, "t", "", b, width=100))  # nothing known: nothing said

    def test_models_view_survives_a_failing_matrix_and_long_lines_fit(self):
        now = datetime.now(timezone.utc)
        with unittest.mock.patch.object(cli.mdl, "matrix", side_effect=RuntimeError("boom")):
            self.assertEqual(cli.models_view(["claude:personal"], now), {})
        long_ = {"kinds": {"lookup": "a-very-long-model-name-" + "x" * 30, "review": "b" * 40, "audit": "c" * 40},
                 "recent": {f"model-{i}-" + "y" * 20: 9 for i in range(8)}}
        for ln in render.models_lines(long_, 100):
            self.assertLessEqual(len(ln), 100)

    def test_unused_account_reminder_requires_all_long_windows_and_a_usable_account(self):
        now = datetime.now(timezone.utc)
        week = b.Pool("week", 100, b.WEEK, now + b.WEEK)
        sub = b.Pool("week opus", 100, b.WEEK, week.reset, "opus")
        x = dict(row("claude:personal"), pools=[week, sub])
        out = render.render([x], [], now, "t", "", b, color=True)
        self.assertIn("nothing used at all", out)
        self.assertNotIn("\033[31", out)
        self.assertNotIn("nothing used at all", b_render([dict(x, verdict="hold")], now, 100))
        sub.left = 95
        self.assertNotIn("nothing used at all", b_render([x], now, 100))

    def test_model_catch_up_and_reset_time(self):
        now = datetime.now(timezone.utc)
        sub = b.Pool("week opus", 90, b.WEEK, now + timedelta(hours=3), "opus")
        x = dict(row("claude:personal"), pools=[sub])
        out = b_render([x], now, 100)
        self.assertIn("week (opus): behind", out)
        self.assertIn("in 3h", out)
        self.assertNotIn("will lapse", out)

    def test_a_spent_account_week_stops_the_model_catch_up(self):
        now = datetime.now(timezone.utc)
        pools = [b.Pool("week", 0, b.WEEK, now + b.DAY), b.Pool("week opus", 90, b.WEEK, now + b.DAY, "opus")]
        out = b_render([dict(row("claude:personal"), pools=pools)], now, 100)
        self.assertNotIn("a day to catch up", out)
        self.assertNotIn("catch up before", out)

    def test_a_spent_short_window_does_not_hide_a_certain_loss(self):
        now = datetime.now(timezone.utc)
        spent = b.Pool("5h", 0, b.H5, now + timedelta(hours=1))
        week = b.Pool("week", 90, b.WEEK, now + b.DAY)
        self.assertEqual(b.account_pacing([(spent, None), (week, {"level": "bad"})])["level"], "bad")
        self.assertEqual(b.account_pacing([(spent, None), (week, {"level": "warn"})])["level"], "blocked")

    def test_loss_before_idle(self):
        now = datetime.now(timezone.utc)
        week = b.Pool("week", 80, b.WEEK, now + 4 * b.DAY)
        idle = b.Pool("5h", 100, b.H5, now + b.H5 / 2)
        x = dict(row("claude:personal"), pools=[idle, week])
        loss = dict(row("claude:personal2"), pools=[b.Pool("week", 90, b.WEEK, now + b.DAY)])
        out = " ".join(b_render([x, loss], now, 100).split())
        self.assertLess(out.index("will lapse"), out.index("ACT NOW"))

    def test_catch_up_rate_and_time_left(self):
        now = datetime.now(timezone.utc)
        week = b.Pool("7d", 80, b.WEEK, now + 4 * b.DAY)
        x = dict(row("codex:personal"), pools=[week])
        self.assertIn("20% a day", b_render([x], now, 100))
        week.reset = now + timedelta(hours=3)
        self.assertIn("in 3h", b_render([x], now, 100).split("NEEDS ACTION")[1].split("\n\n")[0])

    def test_key_covers_short_empty_unknown_and_lapsing(self):
        now = datetime.now(timezone.utc)
        pools = [b.Pool("5h", 0, b.H5, now + b.H5), b.Pool("week", 90, b.WEEK, now + b.DAY),
                 b.Pool("week opus", 40, b.WEEK, None, "opus")]
        out = b_render([dict(row("claude:personal"), pools=pools)], now, 100)
        for word in ("used up", "?", "will lapse"):
            self.assertIn(word + " =", out)
        self.assertNotIn("blocked =", out)

    def test_held_account_header_stays_dim_on_pace(self):
        now = datetime.now(timezone.utc)
        x = dict(row("claude:personal"), pools=[b.Pool("week", 50, b.WEEK, now + b.WEEK / 2)])
        for verdict, route in (("hold", "ok"), ("blocked", "no"), ("ok", "busy")):
            decision = {"accounts": {x["target"]: {"state": route, "why": "test"}}}
            out = render.render([dict(x, verdict=verdict)], [], now, "t", "", b, decision=decision, color=True)
            self.assertNotIn("\033[32mclaude:personal", out)

    def test_weekly_only_in_both_views(self):
        now = datetime.now(timezone.utc)
        week = b.Pool("week", 45, b.WEEK, now + timedelta(hours=1))
        self.rs = [dict(row("claude:personal"), pools=[week])]
        facts = {"first": now.timestamp() - 5 * 86400, "obs": 9}
        with unittest.mock.patch.object(render, "plan_facts", return_value={"claude:personal": facts}), \
                unittest.mock.patch.object(cli, "decision_for", return_value={}):
            for seen, lost in ((None, 0), (now.timestamp() - 3600, 37)):
                facts["last_5h"] = seen
                out = self.output()
                self.assertEqual("will lapse" in out, bool(lost))
                self.assertEqual(json.loads(self.output("--json"))["accounts"][0]["pacing"]["lost"], lost)

    def test_only_lapsing_is_red(self):
        now = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
        week = b.Pool("week", 95, b.WEEK, now + 6 * b.DAY)
        x = dict(row("claude:personal"), pools=[week])
        out = render.render([x], [], now, "t", "", b, color=True)
        self.assertIn("catch up", out)
        self.assertNotIn("\033[31", out)
        week.reset = now + b.DAY
        out = render.render([x], [], now, "t", "", b, color=True)
        self.assertTrue(any("\033[31;1m" in ln and "will lapse" in ln for ln in out.splitlines()))
        week.left, week.reset = 100, now + b.WEEK
        out = render.render([x], [], now, "t", "", b, color=True)
        self.assertIn("not started", out)
        self.assertNotIn("\033[31", out)

    def test_login_and_failed_reading_are_actions(self):
        now = datetime.now(timezone.utc)
        out = render.render([dict(row("claude:personal", "error: no usage figures"), pools=[])],
                            [row("codex:work", "logged out: run login")], now, "t", "", b, width=100)
        self.assertIn("codex:work: needs a login", out)
        self.assertIn("usage reading failed", out)

    def test_narrow_width_never_wraps_rows(self):
        now = datetime.now(timezone.utc)
        self.rs = [dict(row("claude:personal"), pools=[b.Pool("week", 50, b.WEEK, now + timedelta(days=3))])]
        out = b_render(self.rs, now, width=60)
        self.assertTrue(all(len(ln) <= 60 for ln in out.splitlines()))

    def test_reset_times_say_the_day_and_model_limits_and_color_render(self):
        now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
        self.assertIn("Dec", render.local_reset(now + timedelta(days=7, hours=-2), now))
        self.assertEqual(render.local_reset(now, now), "today " + now.astimezone().strftime("%H:%M"))
        self.assertIn("Dec", render.local_reset(now - timedelta(days=3), now))  # a past day is not "Fri": that reads as the next one
        m = b.Pool("Opus week", 4, b.WEEK, now + timedelta(days=2), model="opus")
        x = dict(row("claude:personal"), pools=[m, b.Pool("week", 50, b.WEEK, now + timedelta(days=3))])
        out = render.render([x], [], now, "t", "", b, width=100)
        self.assertIn("week (opus)", out)  # a one-model limit is a window of its own on the page
        colored = render.render([x], [], now, "t", "", b, width=100, color=True)
        self.assertIn("\033[", colored)
        self.assertTrue(all(len(ln) <= 40 for ln in render.render([x], [], now, "t", "", b, width=40).splitlines()))

    def test_render_color_only_on_a_tty_and_not_with_no_color(self):
        class T(io.StringIO):
            def isatty(self):
                return True
        self.assertTrue(render.want_color(T(), {}))
        self.assertFalse(render.want_color(T(), {"NO_COLOR": "1"}))
        self.assertFalse(render.want_color(io.StringIO(), {}))

    def test_the_plan_for_each_week(self):
        now = datetime.now(timezone.utc)
        early = b.Pool("week", 98, b.WEEK, now + timedelta(days=2))  # 2% used with two days to go: far behind
        on = b.Pool("week", 100 - round(b.total_line(0.5)), b.WEEK, now + b.WEEK / 2)
        self.rs = [dict(row("claude:personal"), pools=[early]), dict(row("codex:personal"), pools=[on])]
        out = self.output()
        self.assertIn("will lapse", out)
        self.assertIn("on pace", out)
        data = json.loads(self.output("--json"))
        self.assertEqual([[pl["state"] for pl in a["plan"]] for a in data["accounts"]], [["behind"], ["on"]])

    def test_a_metered_row_on_pace_shows_its_recorded_figure(self):
        self.rs = [row("codex:work", "metered", None, "budget 20% used as of 12-10, resets in 19d (recorded figure)")]
        self.assertIn("20% used as of 12-10", " ".join(self.output().split()))

    def test_a_recorded_month_is_shown(self):
        self.rs = [row("codex:work", "hold", 0.5, "budget 75% used as of 12-10, resets in 19d (recorded figure): behind pace")]
        self.assertIn("75% used as of 12-10", " ".join(self.output().split()))

    def test_every_account_that_exists_here_is_listed_whatever_the_machine(self):
        for profile in ("work", "personal"):
            self.profile = profile
            self.rs = [row(t) for t in b.TARGETS]
            out = self.output()
            for t in b.TARGETS:
                self.assertIn(t, out, f"{profile} machine")
            self.assertEqual(set(self.read_targets), set(b.TARGETS))

    def test_logged_out_target_only_appears_in_needs_action_with_instruction(self):
        self.rs = [row("codex:work", "logged out: run `codex login`"), row("claude:work")]
        out = self.output()
        self.assertNotIn("codex:work  ", out)  # no account block for it
        self.assertIn("codex:work: needs a login: logged out: run `codex login`", out)

    def test_windows_are_shortest_first_and_show_the_percent_used(self):
        x = row("claude:personal")
        now = datetime.now(timezone.utc)
        x["pools"] = [b.Pool("week", 60, timedelta(days=7), now + timedelta(days=3)),
                      b.Pool("5h", 35, timedelta(hours=5), now + timedelta(hours=2))]
        self.rs = [x]
        out = self.output()
        self.assertLess(out.index("5-hour "), out.index("week "))
        self.assertIn("used 65%", out)
        self.assertIn("used 40%", out)

    def test_metered_line_says_billed_per_token_without_windows(self):
        self.rs = [row("codex:work", "metered", why="no quota: org")]
        out = self.output()
        self.assertIn("codex:work", out)
        self.assertIn("billed per token", out)
        self.assertNotIn("resets", out)

    def test_pacing_from_cached_ratios_and_account_priority(self):
        now = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
        week = b.Pool("week", 95, b.WEEK, now + 6 * b.DAY)
        month = b.Pool("month", 0, 30 * b.DAY, now + 10 * b.DAY)
        self.rs = [dict(row("claude:personal"), pools=[week, month]),
                   dict(row("claude:personal2"), pools=[week, b.Pool("week opus", 50, b.WEEK, now + b.DAY, "opus")]),
                   dict(row("codex:personal"), pools=[b.Pool("5h", 50, b.H5, now + timedelta(hours=1)),
                                                         b.Pool("7d", None, b.WEEK, now + b.DAY)])]
        cache = {"claude:personal2": {"ratio": {"d5": 200, "dw": 6}}}
        with unittest.mock.patch.object(b, "load_cache", return_value=cache), \
                unittest.mock.patch.object(cli, "decision_for", return_value={}), \
                unittest.mock.patch.object(cli, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            data = json.loads(self.output("--json"))
            out = self.output()
        self.assertEqual(data["legend"], {"marker": "target pace", "levels": [["good", "on pace"], ["warn", "underused"],
                         ["low", "overused"], ["bad", "will lapse"], ["blocked", "blocked"]]})
        blocked, bad, short = data["accounts"]
        self.assertEqual(blocked["pacing"]["state"], "empty")
        self.assertEqual(blocked["pools"][0]["pacing"]["lost"], 95)
        self.assertEqual(bad["pacing"], bad["pools"][0]["pacing"])
        self.assertEqual((bad["summary"]["state"], bad["summary"]["left"]), ("ok", 0.95))
        self.assertEqual(set(data["total"]), {"left", "target"})
        self.assertEqual(set(bad["pacing"]), {"state", "level", "word", "detail", "used", "target_used",
                                              "marker_left", "lost", "estimated"})
        self.assertEqual((bad["pacing"]["lost"], bad["pacing"]["level"]), (8, "bad"))
        self.assertNotIn("pacing", bad["pools"][1])
        self.assertIsNone(short["pacing"])
        self.assertNotIn("pacing", short["pools"][1])
        self.assertIn("target pace", out)
        self.assertIn("will lapse", out)
        self.assertIn("8% can no longer be used before the reset", " ".join(out.split()))

    def test_json_has_machine_accounts_and_unauthenticated(self):
        self.rs = [row("codex:work", "metered", why="no quota: org"),
                   row("claude:work", "not set up (run login)")]
        data = json.loads(self.output("--json"))
        self.assertEqual(data["machine"], "work machine")
        self.assertEqual([x["target"] for x in data["accounts"]], ["codex:work"])
        self.assertEqual(data["unauthenticated"], [{"target": "claude:work", "why": "not set up (run login)"}])
        self.assertIn("now", data)
        self.assertIn("verdict", data["accounts"][0])

    def test_unmade_home_is_shown_when_machine_json_lists_the_account(self):
        self.profile = "personal"
        patcher = unittest.mock.patch.object(b, "machine_facts", lambda: {"profile": "personal", "personal2_accounts": ["agy"]})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.rs = [row("agy:personal2", "not set up (no agy login for this account)")]
        out = self.output()
        self.assertIn("agy:personal2", out)
        self.assertIn("not set up", out)

    def test_personal2_expected_needs_a_personal_machine_and_a_list(self):
        for facts, tool, want in (({"profile": "personal", "personal2_accounts": ["agy"]}, "agy", True),
                                  ({"profile": "personal", "personal2_accounts": ["agy"]}, "claude", False),
                                  ({"profile": "personal"}, "agy", False),
                                  ({"profile": "work", "personal2_accounts": ["agy"]}, "agy", False),
                                  ({"profile": "personal", "personal2_accounts": "agy"}, "agy", False)):
            with unittest.mock.patch.object(b, "machine_facts", lambda facts=facts: facts), \
                    unittest.mock.patch.object(b, "machine_profile", lambda facts=facts: facts.get("profile")):
                self.assertEqual(b.personal2_expected(tool), want, (facts, tool))

    def test_work_login_missing_is_a_fault_only_where_work_accounts_are_expected(self):
        for facts, tool, want in (({"profile": "personal"}, "codex", False),
                                  ({"profile": "work"}, "codex", True),
                                  ({"profile": "personal", "work_accounts": ["claude"]}, "claude", True),
                                  ({"profile": "personal", "work_accounts": ["claude"]}, "codex", False),
                                  ({"profile": "work", "work_accounts": []}, "codex", False)):
            with unittest.mock.patch.object(b, "machine_facts", lambda facts=facts: facts), \
                    unittest.mock.patch.object(b, "machine_profile", lambda facts=facts: facts.get("profile")):
                self.assertEqual(b.work_expected(tool), want, (facts, tool))

    def test_a_probe_that_timed_out_is_not_a_needs_action_row(self):
        # A busy machine kills slow probes: the account is fine, the reading just did not arrive.
        self.rs = [row("claude:personal"), row("agy:personal2", "error: agy did not answer in time"),
                   row("codex:personal", "error: codex login status: TimeoutExpired"),
                   row("agy:personal", "error: no usage figures (garbled)")]
        out = self.output()
        action = out.split("NEEDS ACTION")[1].split("\n\n")[0]
        self.assertNotIn("agy:personal2", action)
        self.assertNotIn("codex:personal", action)
        self.assertIn("agy:personal: the usage reading failed", action)  # a real failure still is one
        self.assertIn("agy:personal2  Not read this time", out)
        self.assertIn("the reading timed out", out)

    def test_an_unstarted_window_has_no_target_of_zero(self):
        now = datetime.now(timezone.utc)
        fresh = b.Pool("Gemini week", 100, b.WEEK, now + b.WEEK)  # agy leaves the reset blank: the clock starts at first use
        self.rs = [row("claude:personal"), dict(row("agy:personal2"), pools=[fresh])]
        out = self.output()
        line = next(ln for ln in out.splitlines() if "not started" in ln)
        self.assertNotIn("target", line)
        self.assertIn("used 0%", line)

    def test_an_agy_window_shows_real_use_once_it_has_started(self):
        now = datetime.now(timezone.utc)
        # as parse_agy reads a window agy has started: a real reset time and less than 100% left
        pools = b.parse_agy("Gemini Models\tWeekly Limit Remaining\t80%\t" + (now + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
                            + "\nGemini Models\tFive Hour Limit Remaining\t90%\t" + (now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
                            + "\n", "personal2", now)
        out = render.render([row("claude:personal"), dict(row("agy:personal2"), pools=pools)], [], now, "t", "", b, width=100)
        week = next(ln for ln in out.splitlines() if ln.strip().startswith("week") and "used 20%" in ln)
        self.assertRegex(week, r"target \d+%")
        self.assertNotIn("not started", week)
        self.assertIn("used 10%", out)

    def test_a_plan_without_a_five_hour_window_is_learned_from_readings_not_named(self):
        now = datetime.now(timezone.utc)
        t0 = now.timestamp()
        week = b.Pool("week", 90, b.WEEK, now + timedelta(days=3))
        accounts = [dict(row("claude:personal"), pools=[week])]
        weekly = {"tier": "plan-x", "first": t0 - 5 * 86400, "last_5h": None, "obs": 9}
        out = render.render(accounts, [], now, "test", "claude:personal", b, facts={"claude:personal": weekly})
        self.assertIn("none seen in 9 readings of use over 5 days: weekly limit only (plan: plan-x)", out)
        for name in ("Ultra", "Max 20x", "Pro"):  # no table of plan names to go stale
            self.assertNotIn(name, out)
        few = dict(weekly, obs=2)  # time alone proves nothing: a window that is not open is not reported
        self.assertIn("none seen in 2 readings of use so far", render.five_hour_note(few, now))
        young = dict(weekly, first=t0 - 3600)
        self.assertIn("so far", render.five_hour_note(young, now))
        seen = dict(weekly, last_5h=t0 - 86400, obs=0)
        self.assertIn("not open now (last seen 1d0h ago)", render.five_hour_note(seen, now))
        old = dict(weekly, last_5h=t0 - 40 * 86400, first=t0 - 40 * 86400, obs=9)
        self.assertIn("weekly limit only", render.five_hour_note(old, now))  # a sighting ages out
        self.assertIn("not reported now", render.five_hour_note(None, now))
        long_id = dict(weekly, tier="x" * 80)
        self.assertLessEqual(len(render.five_hour_note(long_id, now)), 100)

    def test_the_plan_id_is_what_the_status_names_and_a_blank_one_is_no_answer(self):
        self.assertEqual(render.tier_of({"planTier": "id-l", "subscriptionType": "max"}), "id-l")
        self.assertEqual(render.tier_of({"subscriptionType": "max"}), "max")
        self.assertEqual(render.tier_of({"planTier": None, "subscriptionType": "max"}), "max")
        for st in ({"planTier": "", "subscriptionType": "max"}, {"planTier": "  "}, {}, [], None, {"planTier": 5}):
            self.assertIn(render.tier_of(st), ("", "  ", None), st)  # never the other id for a blank one
        self.assertNotEqual(render.tier_of({"planTier": "", "subscriptionType": "max"}), "max")

    def test_plan_facts_learn_once_cache_and_survive_junk(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "plans.json")
        now = datetime.now(timezone.utc)
        week = b.Pool("week", 90, b.WEEK, now + timedelta(days=3))
        h5 = b.Pool("session 5h", 90, b.H5, now + timedelta(hours=2))
        used_more = b.Pool("week", 85, b.WEEK, now + timedelta(days=3))  # the week moved: the account was used
        asked = []
        def status(t):
            asked.append(t)
            return "id-" + t[-1]
        def acc(age, *p):
            return [dict(row("claude:personal"), pools=[week], age=age), dict(row("claude:personal2"), pools=list(p), age=age)]
        t0 = now.timestamp()
        got = real_plan_facts(acc(0, h5, week), path, status, t0, b=b)
        self.assertEqual(got["claude:personal"]["tier"], "id-l")
        self.assertEqual(got["claude:personal"]["first"], t0)  # watched from now: nothing is invented from the past
        self.assertEqual(got["claude:personal"]["obs"], 0)  # the first reading is only a baseline
        self.assertEqual(got["claude:personal2"]["last_5h"], t0)
        again = real_plan_facts(acc(0, h5, week), path, status, t0 + 60, b=b)  # the same reading is not counted twice
        self.assertEqual(again["claude:personal"]["obs"], 0)
        self.assertEqual(len(asked), 2)  # a weekly read, not one per run
        idle = real_plan_facts(acc(0, h5, week), path, status, t0 + 3600, b=b)
        self.assertEqual(idle["claude:personal"]["obs"], 0)  # an unused account proves nothing about its limits
        rows = [dict(row("claude:personal"), pools=[used_more], age=0), dict(row("claude:personal2"), pools=[h5, week], age=0)]
        more = real_plan_facts(rows, path, status, t0 + 7200, b=b)
        self.assertEqual(more["claude:personal"]["obs"], 1)
        later = real_plan_facts(acc(0, h5, week), path, status, t0 + 8 * 86400, b=b)
        self.assertEqual(len(asked), 4)  # a week-old read is taken again
        self.assertEqual(later["claude:personal2"]["last_5h"], t0 + 8 * 86400)
        keep = real_plan_facts(acc(0, used_more), path, lambda t: None, t0 + 16 * 86400, b=b)  # a failed read keeps the id
        self.assertEqual(keep["claude:personal"]["tier"], "id-l")
        self.assertEqual(keep["claude:personal2"]["obs"], 1)  # and a missing window counts only after the last one
        for i, blank in enumerate(("", "  ", "\n")):  # a status that names no plan is a failed read too, not a new plan
            erased = real_plan_facts(acc(0, used_more), path, lambda t: blank, t0 + (30 + 10 * i) * 86400, b=b)
            self.assertEqual(erased["claude:personal"]["tier"], "id-l", repr(blank))
        for stored in ("  ", "\n"):  # a blank id already stored is no id: it is asked again, and never shown
            with open(path, "w") as f:
                json.dump({"claude:personal": {"tier": stored, "at": t0 + 90 * 86400 - 4000}}, f)
            got = real_plan_facts(acc(0, week), path, lambda t: "  \npro ", t0 + 90 * 86400, b=b)
            self.assertEqual(got["claude:personal"]["tier"], "pro", repr(stored))  # one line, no padding
        fresh = os.path.join(d, "new.json")
        real_plan_facts(acc(0, week), fresh, lambda t: None, t0, b=b)
        calls = []
        real_plan_facts(acc(0, week), fresh, lambda t: calls.append(t), t0 + 60, b=b)
        self.assertEqual(calls, [])  # nothing known and a read just failed: wait before asking again
        for text in ("[]", "not json", '{"claude:personal": {"first": "x", "at": "y", "last_5h": [], "obs": "z"}}'):
            with open(path, "w") as f:
                f.write(text)
            self.assertIn("claude:personal", real_plan_facts(acc(0, week), path, status, t0, b=b))
        for junk in ("Infinity", "NaN", "1e400", "-5"):  # json.load accepts these: none may crash or print a negative count
            with open(path, "w") as f:
                f.write('{"claude:personal": {"obs": %s, "first": %s, "last_5h": %s, "used": %s}}' % (junk, junk, junk, junk))
            got = real_plan_facts(acc(0, week), path, status, t0, b=b)["claude:personal"]
            self.assertGreaterEqual(got["obs"], 0)
        self.assertIn("1 reading of use so far", render.five_hour_note({"first": t0, "obs": 1}, now))

    def test_missing_work_login_on_a_personal_machine_is_not_listed(self):
        self.rs = [row("claude:personal"), row("codex:work", "logged out: run login"),
                   dict(row("claude:work", "ok"), pools=[])]
        with unittest.mock.patch.object(b, "machine_facts", lambda: {"profile": "personal"}), \
                unittest.mock.patch.object(b, "machine_profile", lambda: "personal"):
            out = self.output()
        self.assertNotIn("codex:work", out)
        self.assertIn("claude:work", out)  # logged in: shown whatever the machine
        self.assertIn('tk feedback "what you saw"', out)  # how to report a view that looks wrong
        self.assertNotIn("needs a login", out)
        self.assertNotIn("Usable now", out)  # what a run would do, not a count of readings
        self.assertIn("For a default review run delegate would start on: claude:work", out)

    def test_agy_personal_is_left_out_on_a_mac_only(self):  # its login is in the Keychain, which the macOS box hides
        for plat, left in (("darwin", True), ("linux", False)):
            with unittest.mock.patch.object(sys, "platform", plat):
                self.assertEqual(bool(cli.left_out("agy:personal", None, False, False, ())), left, plat)
                self.assertEqual(bool(cli.left_out("agy-claude:personal", None, False, False, ())), left, plat)

    def test_unmade_home_of_another_persons_account_is_left_out(self):
        self.profile = "personal"
        self.rs = [row("agy:personal2", "not set up (no agy login for this account)"),
                   row("claude:personal2", "logged out: start a session in that profile and run /login")]
        with unittest.mock.patch.object(b, "machine_facts", lambda: {"profile": "personal", "personal2_accounts": ["claude"]}):
            out = self.output()  # whatever this machine's own machine.json lists
        self.assertNotIn("agy:personal2", out)
        self.assertIn("claude:personal2: needs a login: logged out", out)

    def test_each_agy_target_shows_its_own_pools_in_text_and_json(self):
        now = datetime.now(timezone.utc)
        pools = [b.Pool("Gemini week", 40, timedelta(days=7), now + timedelta(days=3)),
                 b.Pool("Claude/GPT week", 20, timedelta(days=7), now + timedelta(days=4))]
        b.rows = self.saved[0]
        reads = lambda targets, *a: {t: (pools, 5) if "agy" in t and not t.endswith(":personal2") else ("logged out: x", 5) for t in targets}
        patch = unittest.mock.patch.object(b, "readings", reads)
        patch.start()
        self.addCleanup(patch.stop)
        out = self.output()
        self.assertEqual(out.count("used 60%"), 1)  # the Gemini week, only on agy:personal
        self.assertEqual(out.count("used 80%"), 1)  # the Claude/GPT week, only on agy-claude:personal
        data = json.loads(self.output("--json"))
        self.assertEqual({x["target"]: [p["name"] for p in x["pools"]] for x in data["accounts"]},
                         {"agy:personal": ["Gemini week"], "agy-claude:personal": ["Claude/GPT week"]})

    def test_missing_claude_5h_noted_only_for_account_wide_pools(self):
        now = datetime.now(timezone.utc)
        x = row("claude:personal")
        x["pools"] = [b.Pool("week", 60, timedelta(days=7), now + timedelta(days=3)),
                      b.Pool("opus 5h", 50, timedelta(hours=5), now + timedelta(hours=2), "opus")]
        self.rs = [x]
        self.assertIn("not reported now", self.output())
        x["pools"].append(b.Pool("session 5h", 40, timedelta(hours=5), now + timedelta(hours=2)))
        self.assertNotIn("not reported", self.output())

    def test_tokens_says_what_run_does_for_a_busy_account_and_never_probes(self):
        """Today's contradiction: another session's run held both shared accounts, `tokens` said they were available and
        `run` refused. Now each account's line is the decision `run` takes, in the compact and JSON views."""
        self.profile = "personal"
        self.rs = [row("claude:personal"), row("claude:personal2", "ok"), row("agy:personal2", "ok"),
                   row("codex:personal", "blocked", why="1d 0% <= 10% floor")]
        saved_cache = b.load_cache
        self.addCleanup(setattr, b, "load_cache", saved_cache)
        b.load_cache = lambda: {}  # nor the readings this machine took
        saved = cli.slot_held, cli.leases_active
        self.addCleanup(lambda: (setattr(cli, "slot_held", saved[0]), setattr(cli, "leases_active", saved[1])))
        cli.leases_active = lambda *a, **k: []
        cli.slot_held = lambda t, k=0: t in ("claude:personal2", "agy:personal2") and k == 0
        asked = []
        orig = b.rows
        b.rows = lambda targets, now, *a, **k: asked.append(k.get("probe_shared")) or orig(targets, now, *a, **k)
        compact = self.output()
        self.assertIn("BUSY", compact)
        flat = " ".join(compact.split())  # the summary wraps wherever the width falls
        self.assertIn("busy with another delegated run", flat)
        self.assertIn("For a default review run delegate would refuse", flat)
        self.assertIn("busy: ", flat)
        self.assertNotIn("Usable now", compact)
        data = json.loads(self.output("--json"))["delegate"]
        self.assertEqual(data["accounts"]["claude:personal2"]["state"], "busy")
        self.assertEqual(data["targets"], [])
        self.assertFalse(any(asked), "the view reads the last reading only: no request on an owner's account")
        cli.slot_held = lambda t, k=0: False  # the runs end: the same view now says a run starts
        self.assertIn("For a default review run delegate would start on:", self.output())

    def test_stale_shared_reading_counts_as_usable(self):
        self.profile = "personal"
        self.rs = [row("claude:personal2", "stale"), row("claude:personal", "blocked")]
        out = self.output()
        self.assertIn("For a default review run delegate would start on: claude:personal2", " ".join(out.split()))
        self.assertEqual(json.loads(self.output("--json"))["delegate"]["accounts"]["claude:personal2"]["state"], "ok")


class Feedback(unittest.TestCase):
    """`tk feedback "text"`: one `agent-issue add` for the skill's repository. The report may reach a public issue, so it carries
    each account's state, a reason from a fixed list and its reading's age, and nothing delegate printed."""

    def setUp(self):
        self.calls, self.have, self.run_error = [], {"agent-issue"}, None
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

        def fake_run(cmd, input=None, **kw):
            self.calls.append((cmd, input))
            if self.run_error:
                raise self.run_error
            return subprocess.CompletedProcess(cmd, 0, "", "")
        now = datetime.now(timezone.utc).timestamp()
        patches = [unittest.mock.patch.object(cli.subprocess, "run", fake_run),
                   unittest.mock.patch.object(cli.shutil, "which", lambda n: f"/bin/{n}" if n in self.have else None),
                   unittest.mock.patch.object(b, "HOME", self.tmp),
                   unittest.mock.patch.object(cli, "decision_for", self.decision),
                   unittest.mock.patch.object(b, "load_cache", lambda: {"agy:personal2": {"at": now - 7300}}),
                   unittest.mock.patch.object(b, "caller", lambda: ("claude", "claude:personal")),
                   unittest.mock.patch.object(b, "machine_profile", lambda: "personal"),
                   unittest.mock.patch.dict(os.environ, {"DELEGATE_CONTENT": "open"})]
        for pt in patches:
            pt.start()
            self.addCleanup(pt.stop)

    def decision(self, now, kind="review"):
        return {"accounts": {"codex:work": {"state": "no", "why": "budget 97% used ($1,800 of $2,000) read by an-internal-tool"},
                             "agy:personal2": {"state": "busy", "why": "busy with another delegated run (free by 19:45Z)"},
                             "codex:personal": {"state": "no", "why": "Error: 401 token sk-abc rejected by 10.1.2.3"}},
                "targets": [], "instead": "not started: $9,999 budget, tell the owner at secret@example.org",
                "notes": [], "summary": "x"}

    def file(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_tokens(["feedback", *argv])
        return out.getvalue()

    def test_files_through_agent_issue_with_machine_time_version_and_the_decision(self):
        out = self.file("tk said", "usable", "but run refused")
        (cmd, text), = self.calls
        self.assertEqual(cmd, ["agent-issue", "add", "--repo", "dfarrell07/claude-skills"])
        self.assertTrue(text.startswith("tk: tk said usable but run refused\n\n"))
        for want in ("tk said usable but run refused", "personal profile", "caller: claude:personal", "delegate: ",
                     "agy:personal2: busy; busy with another run; reading 2h old", "codex:work: no; no reading",
                     "codex:personal: no; other; no reading", "would start: nothing; steered to a built-in subagent"):
            self.assertIn(want, text)
        self.assertIn("filed: queued with agent-issue", out)
        self.assertRegex(text, r"- delegate: \d+(\.\d+)*\n")

    def test_the_reason_is_one_of_a_fixed_list_read_from_the_words_delegate_really_prints(self):
        for why, want in (("logged out: start a session in that profile and run /login", "logged out"),
                          ("busy with another delegated run (free by 19:45Z)", "busy with another run"),
                          ("claude:personal (this session's own account)", "own account"),
                          ("not set up (~/.codex-personal2 missing)", "not set up"),
                          ("agy has no read-only mode", "agy cannot run here"),
                          ("Gemini 5h 9% <= 10% floor, rolls over in 2h59m", "at its floor"),
                          ("on hold (budget 90% used)", "on hold"),
                          ("not read yet: a run reads it first", "not read yet"),
                          ("no reading", "no reading"),
                          ("its quota is spent for the month", "quota spent"),
                          ("5h 80% used", "quota used"),
                          ("room for 2 runs", "has room"),
                          ("error: connection refused", "other"),  # "refused" holds "used": whole words only
                          ("a threshold was crossed", "other")):
            self.assertEqual(cli.feedback_reason(why), want, why)

    def test_text_comes_from_stdin_only_when_asked_and_is_cut_to_a_limit(self):
        with unittest.mock.patch.object(sys, "stdin", io.StringIO("from stdin " + "x" * 5000)), \
                unittest.mock.patch.object(sys.stdin, "isatty", lambda: False, create=True):
            self.file("-")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("from stdin xxx", self.calls[0][1])
        self.assertNotIn("x" * (cli.FEEDBACK_MAX + 1), self.calls[0][1])
        with unittest.mock.patch.object(sys, "stdin", None), self.assertRaises(SystemExit) as e, \
                contextlib.redirect_stderr(io.StringIO()):
            cli.cmd_tokens(["feedback"])  # no text, and a missing or unread stdin is never waited on
        self.assertEqual(e.exception.code, 2)

    def test_an_agent_issue_that_cannot_run_files_nothing_marks_nothing_and_says_why(self):
        self.run_error = PermissionError(13, "Permission denied: agent-issue")
        out = io.StringIO()
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stdout(out):
            cli.cmd_tokens(["feedback", "cannot", "run"])
        self.assertEqual(e.exception.code, 1)
        self.assertIn("Permission denied", out.getvalue())
        self.run_error = None
        self.assertIn("filed: queued", self.file("cannot", "run"))  # nothing was marked, so a retry goes through

    def test_a_damaged_stamp_file_is_started_afresh(self):
        stamp = os.path.join(self.tmp, ".cache", "delegate", "feedback-last.json")
        os.makedirs(os.path.dirname(stamp))
        for junk in ('["a"]', '{"k": "text"}', "not json"):
            with open(stamp, "w") as f:
                f.write(junk)
            self.calls.clear()
            self.assertIn("filed: queued", self.file("damaged", junk))

    def test_nothing_delegate_printed_reaches_the_report(self):
        """A work account gets no reason; a reason is one of a fixed list; the steered text and error text never go in."""
        self.file("wrong")
        body = self.calls[0][1]
        for leaked in ("an-internal-tool", "$1,800", "97%", "$9,999", "secret@example.org", "sk-abc", "10.1.2.3", "401", "19:45Z"):
            self.assertNotIn(leaked, body)

    def test_a_personal_or_internal_session_adds_nothing_about_accounts(self):
        for content in ("personal", "internal"):
            self.calls.clear()
            with unittest.mock.patch.dict(os.environ, {"DELEGATE_CONTENT": content}):
                self.file("wrong", content)
            body = self.calls[0][1]
            self.assertIn("machine: personal profile", body)
            for gone in ("codex:work", "agy:personal2", "accounts", "would start", "caller"):
                self.assertNotIn(gone, body)

    def test_help_files_nothing(self):
        for flag in ("-h", "--help"):
            self.assertIn("report what looks wrong", self.file(flag))
        self.assertEqual(self.calls, [])

    def test_without_agent_issue_it_prints_the_text_and_link(self):
        self.have = set()
        out = io.StringIO()
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stdout(out):
            cli.cmd_tokens(["feedback", "another", "report"])
        self.assertEqual(e.exception.code, 1)
        self.assertEqual(self.calls, [])
        self.assertIn("issues/new?title=tk%3A%20another%20report", out.getvalue())
        self.assertIn("another report", out.getvalue())

    def test_a_slow_agent_issue_is_not_asked_twice_but_a_failed_one_may_be_retried(self):
        self.run_error = subprocess.TimeoutExpired("agent-issue", 120)
        self.assertIn("it may have queued it", self.file("slow"))
        self.run_error = None
        self.assertIn("already filed", self.file("slow"))
        self.assertEqual(len(self.calls), 1)
        self.run_error = None
        with unittest.mock.patch.object(cli.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "no")):
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_tokens(["feedback", "failing"])
        self.assertIn("filed: queued", self.file("failing"))  # the failed attempt left no mark: a retry goes through

    def test_the_same_report_is_filed_once_an_hour_and_an_empty_one_is_refused(self):
        self.file("wrong")
        self.assertIn("already filed", self.file("wrong"))
        self.assertEqual(len(self.calls), 1)
        self.file("different")
        self.assertEqual(len(self.calls), 2)
        with unittest.mock.patch.object(sys.stdin, "isatty", lambda: True), self.assertRaises(SystemExit) as e, \
                contextlib.redirect_stderr(io.StringIO()):
            cli.cmd_tokens(["feedback"])
        self.assertEqual(e.exception.code, 2)


class Pick(unittest.TestCase):
    def setUp(self):
        self.saved = b.rows, b.caller, cli.shared_ok, b.machine_profile, cli.slot_held, b.spare_possible
        self.addCleanup(setattr, b, "load_cache", b.load_cache)
        self.addCleanup(setattr, b, "hold_gap", b.hold_gap)
        self.gaps = {}  # target -> seconds before a held work account may take another run
        b.hold_gap = lambda t, now: self.gaps.get(t, 0)
        assume_linux(self)
        self.cache = {t: {"at": NOW.timestamp(), "pools": []} for t in b.TARGETS if not b.TARGETS[t].shared}  # read a moment ago
        self.cache["claude:personal2"] = {"at": 0, "pools": []}  # read before
        b.load_cache = lambda: self.cache
        b.machine_profile = lambda: "personal"
        cli.slot_held = lambda t, k=0: False
        self.shared = (True, "shared: fine")
        cli.shared_ok = lambda t, now, *a, **k: self.shared
        self.early = False  # whether the shared account is early in its week
        b.spare_possible = lambda t, c, now, *a: self.early and b.TARGETS[t].shared and b.available(t)
        self.as_caller("claude", "claude:personal")

    def tearDown(self):
        b.rows, b.caller, cli.shared_ok, b.machine_profile, cli.slot_held, b.spare_possible = self.saved

    def as_caller(self, cli_name, own=None):
        b.caller = lambda: (cli_name, own)

    def readings(self, rows):
        b.rows = lambda targets, now, *a, **k: [r for r in rows if r["target"] in targets]

    def readings_all(self, rows):
        """readings(), with every account of this machine not listed read as blocked."""
        have = {r["target"] for r in rows}
        self.readings(list(rows) + [row(t, "blocked") for t in b.TARGETS if t not in have])

    def test_best_single_target_never_the_callers_own_account(self):
        self.readings([row("claude:personal", r=9), row("agy:personal", r=1.2), row("codex:personal", r=1.1)])
        got, notes = cli.pick("open", 0, NOW)
        self.assertEqual(got, ["agy:personal"])
        self.assertIn("this session's own account", notes[0])

    def test_skipped_targets_are_never_picked(self):
        self.readings([row("claude:personal", r=9), row("agy:personal", r=1.2), row("codex:personal", r=1.1)])
        self.assertEqual(cli.pick("open", 0, NOW, skip={"agy:personal"})[0], ["codex:personal"])
        self.assertEqual(cli.pick("open", 0, NOW, skip={"agy:personal", "codex:personal"})[0], [])

    def test_targets_that_cannot_be_picked_are_never_read(self):
        # a read is a probe on the account (a request, a wait): not for a target skipped, excluded, or the caller's own
        asked = []
        rows = [row("claude:personal", r=9), row("agy:personal", r=1.2), row("codex:personal", r=1.1),
                row("claude:personal2", "unread: x"), row("agy:personal2", "unread: x")]
        b.rows = lambda targets, now, *a, **k: asked.extend(targets) or [r for r in rows if r["target"] in targets]
        self.assertEqual(cli.pick("open", 0, NOW, skip={"codex:personal"})[0], ["agy:personal"])
        self.assertEqual(sorted(set(asked)), ["agy-claude:personal", "agy-claude:personal2",
                                              "agy:personal", "agy:personal2", "claude:personal2", "claude:work",
                                              "codex:work"])
        del asked[:]
        self.assertEqual(cli.pick("open", 0, NOW, exclude_agy=True, exclude_shared=True)[0], ["codex:personal"])
        self.assertEqual(sorted(set(asked)), ["claude:work", "codex:personal", "codex:work"])  # never agy or a shared one

    def test_diverse_fills_other_families_first(self):
        rows = [row("agy:personal"), row("codex:personal"), row("claude:personal"),
                row("claude:personal2", "unread: x")]
        self.readings(rows)
        self.assertEqual(cli.pick("open", 3, NOW)[0], ["agy:personal", "codex:personal", "claude:personal2"])
        self.as_caller("codex")
        self.assertEqual(cli.pick("open", 3, NOW)[0], ["claude:personal2", "agy:personal", "codex:personal"],
                         "the anchor is after every other account, even for its own family's slot")
        self.readings([r for r in rows if r["target"] != "claude:personal2"])
        self.assertEqual(cli.pick("open", 3, NOW)[0], ["agy:personal", "codex:personal", "claude:personal"],
                         "but it still fills the slot when no other account of its family has room")

    def test_a_panel_takes_a_held_missing_family_before_repeating(self):
        self.readings([row("agy-claude:personal", r=1.0), row("codex:personal", "hold", r=0.4),
                       row("agy:personal", "blocked")])
        got, notes = cli.pick("open", 3, NOW)
        self.assertEqual(got, ["agy-claude:personal", "codex:personal", "agy-claude:personal"])
        self.assertEqual(sum(n.endswith("one run only") for n in notes), 1)

    def test_shared_account_only_after_a_fresh_check(self):
        self.readings([row("agy:personal"), row("claude:personal2", "unread: x")])
        self.shared = (False, "shared: owner active")
        got, notes = cli.pick("open", 2, NOW)
        self.assertEqual(got, ["agy:personal", "agy:personal"])  # repeat an own account, never the shared one
        self.assertTrue(any("owner active" in n for n in notes))

    def test_codex_or_agy_caller_gets_another_family_first(self):
        self.readings([row("codex:personal", r=2), row("agy:personal", r=1.5), row("claude:personal", r=1)])
        self.as_caller("codex")
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["agy:personal"])
        self.as_caller("agy")
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["codex:personal"])

    SCENES = {
        "one has room": lambda: [row("agy:personal2", r=1.2), row("claude:personal2", r=1.1), row("codex:work", "hold", 0.2)],
        "only a hold": lambda: [row("agy:personal2", "blocked"), row("claude:personal2", "blocked"), row("codex:work", "hold", 0.2)],
        "nothing": lambda: [row("agy:personal2", "blocked"), row("claude:personal2", "blocked"), row("codex:work", "blocked")],
        "logged out": lambda: [row("agy:personal2", "logged out: x"), row("claude:personal2", "ok", 1.1), row("codex:work", "logged out: y")],
    }

    def test_what_tokens_shows_is_what_run_picks_in_every_scene_busy_and_not(self):
        """explain() is the one decision: an account is `ok` exactly when a run could start there, and a run is refused
        exactly when no account is."""
        self.addCleanup(setattr, cli, "leases_active", cli.leases_active)
        cli.leases_active = lambda *a, **k: []
        for scene, make in self.SCENES.items():
            for busy in ((), ("agy:personal2",), ("agy:personal2", "claude:personal2")):
                for gap in (0, 900):
                    with self.subTest(scene=scene, busy=busy, gap=gap):
                        self.readings_all(make())
                        self.gaps = {"codex:work": gap}
                        cli.slot_held = lambda t, k=0: t in busy and k == 0
                        d = cli.explain("open", NOW, kind="review")
                        picked, _ = cli.pick_for_run("open", 0, NOW, False, False, None, skip=(), kind="review")
                        ok = [t for t, x in d["accounts"].items() if x["state"] == "ok"]
                        self.assertEqual(bool(d["targets"]), bool(ok), d)
                        self.assertTrue(set(d["targets"]) <= set(ok), d)
                        self.assertEqual(d["targets"], picked if not d["instead"] else [])
                        for t in busy:
                            if t in d["accounts"] and d["accounts"][t]["state"] != "left out":
                                self.assertNotEqual(d["accounts"][t]["state"], "ok", f"{t} is held by a run")

    def run_it(self, group_env=None, pool_lock=io.StringIO, **extra):
        """The real cmd_run on the fixtures, stopped where it would start the run: -> (exit code, the targets steer left, stderr)."""
        class Stop(Exception):
            pass
        final, err = [], io.StringIO()
        real = cli.steer

        def steer(*a, **k):
            out = real(*a, **k)
            final.append(out)
            return out

        def stop():
            raise Stop
        env = {"DELEGATE_CONTENT": group_env or "open"}
        with unittest.mock.patch.object(cli, "steer", steer), unittest.mock.patch.object(cli, "sweep", stop), \
                unittest.mock.patch.object(cli, "box_usable", lambda: True), \
                unittest.mock.patch.object(cli, "take_pool_lock", pool_lock), \
                unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
            os.environ.pop("DELEGATE_DEPTH", None)  # not inside another delegated run, whatever runs these tests
            try:
                cli.cmd_run(argparse.Namespace(**{**dict(kind="review", effort=None, group="open", content=None, target=None,
                                                         diverse=None, write=False, in_place=False, chain=False, prompt="x",
                                                         prompt_file=None), **extra}))
                code = 0
            except Stop:
                code = 0
            except SystemExit as e:
                code = e.code
        return code, (final[-1][0] if final and code == 0 else []), err.getvalue()

    def test_a_real_run_does_what_the_view_says_in_every_scene_busy_spacing_and_steering(self):
        """cmd_run itself (stopped before anything starts) against explain() on the same state: it starts exactly where the
        decision says, and refuses exactly when it says; a refusal carries the decision's reasons."""
        self.addCleanup(setattr, cli, "leases_active", cli.leases_active)
        cli.leases_active = lambda *a, **k: []
        self.addCleanup(setattr, cli, "own_instead", cli.own_instead)
        for scene, make in self.SCENES.items():
            for busy in ((), ("agy:personal2",), ("agy:personal2", "claude:personal2")):
                for gap in (0, 900):
                    for steer_away in (False, True):  # the caller's own pool has headroom: a held work account is for subagents
                        with self.subTest(scene=scene, busy=busy, gap=gap, steer_away=steer_away):
                            self.readings_all(make())
                            self.gaps = {"codex:work": gap}
                            cli.slot_held = lambda t, k=0: t in busy and k == 0
                            cli.own_instead = (lambda t, *a: "not started: use the Agent tool" if t in cli.METERED_TARGETS else None) \
                                if steer_away else (lambda t, *a: None)
                            d = cli.explain("open", NOW, kind="review", effort="medium", no_box=False)
                            code, targets, err = self.run_it()
                            self.assertEqual(code == 0, bool(d["targets"]), (d, err))
                            if steer_away:  # a held account steered to a subagent is not ok, even when the run then refuses
                                for t, x in d["accounts"].items():
                                    if t in cli.METERED_TARGETS and x["state"] != "left out":
                                        self.assertNotEqual(x["state"], "ok", (t, d))
                            if code == 0:
                                self.assertEqual(targets, d["targets"])
                                for t in targets:
                                    self.assertEqual(d["accounts"][t]["state"], "ok", d)
                            elif not d["instead"]:
                                self.assertIn(cli.refusal_why(d, NOW).split("; ")[0], err)

    def test_not_keeps_an_account_out_of_a_pick_that_would_take_it(self):
        self.addCleanup(setattr, cli, "leases_active", cli.leases_active)
        cli.leases_active = lambda *a, **k: []
        self.addCleanup(setattr, cli, "AVOIDED", cli.AVOIDED)
        self.readings_all([row("agy:personal2", "blocked"), row("claude:personal2", "blocked"), row("codex:work", "hold", 0.2)])
        self.gaps = {"codex:work": 0}
        code, targets, err = self.run_it()
        self.assertEqual((code, targets), (0, ["codex:work"]), "a held work account takes one run when nothing else can")
        code, targets, err = self.run_it(avoid=["codex:work"])
        self.assertNotEqual(code, 0, "left out: no run at all")
        self.readings_all([row("agy:personal2", r=1.2), row("claude:personal2", r=1.1), row("codex:work", "hold", 0.2)])
        code, targets, err = self.run_it(avoid=["agy:personal2"])
        self.assertEqual(code, 0)
        self.assertNotIn("agy:personal2", targets)
        self.assertEqual(cli.left_reason("agy:personal2", None, False, False), "named in --not", "explain says why")

    def test_not_is_refused_with_target_and_for_an_unknown_account(self):
        for argv, text in ((["--kind", "review", "--target", "agy:personal", "--not", "codex:work", "--prompt", "x"], "not with --target"),
                           (["--kind", "review", "--not", "codex:wrok", "--prompt", "x"], "unknown target codex:wrok")):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as e,                     unittest.mock.patch.object(sys, "argv", ["delegate-cli", "run", *argv]):
                cli.main()
            self.assertNotEqual(e.exception.code, 0)
            self.assertIn(text, err.getvalue())

    def test_a_runs_own_check_of_another_persons_account_keeps_a_sign_in_hold(self):
        target = "agy:personal2"
        rows = b.rows

        def concurrent_hold(*args, **kwargs):
            self.cache[target] = {"at": NOW.timestamp(), "pools": "logged out", "hold_until": NOW.timestamp() + 600}
            return rows(*args, **kwargs)

        with unittest.mock.patch.object(b, "rows", concurrent_hold), \
                unittest.mock.patch.object(b, "collect", return_value="error: probe") as collect, \
                unittest.mock.patch.object(b, "cache_locked", contextlib.nullcontext), \
                unittest.mock.patch.object(b, "save_cache"):
            self.assertFalse(cli.owner_ok(target, NOW)[0])
            collect.assert_not_called()
            self.cache[target]["hold_until"] = NOW.timestamp() - 1
            self.assertTrue(b.needs_read(target, self.cache[target], NOW.timestamp(), refresh="run"))
            self.cache[target]["hold_until"] = NOW.timestamp() + 600
            b.fresh_rows([target], NOW)
            collect.assert_called_once_with(target, NOW)

    def audit_run(self, home, targets, started=None, done=(), kind="audit"):
        """A run folder as `run` leaves it: a plan for these targets, one lane's status for each target in `done`."""
        name = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{len(os.listdir(home)):06x}"
        os.makedirs(f"{home}/{name}")
        with open(f"{home}/{name}/plan.json", "w") as f:
            json.dump({"targets": targets, "kind": kind, "started": started or time.time()}, f)
        for i, t in enumerate(targets, 1):
            if t in done:
                open(f"{home}/{name}/{i}.status", "w").close()
        return name

    def test_a_big_audit_waits_for_the_audit_going_on_an_account_and_for_room_for_a_whole_one(self):
        """Ten audits started on one reading ran an account dry: one audit at a time per account, and only where a whole one
        fits in the 5h window. A review is not held back; tokens (the review view) says an audit would be."""
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(setattr, cli, "RUNS", cli.RUNS)
        self.addCleanup(setattr, cli, "alive", cli.alive)
        cli.RUNS, cli.alive = home, lambda d: True
        self.addCleanup(setattr, cli, "leases_active", cli.leases_active)
        cli.leases_active = lambda *a, **k: []

        def pools(left):
            return [b.Pool("Gemini 5h", left, b.H5, NOW + timedelta(hours=3))]
        agy = {**row("agy:personal", r=1.2), "pools": pools(90)}
        self.readings_all([agy, row("codex:personal", r=1.1)])
        self.assertEqual(cli.pick("open", 0, NOW, kind="audit")[0], ["agy:personal"], "nothing going: the audit starts")
        self.audit_run(home, ["agy:personal"])
        got, notes = cli.pick("open", 0, NOW, kind="audit")
        self.assertEqual(got, ["codex:personal"], "another audit goes there: the next account serves")
        self.assertTrue(any(n.startswith("skipped agy:personal: busy with another delegated run") for n in notes), notes)
        self.assertEqual(cli.pick("open", 0, NOW, kind="review")[0], ["agy:personal"], "a review is not held back")
        d = cli.explain("open", NOW, kind="audit")
        self.assertEqual(d["accounts"]["agy:personal"]["state"], "busy")
        self.assertTrue(d["accounts"]["agy:personal"]["free_at"], "so --wait knows how long")
        d = cli.explain("open", NOW, kind="review")
        self.assertEqual(d["accounts"]["agy:personal"]["state"], "ok")
        self.assertIn("one big audit at a time", d["accounts"]["agy:personal"]["audit"], "the view says it")
        self.assertNotIn("audit", d["accounts"]["codex:personal"])
        self.assertEqual(cli.pick("open", 3, NOW, kind="audit")[0], ["codex:personal"], "a panel takes one lane per account")
        # more slots: the window still has to hold every audit going and the new one
        with unittest.mock.patch.object(cli, "AUDIT_SLOTS", 2):
            self.assertEqual(cli.pick("open", 0, NOW, kind="audit")[0], ["agy:personal"], "90% left holds two of 20%")
            self.audit_run(home, ["agy:personal"])
            self.readings_all([{**agy, "pools": pools(35)}, row("codex:personal", r=1.1)])
            self.assertEqual(cli.pick("open", 0, NOW, kind="audit")[0], ["codex:personal"], "35% less 2 audits leaves 0")
        # an audit that has finished, or whose run died, holds nothing
        for name in os.listdir(home):
            os.rename(f"{home}/{name}/plan.json", f"{home}/{name}/plan.old")
        self.audit_run(home, ["agy:personal"], done={"agy:personal"})
        self.audit_run(home, ["agy:personal"], kind="review")
        cli.alive = lambda d: False
        self.audit_run(home, ["agy:personal"])
        self.readings_all([agy, row("codex:personal", r=1.1)])
        self.assertEqual(cli.pick("open", 0, NOW, kind="audit")[0], ["agy:personal"])
        # an account too low for one whole audit is not used for it, going or not
        self.readings_all([{**agy, "pools": pools(15)}, row("codex:personal", r=1.1)])
        got, notes = cli.pick("open", 0, NOW, kind="audit")
        self.assertEqual(got, ["codex:personal"])
        self.assertTrue(any("5h window has 15% left, a whole audit counts for 20%" in n for n in notes), notes)
        self.assertEqual(cli.pick("open", 0, NOW, kind="review")[0], ["agy:personal"])

    def test_a_named_account_is_refused_an_audit_while_one_is_going(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        for name, val in (("RUNS", home), ("alive", lambda d: True), ("leases_active", lambda *a, **k: [])):
            self.addCleanup(setattr, cli, name, getattr(cli, name))
            setattr(cli, name, val)
        self.readings_all([row("agy:personal", r=1.2), row("codex:personal", r=1.1)])
        self.audit_run(home, ["agy:personal"])
        code, targets, err = self.run_it(kind="audit", target=["agy:personal"])
        self.assertEqual(code, 1, err)
        self.assertIn("agy:personal not started: busy with another delegated run", err)
        code, targets, err = self.run_it(kind="audit", target=["codex:personal"])
        self.assertEqual((code, targets), (0, ["codex:personal"]))
        code, targets, err = self.run_it(kind="review", target=["agy:personal"])
        self.assertEqual((code, targets), (0, ["agy:personal"]))

    def test_an_audit_just_chosen_counts_before_its_plan_is_complete(self):
        """Ten audits at once: the run that took the lock first leaves a placeholder plan and sweeps before the full one is
        written; the next chooser has to count that placeholder, or every audit sees the account as free."""
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        for name, val in (("RUNS", home), ("leases_active", lambda *a, **k: [])):
            self.addCleanup(setattr, cli, name, getattr(cli, name))
            setattr(cli, name, val)
        self.readings_all([row("agy:personal", r=1.2), row("codex:personal", r=1.1)])
        seen = {}

        def at_the_stop(rundir, **kw):  # the first run is stopped at sweep(): its placeholder plan is all there is, until this returns
            if not seen:
                seen["going"] = len(cli.audits_in_flight("agy:personal"))
                seen["second"] = self.run_it(kind="audit", target=["agy:personal"])[::2]  # (exit code, stderr)
        with unittest.mock.patch.object(cli.shutil, "rmtree", at_the_stop):  # the failed launch removes its run folder
            code, targets, err = self.run_it(kind="audit", target=["agy:personal"])
        self.assertEqual(code, 0, err)
        self.assertEqual(seen["going"], 1)
        self.assertEqual(seen["second"][0], 1, seen["second"])
        self.assertIn("busy with another delegated run", seen["second"][1])
        code, targets, err = self.run_it(kind="audit", target=["agy:personal", "agy:personal"])
        self.assertEqual(code, 1, err)
        self.assertIn("one lane per account", err)

    def test_a_held_pick_lock_stops_audit_choices(self):
        self.audit_fixture()
        self.readings_all([row("agy:personal")])
        take = cli.take_pool_lock
        with take():
            for target in (["agy:personal"], None):
                code, _, err = self.run_it(kind="audit", target=target, pool_lock=lambda: take(wait=0))
                self.assertEqual(code, 1, err)
                self.assertIn("lock", err)

    def test_an_audit_whose_run_died_before_its_supervisor_started_holds_nothing(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(setattr, cli, "RUNS", cli.RUNS)
        cli.RUNS = home
        name = self.audit_run(home, ["agy:personal"])
        with open(f"{home}/{name}/plan.json") as f:
            plan = json.load(f)
        self.assertEqual(len(cli.audits_in_flight("agy:personal")), 1)  # no `by`: nothing to judge by
        with open(f"{home}/{name}/plan.json", "w") as f:
            json.dump({**plan, "by": 2 ** 22 + 12345}, f)  # a pid no process has
        self.assertEqual(cli.audits_in_flight("agy:personal"), [])
        with unittest.mock.patch.object(os, "kill", side_effect=PermissionError):
            self.assertEqual(len(cli.audits_in_flight("agy:personal")), 1)

    def test_an_audit_lane_that_moved_to_another_account_is_counted_there(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(setattr, cli, "RUNS", cli.RUNS)
        self.addCleanup(setattr, cli, "alive", cli.alive)
        cli.RUNS, cli.alive = home, lambda d: True
        name = self.audit_run(home, ["agy:personal"])
        with open(f"{home}/{name}/attempt-1.json", "w") as f:
            json.dump({"target": "codex:personal", "started": time.time()}, f)
        self.assertEqual(cli.audits_in_flight("agy:personal"), [])
        self.assertEqual(len(cli.audits_in_flight("codex:personal")), 1)

    def audit_fixture(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        for name, val in (("RUNS", home), ("alive", lambda d: True), ("leases_active", lambda *a, **k: [])):
            self.addCleanup(setattr, cli, name, getattr(cli, name))
            setattr(cli, name, val)
        return home

    def test_the_window_has_to_hold_every_audit_going_and_a_new_one(self):
        home = self.audit_fixture()
        self.audit_run(home, ["agy:personal"])

        def hold(left):
            return cli.audit_hold("agy:personal", [b.Pool("Gemini 5h", left, b.H5, NOW + timedelta(hours=3))], NOW)
        with unittest.mock.patch.object(cli, "AUDIT_SLOTS", 2):
            self.assertEqual(hold(45)[:2], (None, "ok"), "45% less one audit of 20% still holds another")
            why, state, _ = hold(35)
            self.assertEqual(state, "busy", "35% less one audit leaves 15%: not a whole one")
            self.assertIn("5h window holds no more", why)
            self.assertNotIn("one big audit at a time", why)
            self.assertEqual(hold(10)[1], "no", "waiting for the audit cannot help an account that low")
        self.assertIn("one big audit at a time", hold(90)[0], "with one slot, that is the cause")

    def test_an_audit_still_going_after_a_day_holds_its_account_until_it_finishes(self):
        home = self.audit_fixture()
        started = datetime.now(timezone.utc) - timedelta(hours=25)
        name = self.audit_run(home, ["agy:personal"], started=started.timestamp())
        old = f"{started:%Y%m%dT%H%M%S}-000001"
        os.rename(f"{home}/{name}", f"{home}/{old}")
        self.assertEqual(cli.audit_hold("agy:personal", [], NOW)[1], "busy")
        open(f"{home}/{old}/1.status", "w").close()
        self.assertEqual(cli.audit_hold("agy:personal", [], NOW)[1], "ok")

    def test_a_shared_audit_uses_the_refreshed_window(self):
        self.audit_fixture()
        t = "claude:personal2"
        cli.shared_ok = self.saved[2]
        for cached, fresh in ((80, 19), (19, 80)):
            def read(ts, now, **kw):
                left = fresh if kw.get("probe_shared") else cached
                pools = [b.Pool("5h", left, b.H5, now + timedelta(hours=2))]
                return [{**row(t, "spare", r=2), "pools": pools}] if t in ts else []

            b.rows = read
            with unittest.mock.patch.object(cli, "lapse_refusal", return_value=None):
                self.assertEqual(cli.pick("open", 0, NOW, kind="audit")[0], [t] if fresh == 80 else [], fresh)

    def test_an_audit_on_another_persons_account_reports_when_it_frees(self):
        home = self.audit_fixture()
        t = "claude:personal2"
        self.readings_all([row(t)])
        self.audit_run(home, [t])
        with unittest.mock.patch.object(cli, "pending", return_value=[]):
            self.assertTrue(cli.free_at(t, datetime.now(timezone.utc), "audit"))

    def test_a_refused_audit_spills_only_when_no_named_account_can_run(self):
        home = self.audit_fixture()
        t, other = "agy:personal2", "claude:personal2"
        self.readings_all([row(t, r=1.5), row(other, r=1.2)])
        self.audit_run(home, [t])
        with unittest.mock.patch.object(cli, "lapse_refusal", return_value=None):
            for named in ([t], [t, other]):
                code, targets, err = self.run_it(kind="audit", group="personal", target=named, spill=True, lapse_only=False)
                self.assertEqual((code, targets), (0, [other]), err)

    def test_a_named_account_of_another_person_must_have_room_for_an_audit(self):
        home = self.audit_fixture()
        other = {**row("agy:personal2", r=1.2), "pools": [b.Pool("Gemini 5h", 10, b.H5, datetime.now(timezone.utc) + timedelta(hours=3))]}  # run reads the real clock
        self.readings_all([other, row("codex:personal", r=1.1)])
        self.addCleanup(setattr, cli, "lapse_refusal", cli.lapse_refusal)
        cli.lapse_refusal = lambda *a: None
        code, targets, err = self.run_it(kind="audit", target=["agy:personal2"], lapse_only=False, spill=False)
        self.assertEqual(code, 1, err)
        self.assertIn("5h window has 10% left", err)
        self.readings_all([other, row("claude:personal2")])
        code, targets, err = self.run_it(kind="audit", group="personal", target=["agy:personal2"], lapse_only=False, spill=True)
        self.assertEqual((code, targets), (0, ["claude:personal2"]), err)
        code, targets, err = self.run_it(kind="review", target=["agy:personal2"], lapse_only=False, spill=False)
        self.assertEqual((code, targets), (0, ["agy:personal2"]), "a review does not need a whole audit's room")

    def test_the_view_follows_this_sessions_content_class(self):
        """An internal-content session sees only work accounts (as run does), and the advice for no account is the class's."""
        self.readings_all([row("agy:personal2", "ok", 1.2), row("claude:personal2", "ok", 1.2), row("codex:personal", "ok", 1.2),
                           row("codex:work", "ok", 1.5)])
        with unittest.mock.patch.dict(os.environ, {"DELEGATE_CONTENT": "internal"}):
            d = cli.decision_for(NOW)
        for t in set(d["accounts"]) - set(b.group_targets("internal")):  # listed, so tokens never calls one available
            self.assertEqual((d["accounts"][t]["state"], d["accounts"][t]["why"]),
                             ("left out", "internal content runs only on a work account"))
        with unittest.mock.patch.dict(os.environ, {"DELEGATE_CONTENT": "personal"}):
            d = cli.decision_for(NOW)
        self.assertEqual({d["accounts"][t]["why"] for t in ("codex:work", "claude:work")},
                         {"personal content never runs on a work account"})

    def test_a_shared_account_is_marked_unconfirmed_in_the_view_only(self):
        """A run reads a shared account again first: the view says its answer is the last reading's; a refusal does not."""
        self.readings_all([row("claude:personal2", "ok", 1.2)])
        seen = cli.explain("open", NOW, kind="review", view=True)
        self.assertTrue(seen["accounts"]["claude:personal2"]["unconfirmed"])
        self.assertTrue(seen["unconfirmed"])
        self.assertIn("a run reads it again first", seen["accounts"]["claude:personal2"]["why"])
        self.assertIn("this may change", cli.decision_summary(seen, NOW))
        plain = cli.explain("open", NOW, kind="review")
        self.assertNotIn("unconfirmed", plain["accounts"]["claude:personal2"])
        self.assertFalse(cli.CACHE_ONLY or b.NO_COLLECT, "the read-only mode ends with the call")

    def test_a_busy_shared_account_is_unconfirmed_too(self):
        """Busy by slot count from a cached reading: a run rereads it and may find another slot free, so the view says so."""
        self.readings_all([row("claude:personal2", "ok", 1.2)])
        cli.slot_held = lambda t, k=0: t == "claude:personal2" and k == 0  # setUp saves and restores the stub
        d = cli.explain("open", NOW, kind="review", view=True)
        x = d["accounts"]["claude:personal2"]
        self.assertEqual(x["state"], "busy")
        self.assertTrue(x["unconfirmed"], x)
        self.assertIn("claude:personal2", d["unconfirmed"])
        self.assertRegex(cli.decision_summary(d, NOW).replace("\n", " "), r"busy: .*claude:personal2 \(free by [^)]*\)\?")
        self.assertNotIn("unconfirmed", cli.explain("open", NOW, kind="review")["accounts"]["claude:personal2"])

    def test_a_shared_account_at_its_full_slot_count_is_busy_flat(self):
        """slots_busy() returns at LAPSE_SLOTS without a reading: a run never rereads it, so the view promises no reread."""
        self.readings_all([row("claude:personal2", "ok", 1.2)])
        cli.slot_held = lambda t, k=0: t == "claude:personal2" and k < cli.LAPSE_SLOTS
        d = cli.explain("open", NOW, kind="review", view=True)
        x = d["accounts"]["claude:personal2"]
        self.assertEqual(x["state"], "busy")
        self.assertNotIn("unconfirmed", x)
        self.assertNotIn("claude:personal2", d["unconfirmed"])

    def test_a_missing_or_old_reading_of_any_account_makes_the_answer_unconfirmed(self):
        """A run reads again what is missing, expired or voided: the view says so, for ordinary accounts as for shared ones,
        and a refusal built on such a reading is marked, not stated flat."""
        for label, cache in (("cold", {}),
                             ("expired", {"codex:personal": {"at": NOW.timestamp() - 7200, "pools": []}}),
                             ("voided", {"codex:personal": {"at": NOW.timestamp(), "pools": [], "invalid": True}})):
            with self.subTest(label):
                self.cache = cache
                self.readings_all([row("codex:personal", "ok", 1.2)])
                d = cli.explain("open", NOW, kind="review", view=True)
                x = d["accounts"]["codex:personal"]
                self.assertEqual(x["state"], "ok")
                self.assertTrue(x["unconfirmed"], x)
                self.assertIn("a run reads it again first", x["why"])
                self.assertIn("not read yet" if label == "cold" else "last reading", x["why"])
                self.assertIn("codex:personal", d["unconfirmed"])
                self.assertIn("this may change", cli.decision_summary(d, NOW))
                self.assertIn("codex:personal?", cli.decision_summary(d, NOW))
                self.assertNotIn("unconfirmed", cli.explain("open", NOW, kind="review")["accounts"]["codex:personal"])

    def test_a_refusal_judged_on_a_shared_accounts_last_reading_says_a_run_may_still_start(self):
        self.cache = {t: {"at": NOW.timestamp(), "pools": []} for t in b.TARGETS}
        self.readings_all([row("claude:personal2", "blocked", why="1d 0% <= 10% floor")])
        d = cli.explain("open", NOW, kind="review", view=True)
        self.assertEqual(d["unconfirmed"], [])  # read as unavailable minutes ago: a run skips it unread too
        self.cache["claude:personal2"]["at"] -= cli.SHARED_RECHECK + 60
        d = cli.explain("open", NOW, kind="review", view=True)
        self.assertEqual(d["targets"], [])
        self.assertIn("claude:personal2", d["unconfirmed"])
        text = cli.decision_summary(d, NOW)
        self.assertIn("would refuse", text)
        self.assertIn("may change", text)

    def test_where_marks_the_usable_accounts_it_judged_on_old_readings(self):
        self.cache = {}
        self.readings_all([row("codex:personal", "ok", 1.2)])
        self.assertIn("codex:personal?", cli.where_lines(NOW)[0])

    def test_the_read_only_view_creates_no_lease_file_or_lock_and_reads_a_read_only_one(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        leases = os.path.join(tmp, "cache", "leases.json")
        with unittest.mock.patch.object(cli, "LEASES", leases), cli.read_only():
            self.assertEqual(cli.leases_active("codex:work"), [])
        self.assertEqual(os.listdir(tmp), [], "the view made the cache directory")
        os.makedirs(os.path.dirname(leases))
        with open(leases, "w") as f:
            json.dump({"codex:work": [{"id": "a", "until": time.time() + 600}]}, f)
        os.chmod(leases, 0o444)
        os.chmod(os.path.dirname(leases), 0o555)  # a read-only filesystem for what the view may create
        self.addCleanup(os.chmod, os.path.dirname(leases), 0o755)
        with unittest.mock.patch.object(cli, "LEASES", leases), cli.read_only():
            self.assertEqual([x["id"] for x in cli.leases_active("codex:work")], ["a"])
        self.assertEqual(os.listdir(os.path.dirname(leases)), ["leases.json"], "the view made a lock file")

    def test_a_refusal_names_each_accounts_reason_and_when_a_busy_one_frees(self):
        """Another session's run holds the shared accounts: the refusal says so, and says when to retry."""
        self.addCleanup(setattr, cli, "leases_active", cli.leases_active)
        cli.leases_active = lambda *a, **k: []
        self.readings_all([row("agy:personal", "blocked", why="Gemini week empty, resets in 2d00h"),
                           row("codex:personal", "blocked", why="1d 0% <= 10% floor"), row("codex:work", "logged out", why="logged out"),
                           row("agy:personal2", "ok", 1.5), row("claude:personal2", "ok", 1.5)])
        cli.slot_held = lambda t, k=0: t in ("agy:personal2", "claude:personal2") and k == 0
        d = cli.explain("open", NOW, kind="review")
        self.assertEqual(d["targets"], [])
        self.assertEqual({t: d["accounts"][t]["state"] for t in ("agy:personal2", "claude:personal2")}, {"agy:personal2": "busy", "claude:personal2": "busy"})
        text = cli.refusal_why(d, NOW)
        self.assertIn("agy:personal2: busy with another delegated run", text)
        self.assertIn("claude:personal: left out (this session's own account)", text)
        self.assertIn("Gemini week empty", text)
        self.assertIn("retry after", text)
        self.assertEqual(text.count("agy:personal2: busy"), 1, "each account once")
        summary = cli.decision_summary(d, NOW)
        self.assertIn("busy: agy:personal2", summary)
        self.assertIn("refuse", summary)

    def test_a_held_work_account_takes_one_run_per_call_only_when_its_spacing_is_up(self):
        self.readings([row("codex:work", "hold", 0.2, why="budget 90% used: behind pace"), row("agy:personal", "blocked")])
        got, notes = cli.pick("open", 0, NOW)
        self.assertEqual(got, ["codex:work"], "its spacing is up: the one held run")
        self.gaps["codex:work"] = 7500
        got, notes = cli.pick("open", 0, NOW)
        self.assertEqual(got, [], "a run started a moment ago: the hold is not a way round the pace")
        self.assertTrue(any(n.startswith("skipped codex:work: on hold") and "next run is due in 2h05m" in n for n in notes), notes)
        got, notes = cli.pick("open", 3, NOW)
        self.assertEqual(got, [], "a panel is held to the same spacing")
        self.readings([row("codex:work", "hold", 0.2), row("codex:personal", "ok", 1.0)])
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["codex:personal"], "an account with room is not delayed by it")

    def test_at_most_two_org_billed_runs(self):
        self.readings([row("codex:work", "metered", None), row("claude:work", "metered", None)])
        got, notes = cli.pick("open", 5, NOW)
        self.assertEqual(len(got), 2)
        self.assertTrue(any("org-billed" in n for n in notes))

    def test_the_content_class_filters_the_real_selection_even_when_a_forbidden_account_ranks_first(self):
        self.readings([row("codex:work", "metered", None), row("claude:work", "metered", None),
                       row("agy:personal", r=0.9), row("codex:personal", r=0.9)])
        for n in (0, 1, 3, 5):
            for careful in (False, True):
                got = cli.pick("personal", n, NOW, careful=careful)[0]
                self.assertTrue(got and all(b.TARGETS[t].group == "personal" for t in got), (n, careful, got))
                got = cli.pick("internal", n, NOW, careful=careful)[0]
                self.assertTrue(got and all(b.TARGETS[t].group == "work" for t in got), (n, careful, got))
        self.assertEqual(cli.pick("personal", 0, NOW, skip={"agy:personal", "codex:personal"})[0], [],
                         "nothing allowed left: nothing, never a work account")
        self.assertEqual(cli.pick("internal", 0, NOW, skip={"codex:work", "claude:work"})[0], [])
        self.assertEqual(cli.pick("persnal", 3, NOW)[0], [], "an unknown class has no account")

    def test_no_restricted_run_is_steered_onto_the_callers_own_account(self):
        self.assertIn("personal content", cli.no_target_advice("personal", NOW))
        self.assertNotIn("built-in subagents (the Agent tool) instead", cli.no_target_advice("internal", NOW))
        self.assertIsNone(cli.own_instead("claude:work", NOW, "personal"))
        self.assertIsNone(cli.own_spare(NOW, "internal"))

    def test_a_class_that_excludes_the_own_account_does_not_point_the_caller_at_it(self):
        b.caller = lambda: ("claude", "claude:personal")
        self.readings([row("codex:work", "metered", None), row("claude:work", "metered", None), row("claude:personal")])
        notes = cli.pick("internal", 0, NOW)[1]
        self.assertFalse(any("this session's own account" in n for n in notes), notes)
        notes = cli.pick("open", 0, NOW)[1]
        self.assertTrue(any("this session's own account" in n for n in notes), notes)
        self.assertIn("stop and tell the user", cli.no_target_advice("internal", NOW))

    def test_declared_resets_in_advice_follow_the_class(self):
        import resets
        self.readings([row("claude:personal2"), row("claude:work", "metered", None)])
        exp = datetime.now(timezone.utc) + timedelta(days=2)
        saved = resets.load, resets.advice, b.available
        self.addCleanup(lambda: (setattr(resets, "load", saved[0]), setattr(resets, "advice", saved[1]),
                                 setattr(b, "available", saved[2])))
        resets.load = lambda: [{"target": "claude:personal2", "kind": "5h", "expires": exp, "count": 1},
                               {"target": "claude:work", "kind": "5h", "expires": exp, "count": 1}]
        resets.advice = lambda t, pools, now, entries=None: [{"kind": "5h", "action": "use", "text": t}]
        b.available = lambda t: True
        for cls, want in (("open", {"claude:personal2", "claude:work"}), ("internal", {"claude:work"}),
                          ("personal", {"claude:personal2"})):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.cmd_advice(["--content", cls, "--json"])
            self.assertEqual({a["target"] for a in json.loads(out.getvalue())["resets"]}, want, cls)

    def test_the_supervisor_refuses_a_plan_that_breaks_the_class(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for plan in ({"targets": ["codex:work"], "group": "personal"}, {"targets": ["agy:personal"], "group": "internal"},
                     {"targets": ["codex:work"]}, {"targets": ["codex:work"], "group": "persnal"},
                     {"targets": ["bogus:acct"], "group": "open"}, {"targets": [], "group": "persnal"}, {"targets": []},
                     {"group": "open"}, ["codex:work"], {"targets": [["codex:work"]], "group": "open"}, {"targets": "codex:work", "group": "open"}):
            with open(f"{d}/plan.json", "w") as f:
                json.dump(plan, f)
            with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
                cli.cmd_supervise(d)
            self.assertEqual(e.exception.code, 4, plan)

    def test_shared_account_read_as_unavailable_is_not_reread_at_once(self):
        calls = []
        cli.shared_ok = lambda t, now, *a, **k: calls.append(t) or (True, "")
        self.readings([row("agy:personal"), row("claude:personal2", "logged out: x", age=60)])
        self.assertEqual(cli.pick("open", 2, NOW)[0], ["agy:personal", "agy:personal"])
        self.assertEqual(calls, [])
        self.readings([row("agy:personal"), row("claude:personal2", "logged out: x", age=900)])
        self.assertEqual(cli.pick("open", 2, NOW)[0], ["agy:personal", "claude:personal2"])
        self.assertEqual(calls, ["claude:personal2"])

    def test_a_shared_account_early_in_its_week_takes_any_content_first(self):
        self.early = True
        self.readings([row("codex:work", "metered", None), row("claude:personal2", "unread: x")])
        for group in ("open",):
            self.assertEqual(cli.pick(group, 0, NOW)[0], ["claude:personal2"], group)
        self.assertEqual(cli.pick("open", 0, NOW, careful=True)[0], ["codex:work"], "high effort: not preferred")
        self.shared = (False, "shared: owner active")
        got, notes = cli.pick("open", 0, NOW)
        self.assertEqual(got, ["codex:work"])
        self.assertTrue(any("owner active" in n for n in notes))
        self.shared = (True, "")
        b.machine_profile = lambda: "work"
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["claude:personal2"], "any account that exists here may serve")

    def test_a_shared_account_without_spare_quota_is_read_like_any_other_when_picked(self):
        read = []
        cli.shared_ok = lambda t, now, *a, **k: read.append(t) or (True, "shared: fine")
        self.readings([row("claude:personal2")])
        for group in ("open", "personal"):
            del read[:]
            self.assertEqual(cli.pick(group, 0, NOW)[0], ["claude:personal2"], group)
            self.assertEqual(read, ["claude:personal2"], "its owner-first rule decides, not the content's group")

    def test_a_spare_account_goes_first_but_a_panel_keeps_its_families(self):
        self.early = True
        self.readings([row("agy:personal", r=2), row("codex:personal", r=2), row("claude:personal2")])
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["claude:personal2"])
        self.assertEqual(cli.pick("open", 2, NOW)[0], ["agy:personal", "codex:personal"])
        self.readings([row("agy:personal"), row("codex:personal"), row("agy-claude:personal"),
                       row("claude:personal2")])
        self.assertEqual(cli.pick("open", 3, NOW)[0], ["agy:personal", "codex:personal", "claude:personal2"],
                         "it takes its family's slot over agy-claude")

    def test_the_borrowed_claude_pool_ranks_behind_the_native_accounts(self):
        borrowed = "agy-claude:personal2"
        self.readings_all([row(borrowed, r=3.0), row("claude:personal2", r=1.0)])
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["claude:personal2"], "native Claude first, even a shared one")
        self.readings_all([row(borrowed, r=3.0), row("agy:personal", r=1.0)])
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["agy:personal"])
        self.readings_all([row(borrowed)])
        self.assertEqual(cli.pick("open", 0, NOW)[0], [borrowed], "used when nothing native serves")
        adv = lambda t, urgency, v="ok": {"target": t, "runs_now": 1, "urgency": urgency, "next_reset": None, "verdict": v}
        self.assertEqual(cli.pick_from([adv(borrowed, 0.9), adv("claude:personal2", 0.1)])["target"], "claude:personal2")
        self.assertEqual(cli.pick_from([adv("agy-claude:personal", 0.9, "surge"), adv("claude:personal2", 0.1)])["target"],
                         "agy-claude:personal", "your own lapsing pool still counts")

    def test_a_panel_takes_one_run_of_another_persons_login(self):
        self.readings_all([row("agy:personal2"), row("agy-claude:personal2")])
        self.assertEqual(cli.pick("open", 3, NOW)[0], ["agy:personal2"])
        self.readings_all([row("agy-claude:personal2"), row("codex:personal")])
        self.assertEqual(cli.pick("open", 3, NOW)[0].count("agy-claude:personal2"), 1)

    def test_your_own_surging_account_goes_before_a_spare_one(self):
        self.early = True
        self.readings([row("claude:personal2"), row("codex:personal", "surge")])
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["codex:personal"])

    def test_a_panel_with_a_surging_account_still_spans_families(self):
        self.readings([row("agy:personal", "surge"), row("codex:personal"), row("agy-claude:personal")])
        got = cli.pick("open", 3, NOW)[0]
        self.assertEqual(len(set(got)), 3, got)

    def test_choosing_a_target_is_one_caller_at_a_time_and_a_stuck_one_is_not_waited_on_forever(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(setattr, cli, "RUNS", cli.RUNS)
        cli.RUNS = f"{home}/.cache/delegate/runs"
        first = cli.take_pool_lock()
        self.assertTrue(first)
        self.assertIsNone(cli.take_pool_lock(wait=0.2), "a second caller waits, then goes on without it")
        first.close()
        second = cli.take_pool_lock(wait=0.2)
        self.assertTrue(second, "free again once the first has reserved its run")
        second.close()
        cli.RUNS = f"{home}/file/not/a/dir"
        open(f"{home}/file", "w").close()
        self.assertIsNone(cli.take_pool_lock(), "a folder that cannot be made: no lock, no failure")

    def test_another_persons_account_runs_one_at_a_time(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        saved = b.HOME
        self.addCleanup(setattr, b, "HOME", saved)
        b.HOME = home
        held = self.saved[4]  # setUp stubs cli.slot_held
        self.assertFalse(held("claude:personal2"), "no cache dir yet: free")
        os.makedirs(f"{home}/.cache/delegate")
        lock = cli.take_slot("claude:personal2")
        self.assertTrue(lock)
        self.assertTrue(held("claude:personal2"))
        self.assertIsNone(cli.take_slot("claude:personal2"))
        lock.close()
        self.assertFalse(held("claude:personal2"))

    def test_extra_slots_are_separate_locks_taken_in_order(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        saved = b.HOME
        self.addCleanup(setattr, b, "HOME", saved)
        b.HOME = home
        os.makedirs(f"{home}/.cache/delegate")
        held = self.saved[4]
        locks = [cli.take_slot("claude:personal2", 3) for _ in range(3)]
        self.assertTrue(all(locks))
        self.assertIsNone(cli.take_slot("claude:personal2", 3))
        self.assertIsNone(cli.take_slot("claude:personal2", 1))
        self.assertTrue(all(held("claude:personal2", k) for k in range(3)))
        cli.slot_held = held  # a run's own slots count as held (its probe opens the file again)
        self.assertEqual(cli.held_slots("claude:personal2"), 3)
        locks[1].close()  # a freed middle slot is the next one taken
        self.assertFalse(held("claude:personal2", 1))
        again = cli.take_slot("claude:personal2", 3)
        self.assertTrue(again)
        for lk in (locks[0], locks[2], again):
            lk.close()

    def test_a_never_read_shared_account_is_read_before_it_goes_first(self):
        for early, first in ((False, "agy:personal"), (True, "claude:personal2")):
            self.cache.clear()
            cli.shared_ok = lambda t, now, *a, **k: self.cache.update({t: {"at": now.timestamp(), "pools": []}}) or (True, "")
            b.spare_possible = lambda t, c, now, *a: bool(c) and early and b.TARGETS[t].shared
            self.readings([row("agy:personal", r=2), row("claude:personal2")])
            self.assertEqual(cli.pick("open", 0, NOW)[0], [first], f"early={early}")

    def test_no_read_for_priority_on_a_careful_or_private_run(self):
        self.cache.clear()
        asked = []
        cli.shared_ok = lambda t, now, *a, **k: asked.append(t) or (True, "")
        self.readings([row("agy:personal", r=2), row("claude:personal2")])
        cli.pick("open", 0, NOW, careful=True)
        cli.pick("open", 0, NOW, exclude_shared=True)
        self.assertEqual(asked, [])

    def test_a_busy_shared_account_is_skipped_unread(self):
        asked = []
        cli.shared_ok = lambda t, now, *a, **k: asked.append(t) or (True, "")
        self.early = True
        self.readings([row("agy:personal", r=2), row("claude:personal2")])
        cli.slot_held = lambda t, k=0: True  # every slot held: skipped without reading the owner's account
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["agy:personal"])
        self.assertEqual(asked, [])
        cli.slot_held = lambda t, k=0: k == 0  # one run: read once, to see whether a lapse allows a second
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["agy:personal"])
        self.assertEqual(asked, ["claude:personal2"])

    def test_a_run_counts_what_the_runs_already_going_may_still_spend(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        saved = b.HOME
        self.addCleanup(setattr, b, "HOME", saved)
        b.HOME = home
        os.makedirs(f"{home}/.cache/delegate")
        t = "claude:personal2"
        a = cli.take_slot(t, 3)
        a.write(str(1000.0 + 600))  # runs until t=1600
        a.flush()
        mine = cli.take_slot(t, 3)
        cli.slot_held = self.saved[4]
        self.assertEqual(cli.committed_burn(t, mine.name, 1000.0), cli.LAPSE_BURN * 10)  # 10 minutes still to go
        self.assertEqual(cli.committed_burn(t, mine.name, 2000.0), 0.0)  # its deadline has passed
        self.assertGreater(cli.committed_burn(t, a.name, 1000.0), cli.LAPSE_BURN * 30)  # mine has written none: the longest
        a.close()
        self.assertEqual(cli.committed_burn(t, mine.name, 1000.0), 0.0)  # released: not held, so not counted
        cli.mark_slot(mine, cli.SLOT_MAX_RUN)  # a run that has only taken its slot counts at once, at its longest
        other = cli.take_slot(t, 3)
        self.assertGreater(cli.committed_burn(t, other.name, time.time()), cli.LAPSE_BURN * 30)  # 30+ minutes
        other.close()
        again = cli.take_slot(t, 3)  # just taken, deadline not yet written: counted at the longest, not at 0
        self.assertGreater(cli.committed_burn(t, mine.name, time.time()), cli.LAPSE_BURN * 30)
        for junk in ("nan", "inf", "-inf"):  # a deadline that parses but is no time: counted at the longest, never a crash
            again.seek(0)
            again.truncate()
            again.write(junk)
            again.flush()
            burn = cli.committed_burn(t, mine.name, time.time())
            self.assertTrue(math.isfinite(burn) and burn > cli.LAPSE_BURN * 30, (junk, burn))
        again.close()
        mine.close()

    def test_a_lapse_allows_more_runs_while_its_5h_window_has_room(self):
        lapse = lambda left: lapse_why("shared lapse: week 20% used, resets in 20h: use each 5h window down to 5% left", left)
        self.assertEqual([cli.slots_allowed(lapse(x)) for x in (4, 19, 20, 34, 35, 90)], [1, 1, 2, 2, 3, 3])
        self.assertEqual(cli.slots_allowed("shared: owner active (5h 70% used)"), 1)
        self.assertEqual(cli.slots_allowed(lapse_why("shared lapse: 5h 96% used, keeping 5% left")), 1)  # no figure: one run

    def test_a_busy_lapsing_account_has_a_slot_for_each_run_its_window_allows(self):
        for held, left, busy in ((1, 90, False), (2, 90, False), (3, 90, True), (1, 20, False), (2, 20, True),
                                 (1, 10, True)):
            cli.slot_held = lambda t, k=0, held=held: k < held
            why = lapse_why("shared lapse: x", left)
            cli.shared_ok = lambda t, now, *a, **k: (True, why)
            self.assertEqual(cli.slots_busy("claude:personal2", NOW), busy, (held, left))
        cli.slot_held = lambda t, k=0: k == 0  # not a lapse: one at a time
        cli.shared_ok = lambda t, now, *a, **k: (True, "shared: on track")
        self.assertTrue(cli.slots_busy("claude:personal2", NOW))

    def test_a_work_machine_offers_another_persons_accounts_that_exist_there(self):
        b.machine_profile = lambda: "work"
        calls = []
        cli.shared_ok = lambda t, now, *a, **k: calls.append(t) or (True, "")
        self.readings([row("agy:personal"), row("agy:personal2", r=0.1), row("claude:personal2", "unread: x")])
        self.assertEqual(sorted(cli.pick("open", 3, NOW)[0]), ["agy:personal", "agy:personal2", "claude:personal2"],
                         "a work machine uses another person's accounts too when their homes exist")

    def test_agy_personal2_is_a_personal_target_when_it_has_room_and_no_run_holds_it(self):
        b.machine_profile = lambda: "personal"
        self.readings([row("agy:personal", "blocked"), row("agy:personal2", r=0.1)])
        with unittest.mock.patch.object(cli, "held_slots", lambda t: 0):
            self.assertEqual(cli.pick("open", 0, NOW)[0], ["agy:personal2"])
        with unittest.mock.patch.object(cli, "held_slots", lambda t: 1):  # a run holds its one slot: skipped now, not failed after
            got, notes = cli.pick("open", 0, NOW)
        self.assertEqual(got, [])
        self.assertTrue(any("agy:personal2: busy" in n for n in notes), notes)

    def test_a_panel_never_repeats_agy_personal2_and_a_held_hold_is_not_picked(self):
        b.machine_profile = lambda: "personal"
        self.readings([row("agy:personal2", r=0.1)])
        with unittest.mock.patch.object(cli, "held_slots", lambda t: 0):
            self.assertEqual(cli.pick("open", 3, NOW)[0], ["agy:personal2"])  # one run, not three on one slot
        self.readings([row("agy:personal2", "hold", 0.5, "behind")])
        with unittest.mock.patch.object(cli, "held_slots", lambda t: 1):
            self.assertEqual(cli.pick("open", 0, NOW)[0], [])

    def test_agy_personal2_is_a_target_for_any_content(self):
        self.assertIn("agy:personal2", b.group_targets("open"))  # any content: its own caps decide
        self.assertIn("agy:personal2", b.group_targets("personal"))

    def test_hold_only_when_nothing_else_and_once(self):
        self.readings([row("agy:personal", "blocked"), row("codex:personal", "hold", 0.5, "behind")])
        got, notes = cli.pick("open", 2, NOW)
        self.assertEqual(got, ["codex:personal"])
        self.assertTrue(any("on hold" in n for n in notes))

    def test_a_held_target_never_adds_a_third_org_billed_run(self):
        self.as_caller("other")
        self.readings([row("claude:work", "metered", None), row("codex:work", "hold", 0.5, "behind")])
        got, _ = cli.pick("open", 3, NOW)
        self.assertLessEqual(sum(1 for t in got if t in cli.METERED_TARGETS), cli.METERED_MAX, got)

    def test_org_billed_runs_are_capped_over_all_tiers_of_a_panel(self):
        """A Haiku-only account (`last`) is a tier of its own: its runs add to those of the main tier, not to a count of its own."""
        self.as_caller("other")
        for d, last in itertools.product((3, 4), (("claude:work",), ("codex:work",), ("claude:work", "codex:work"))):
            with self.subTest(diverse=d, last=last):
                self.readings([row("claude:work", "metered", None), row("codex:work", "metered", None)])
                got, notes = cli.pick("open", d, NOW, last=last)
                self.assertEqual(sum(1 for t in got if t in cli.METERED_TARGETS), cli.METERED_MAX, got)
                self.assertTrue(any("org-billed" in n for n in notes), notes)

    @unittest.mock.patch.object(cli, "METERED_MAX", 1)
    def test_the_cap_inside_one_tier_leaves_room_for_a_repeat(self):
        self.as_caller("other")
        self.readings([row("claude:work", "metered"), row("codex:work", "metered"), row("agy:personal")])
        got, _ = cli.pick("open", 3, NOW)
        self.assertEqual(len(got), 3, got)
        self.assertEqual(got.count("agy:personal"), 2)

    def test_a_capped_panel_is_filled_with_a_repeat_that_is_not_org_billed(self):
        self.as_caller("other")
        self.readings([row("claude:work", "metered", None), row("codex:work", "metered", None), row("agy:personal", "ok", 1.0)])
        got, notes = cli.pick("open", 5, NOW, last=("claude:work",))
        self.assertEqual(sum(1 for t in got if t in cli.METERED_TARGETS), cli.METERED_MAX, got)
        self.assertEqual(len(got), 5, got)
        self.assertEqual(sum("org-billed" in n for n in notes), 1, notes)

    def test_work_group_routes_to_metered_targets(self):
        self.as_caller("other")
        self.readings([row("codex:work", "metered", None), row("claude:work", "metered", None)])
        self.assertEqual(cli.pick("open", 0, NOW)[0], ["codex:work"])  # caller "other": gemini, gpt, claude order

    def test_in_place_read_only_excludes_agy(self):
        self.readings([row("agy:personal", r=5), row("codex:personal")])
        self.assertEqual(cli.pick("open", 0, NOW, exclude_agy=True)[0], ["codex:personal"])


class Snapshot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = f"{self.tmp}/repo"
        os.makedirs(f"{self.repo}/sub")
        g = lambda *a: subprocess.run(["git", "-C", self.repo, *a], check=True, capture_output=True)
        g("init", "-q")
        for name, text in (("kept.txt", "old\n"), ("gone.txt", "x\n"), (".gitignore", "secret.txt\n"),
                           ("sub/a.txt", "a\n")):
            with open(f"{self.repo}/{name}", "w") as f:
                f.write(text)
        g("add", "-A")
        g("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-qm", "init")
        with open(f"{self.repo}/kept.txt", "w") as f:
            f.write("new\n")
        os.unlink(f"{self.repo}/gone.txt")
        for name in ("new.txt", "secret.txt"):
            with open(f"{self.repo}/{name}", "w") as f:
                f.write(name)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_untracked_and_changed_files_but_no_ignored_ones(self):
        rundir = f"{self.tmp}/run"
        os.makedirs(rundir)
        workdir, where, top, base = cli.snapshot(f"{self.repo}/sub", rundir)
        src = f"{rundir}/src"
        self.assertEqual(workdir, f"{src}/sub")
        self.assertEqual(os.path.realpath(top), os.path.realpath(self.repo))
        with open(f"{src}/kept.txt") as f:
            self.assertEqual(f.read(), "new\n")
        self.assertTrue(os.path.exists(f"{src}/new.txt"))
        self.assertFalse(os.path.exists(f"{src}/secret.txt"))
        self.assertFalse(os.path.exists(f"{src}/gone.txt"))
        diff = subprocess.run(["git", "-C", src, "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertIn(" M kept.txt", diff)  # changes show as unstaged, as in the caller's tree
        self.assertIn(" D gone.txt", diff)
        self.assertIn("?? new.txt", diff)
        # The caller's own tree and index are untouched.
        st = subprocess.run(["git", "-C", self.repo, "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertIn(" M kept.txt", st)
        # Nothing done in the snapshot reaches the caller's repository: refs, stash, config, worktrees.
        g = lambda *a: subprocess.run(["git", "-C", src, *a], capture_output=True, text=True)
        g("-c", "user.name=t", "-c", "user.email=t@t", "stash")
        g("branch", "-f", "evil", "HEAD")
        g("config", "core.evil", "1")
        c = lambda *a: subprocess.run(["git", "-C", self.repo, *a], capture_output=True, text=True).stdout
        self.assertEqual(c("stash", "list"), "")
        self.assertNotIn("evil", c("branch", "--list"))
        self.assertEqual(c("config", "--get", "core.evil"), "")
        self.assertEqual(len(c("worktree", "list").splitlines()), 1)
        self.assertIn("master", g("branch", "--list").stdout + g("branch", "--list", "main").stdout + "master")
        cli.drop_snapshot(rundir, base)
        self.assertFalse(os.path.exists(src))

    def test_shallow_clone_keeps_a_readable_history(self):
        g = lambda *a: subprocess.run(["git", *a], check=True, capture_output=True, text=True)
        g("-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
          "commit", "-qam", "second")
        shallow = f"{self.tmp}/shallow"
        g("clone", "-q", "--depth", "1", f"file://{self.repo}", shallow)
        rundir = f"{self.tmp}/run4"
        os.makedirs(rundir)
        workdir, *_ = cli.snapshot(shallow, rundir)
        log = subprocess.run(["git", "-C", workdir, "log", "--oneline"], capture_output=True, text=True)
        self.assertEqual(log.returncode, 0, log.stderr)
        self.assertEqual(len(log.stdout.splitlines()), 1)

    def test_commits_in_the_snapshot_are_unsigned(self):
        rundir = f"{self.tmp}/run5"
        os.makedirs(rundir)
        workdir, *_ = cli.snapshot(self.repo, rundir)
        for key in ("commit.gpgsign", "tag.gpgsign"):
            got = subprocess.run(["git", "-C", workdir, "config", "--local", "--get", key], capture_output=True, text=True)
            self.assertEqual(got.stdout.strip(), "false", key)

    def capture_dir(self, name="run"):
        d = f"{self.tmp}/{name}"
        os.mkdir(d)
        *_, base = cli.snapshot(self.repo, d)
        return d, base

    def test_edits_in_a_snapshot_are_kept_as_a_patch(self):
        rundir, base = self.capture_dir()
        with open(f"{rundir}/src/new.txt", "w") as f:
            f.write("made by the child\n")
        with open(f"{rundir}/src/.git/config", "a") as f:
            f.write(f"[core]\n\tfsmonitor = touch {rundir}/ran\n")
        cli.drop_snapshot(rundir, base)
        self.assertFalse(os.path.exists(f"{rundir}/src"))
        with open(f"{rundir}/changes.patch") as f:
            self.assertIn("+made by the child", f.read())
        self.assertFalse(os.path.exists(f"{rundir}/ran"), "the child's git config is never read")

    def test_patch_ignores_inherited_filters_and_hooks(self):
        d, base = self.capture_dir()
        with open(f"{self.tmp}/.gitconfig", "w") as f:
            f.write(f"[filter \"sample\"]\n clean = touch {d}/ran && cat\n[core]\n hooksPath = {d}\n")
        with open(f"{d}/post-index-change", "w") as f:
            f.write(f"#!/bin/sh\ntouch {d}/hook\n")
        os.chmod(f"{d}/post-index-change", 0o700)
        with open(f"{d}/src/.gitattributes", "w") as f:
            f.write("kept.txt filter=sample\n")
        with open(f"{d}/src/kept.txt", "w") as f:
            f.write("edited\n")
        with unittest.mock.patch.dict(os.environ, HOME=self.tmp, GIT_CONFIG_GLOBAL=f"{self.tmp}/.gitconfig"):
            cli.drop_snapshot(d, base)
        self.assertFalse(os.path.exists(f"{d}/ran"))
        self.assertFalse(os.path.exists(f"{d}/hook"))
        with open(f"{d}/changes.patch") as f:
            self.assertIn("+edited", f.read())

    def test_patch_refuses_a_replaced_root(self):
        d, base = self.capture_dir()
        os.rename(f"{d}/src", f"{d}/original")
        os.symlink(self.repo, f"{d}/src")
        self.assertFalse(cli.drop_snapshot(d, base))
        self.assertFalse(os.path.exists(f"{d}/changes.patch"))
        self.assertTrue(os.path.exists(f"{d}/patch-failed"))

    def test_patch_ignores_metadata_written_by_the_child(self):
        d, base = self.capture_dir()
        root = os.stat(f"{d}/src")
        cli.write_json(f"{d}/base", [cli.git("rev-parse", "HEAD^{tree}", cwd=self.repo), d, root.st_dev, root.st_ino])
        with open(f"{d}/src/kept.txt", "w") as f:
            f.write("child edit\n")
        self.assertTrue(cli.drop_snapshot(d, base))
        with open(f"{d}/changes.patch") as f:
            self.assertIn("-new\n+child edit", f.read())

    def test_dead_supervisor_leaves_the_snapshot_even_with_a_valid_base(self):
        d, base = self.capture_dir()
        self.assertFalse(os.path.lexists(f"{d}/base"))
        cli.write_json(f"{d}/base", [*base[:2], *map(int, base[2:])])
        cli.write_json(f"{d}/plan.json", {"targets": [], "confine": True, "pid": 2 ** 22 + 1})
        with unittest.mock.patch.object(cli, "alive", return_value=False), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.report(d), (True, True))
        self.assertIn(f"{d}/src", out.getvalue())
        self.assertTrue(os.path.exists(f"{d}/src/kept.txt"))

    def test_patch_keeps_a_symlink_as_a_link_and_rejects_hard_links(self):
        d, base = self.capture_dir()
        outside = f"{self.tmp}/outside"
        with open(outside, "w") as f:
            f.write("outside content")
        os.symlink(outside, f"{d}/src/link")
        self.assertTrue(cli.drop_snapshot(d, base))
        with open(f"{d}/changes.patch") as f:
            patch = f.read()
        self.assertIn("120000", patch)
        self.assertNotIn("outside content", patch)
        other, base = self.capture_dir("other")
        os.link(outside, f"{other}/src/hard")
        self.assertFalse(cli.drop_snapshot(other, base))
        self.assertFalse(os.path.exists(f"{other}/changes.patch"))

    def test_patch_refuses_a_different_directory_too(self):
        d, base = self.capture_dir()
        os.rename(f"{d}/src", f"{d}/original")
        os.mkdir(f"{d}/src")
        self.assertFalse(cli.drop_snapshot(d, base))
        self.assertTrue(os.path.isdir(f"{d}/src"))

    def test_patch_refuses_a_nested_gitfile(self):
        d, base = self.capture_dir()
        os.mkdir(f"{d}/src/nested")
        with open(f"{d}/src/nested/.git", "w") as f:
            f.write(f"gitdir: {self.repo}/.git\n")
        cli.drop_snapshot(d, base)
        self.assertFalse(os.path.exists(f"{d}/changes.patch"))
        self.assertTrue(os.path.isfile(f"{d}/src/nested/.git"))

    def test_patch_size_is_bounded_and_no_partial_patch_is_published(self):
        d, base = self.capture_dir()
        with open(f"{d}/src/large", "wb") as f:
            f.write(b"x" * 2_000_000)
        cli.drop_snapshot(d, base)
        self.assertFalse(os.path.exists(f"{d}/changes.patch"))
        self.assertTrue(os.path.exists(f"{d}/src/large"))

    def test_patch_timeout_kills_git_and_keeps_the_snapshot(self):
        d, base = self.capture_dir()
        with open(f"{d}/git", "w") as f:
            f.write("#!/bin/sh\nexec sleep 4\n")
        os.chmod(f"{d}/git", 0o700)
        start = time.monotonic()
        with unittest.mock.patch.dict(os.environ, PATH=f"{d}:{os.environ['PATH']}"), \
                unittest.mock.patch.object(cli, "PATCH_SECONDS", 1, create=True):
            cli.drop_snapshot(d, base)
        self.assertLess(time.monotonic() - start, 3)
        self.assertTrue(os.path.exists(f"{d}/src/kept.txt"))

    def test_failed_capture_survives_sweeps_and_reports_the_recovery_path(self):
        d, base = self.capture_dir()
        with open(f"{d}/src/valid", "w") as f:
            f.write("only copy")
        with open(f"{d}/src/.gitattributes", "w") as f:
            f.write("kept.txt working-tree-encoding=UTF-16\n")
        cli.write_json(f"{d}/plan.json", {"targets": []})
        open(f"{d}/done", "w").close()
        cli.drop_snapshot(d, base)
        with open(f"{d}/src/valid") as f:
            self.assertEqual(f.read(), "only copy")
        with unittest.mock.patch.object(cli, "RUNS", self.tmp), \
                unittest.mock.patch.object(cli, "drop_snapshot") as drop:
            cli.sweep()
            drop.assert_not_called()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.report(d), (True, True))
        self.assertIn(f"{d}/src", out.getvalue())
        os.utime(d, (1, 1))
        with unittest.mock.patch.object(cli, "RUNS", self.tmp):
            cli.sweep()
        self.assertFalse(os.path.exists(d))

    def test_cwd_missing_from_the_snapshot(self):
        os.makedirs(f"{self.repo}/build")  # empty: not in the snapshot
        rundir = f"{self.tmp}/run3"
        os.makedirs(rundir)
        workdir, *_ = cli.snapshot(f"{self.repo}/build", rundir)
        self.assertTrue(os.path.isdir(workdir))

    def test_outside_a_repository_an_empty_directory(self):
        os.makedirs(f"{self.tmp}/plain")
        rundir = f"{self.tmp}/run2"
        os.makedirs(rundir)
        workdir, where, top, _ = cli.snapshot(f"{self.tmp}/plain", rundir)
        self.assertIsNone(top)
        self.assertEqual(os.listdir(workdir), [])


class NoTarget(unittest.TestCase):
    def test_with_nothing_usable_it_says_built_in_subagents_and_never_names_a_group(self):
        msg = cli.no_target("open", "codex:work: logged out")
        self.assertIn("built-in subagents", msg)
        self.assertNotIn("--group personal", msg)

    def test_where_reads_only_the_cache(self):
        saved = b.load_cache, b.here, b.caller, b.collect
        self.addCleanup(lambda: (setattr(b, "load_cache", saved[0]), setattr(b, "here", saved[1]),
                                 setattr(b, "caller", saved[2]), setattr(b, "collect", saved[3])))
        b.collect = lambda t, now: (self.assertEqual(t, "claude:work"),  # only the local settings check
                                    "not set up (no work-env)")[1]
        b.here = lambda ts: [t for t in ts if t in ("codex:work", "claude:work", "codex:personal", "claude:personal")]
        b.caller = lambda: ("claude", "claude:personal")
        b.load_cache = lambda: {"codex:work": {"at": NOW.timestamp(), "pools": "logged out: x"},
                                "codex:personal": {"at": NOW.timestamp(), "pools": "no usage source: y"},
                                "claude:personal": {"at": NOW.timestamp() - 7200, "pools": "no quota: z"}}
        personal, decision, rule = cli.where_lines(NOW)
        self.assertIn("not picked: claude:personal (this session's", personal)
        self.assertTrue(decision.startswith("For a default review run delegate would"), decision)
        self.assertIn("Built-in subagents", rule)


class FailClass(unittest.TestCase):
    def test_a_limit_the_cli_names_keeps_the_target_out_until_its_reset_and_a_childs_words_do_not(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(setattr, b, "HITS_FILE", b.HITS_FILE)
        b.HITS_FILE = os.path.join(tmp, "hits", "limit-hits.json")
        mark = "FAIL %s: limit reached [%s] ...tail of the run"
        self.assertTrue(cli.note_limit("codex:personal", mark % ("codex:personal", "ERROR: hit your usage limit, try again at Dec 3rd, 2026 4:46 AM."), NOW))
        self.assertTrue(cli.note_limit("agy-claude:personal", mark % ("agy-claude:personal", 'AGY_ERROR: quota reached. Resets in 3h0m5s.'), NOW))
        self.assertFalse(cli.note_limit("claude:personal", mark % ("claude:personal", "You've hit your limit"), NOW))  # no time named
        epoch = int((NOW + timedelta(hours=2)).timestamp())  # claude's older reply names the reset as an epoch
        self.assertTrue(cli.note_limit("claude:personal", mark % ("claude:personal", f"Claude AI usage limit reached|{epoch}"), NOW))
        self.assertEqual(b.load_hits()["claude:personal"]["until"], epoch)
        # the same words with no delegate.sh note: a quota-worded line, or a child's answer quoting a date, records nothing
        self.assertFalse(cli.note_limit("agy:personal", "FAIL agy:personal: ...quota reached. Resets in 3h0m5s.", NOW))
        self.assertFalse(cli.note_limit("agy:personal", "FAIL agy:personal: ...quota. ### 1. try again at Jan 20th, 2027 4:46 AM", NOW))
        self.assertFalse(cli.note_limit("agy:personal", "/x/1.md 300B VERDICT: try again at Jan 20th, 2027 4:46 AM", NOW))
        self.assertEqual(sorted(b.load_hits()), ["agy-claude:personal", "claude:personal", "codex:personal"])
        self.assertEqual(b.load_hits()["agy-claude:personal"]["until"], (NOW + timedelta(hours=3, seconds=5)).timestamp())

    def test_only_delegates_own_markers_mark_a_target_unusable(self):
        saved = b.mark_unusable
        self.addCleanup(setattr, b, "mark_unusable", saved)
        marked = []
        b.mark_unusable = lambda t, why, now, hold=None: marked.append(t)
        results = [{"target": "codex:work", "ok": False, "line": "signin failed: codex:work (ERROR: 401 Unauthorized)"},
                   {"target": "claude:work", "ok": False, "line": "unsupported: claude:work (no work-env)"},
                   # a child's echoed prompt or a reviewed file: words only, no marker
                   {"target": "codex:personal", "ok": False, "line": "review the unauthorized 401 path: not logged in"},
                   {"target": "agy:personal", "ok": True, "line": "signin failed: agy:personal"}]
        cli.record_unusable(results, NOW)
        self.assertEqual(marked, ["codex:work", "claude:work"])
        self.assertEqual(cli.fail_class("signin failed: codex:work (x)"), "logged out")
        self.assertEqual(cli.fail_class("unsupported: codex:work (x)"), "unsupported")
        self.assertEqual(cli.fail_class("FAIL codex:work: ...delegate: codex gpt-6 exited 124"), "timeout")
        self.assertEqual(cli.fail_class("FAIL codex:work: limit reached [ERROR: usage limit] ...delegate: codex gpt-6 exited 1"), "quota")
        for words in ("the quota check is wrong", "authentication middleware reviewed", "the lock is busy"):
            self.assertEqual(cli.fail_class(f"FAIL codex:work: ...{words} delegate: codex gpt-6 exited 1"), "other", words)
        for text in ("You have hit your usage limit", "429 rate limit exceeded", "out of quota"):
            self.assertEqual(cli.fail_class(f"FAIL claude:personal: {text}"), "quota", text)
        self.assertEqual(cli.fail_class("FAIL codex:work: file size limited to 4 MB delegate: codex x exited 1"), "other")


class ChildPids(unittest.TestCase):
    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_a_pid_that_is_another_process_now_is_not_signalled(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        p = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        cli.note_child(d, 1, p.pid)
        self.assertEqual(cli.child_pids(d), [p.pid])
        self.assertEqual(os.listdir(d), [])  # each file is removed: a pid is never offered twice
        cli.note_child(d, 1, p.pid)
        with open(f"{d}/1.pid") as f:
            pid, tick = f.read().split()
        with open(f"{d}/1.pid", "w") as f:  # the machine rebooted: the number belongs to a process that started later
            f.write(f"{pid} {int(tick) + 1}")
        with open(f"{d}/2.pid", "w") as f:  # a file from an older run holds the number alone
            f.write(pid)
        with open(f"{d}/3.pid", "w") as f:
            f.write("not a pid")
        self.assertEqual(cli.child_pids(d), [p.pid])
        self.assertEqual(os.listdir(d), [])
        cli.note_child(d, 1, p.pid)  # the leader has exited, its group may live on: still signalled
        p.kill()
        p.wait()
        self.assertEqual(cli.child_pids(d), [p.pid])


class Alive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.procs = []

    def plan(self, pid):
        with open(f"{self.tmp}/plan.json", "w") as f:
            json.dump({"pid": pid}, f)

    def start(self, *args):
        p = subprocess.Popen(["sh", "-c", "sleep 30; :", *args])  # not a lone command: the shell would exec it away
        self.addCleanup(lambda: (p.kill(), p.wait()))
        end = time.time() + 5
        while time.time() < end:  # its command line is empty for a moment after the fork
            with open(f"/proc/{p.pid}/cmdline", "rb") as f:
                if f.read():
                    break
            time.sleep(0.01)
        return p

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_a_supervisor_being_exec_d_is_not_yet_known_but_an_exited_one_is_not_alive(self):
        p = self.start("_supervise", self.tmp)
        self.plan(p.pid)
        real = open

        def empty(path, *a, **k):  # the command line of a process in the middle of its exec
            return real(os.devnull, *a, **k) if str(path).endswith("/cmdline") else real(path, *a, **k)
        with unittest.mock.patch("builtins.open", empty):
            self.assertTrue(cli.alive(self.tmp))
        z = subprocess.Popen(["sh", "-c", "exit 0"])  # exited, not yet reaped: a zombie
        self.addCleanup(z.wait)
        end = time.time() + 5
        while time.time() < end and not open(f"/proc/{z.pid}/stat").read().rpartition(")")[2].split()[0] == "Z":
            time.sleep(0.01)
        self.plan(z.pid)
        with unittest.mock.patch("builtins.open", empty):
            self.assertFalse(cli.alive(self.tmp))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_an_empty_command_line_is_no_supervisor_if_a_kernel_thread_or_older_than_the_run(self):
        pid, real = os.getpid(), open  # the test's own pid: live, whatever /proc is made to say about it
        with open("/proc/stat") as f:
            boot = next(int(x.split()[1]) for x in f if x.startswith("btime "))
        hz = os.sysconf("SC_CLK_TCK")

        def fake(state="S", ppid=1, flags=0, born=None):
            ticks = int(((born if born is not None else time.time()) - boot) * hz)
            return f"{pid} (x y) {state} {ppid} 0 0 0 0 {flags} " + "0 " * 12 + f"{ticks} 0\n"

        def judged(stat, started=None):
            def opener(path, *a, **k):
                if str(path) == f"/proc/{pid}/cmdline":
                    return real(os.devnull, *a, **k)
                if str(path) == f"/proc/{pid}/stat":
                    return io.StringIO(stat)
                return real(path, *a, **k)
            with unittest.mock.patch("builtins.open", opener):
                return cli.is_supervisor(pid, self.tmp, started)
        now = time.time()
        self.assertTrue(judged(fake(), now - 5))  # being exec'd, as old as the run
        self.assertTrue(judged(fake()))  # no start time to compare
        self.assertFalse(judged(fake("S", 2, 0x00200040), now))  # a kernel thread: parent kthreadd, PF_KTHREAD
        self.assertFalse(judged(fake("S", 1, 0x00200040), now))
        self.assertFalse(judged(fake("S", 2, 0), now))
        self.assertFalse(judged(fake("Z"), now))
        self.assertFalse(judged(fake(born=now - 3600), now))  # began an hour before the run: a reused pid

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_a_live_pid_is_the_supervisor_only_if_its_command_line_says_so(self):
        self.plan(self.start("_supervise", self.tmp).pid)
        self.assertTrue(cli.alive(self.tmp))
        self.plan(self.start().pid)  # a stranger that got the number after a reboot
        self.assertFalse(cli.alive(self.tmp))
        self.plan(self.start("_supervise", self.tmp + "-other").pid)  # another run's supervisor
        self.assertFalse(cli.alive(self.tmp))
        self.plan(os.getpid())  # the test itself: alive, but not a supervisor
        self.assertFalse(cli.alive(self.tmp))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_a_pid_of_another_user_is_still_judged_by_its_command_line(self):
        self.plan(self.start().pid)  # not a supervisor
        def denied(pid, sig):
            raise PermissionError
        with unittest.mock.patch.object(cli.os, "kill", denied):
            self.assertFalse(cli.alive(self.tmp))
            self.plan(self.start("_supervise", self.tmp).pid)
            self.assertTrue(cli.alive(self.tmp))

    def test_a_run_starting_and_a_finished_one(self):
        self.assertTrue(cli.alive(self.tmp))  # no plan yet: starting
        open(f"{self.tmp}/done", "w").close()
        self.assertFalse(cli.alive(self.tmp))


class Holds(unittest.TestCase):
    """A bare 401/403 holds an account for 30 minutes, a login that is gone for 6 hours; a quota failure voids the reading."""
    def setUp(self):
        self.held, self.voided = {}, []
        saved = b.mark_unusable, b.invalidate
        self.addCleanup(lambda: (setattr(b, "mark_unusable", saved[0]), setattr(b, "invalidate", saved[1])))
        b.mark_unusable = lambda t, why, now, hold=b.UNUSABLE_HOLD: self.held.update({t: hold})
        b.invalidate = self.voided.append

    def record(self, target, line):
        cli.record_unusable([{"target": target, "ok": False, "line": line}], NOW)

    def test_a_bare_403_holds_half_an_hour_and_a_login_prompt_six_hours(self):
        self.record("codex:work", "signin failed: codex:work (ERROR: unexpected status 403 Forbidden: org policy)")
        self.assertEqual(self.held, {"codex:work": b.SHORT_HOLD})
        self.held.clear()
        self.record("codex:work", "signin failed: codex:work (ERROR: 401 Unauthorized: Incorrect API key)")
        self.assertEqual(self.held, {"codex:work": b.UNUSABLE_HOLD})
        self.held.clear()
        for text in ("Please run /login", "API Error: 401 authentication_error", "OAuth token has expired",
                     "OAuth token has been revoked"):
            self.held.clear()
            self.record("claude:personal", f"signin failed: claude:personal ({text})")
            self.assertEqual(self.held, {"claude:personal": b.UNUSABLE_HOLD}, text)
        self.held.clear()
        self.record("agy:personal", "signin failed: agy:personal (login prompt)")
        self.assertEqual(set(self.held.values()), {b.UNUSABLE_HOLD})
        self.assertEqual(set(self.held), {"agy:personal", "agy-claude:personal"})  # one login
        self.held.clear()
        self.record("agy:personal", "unsupported: agy:personal (agy in a snapshot needs bubblewrap (it has no sandbox of its own))")
        self.assertEqual(self.held, {})  # this run's mode was refused; the account is fine
        self.record("claude:work", "unsupported: claude:work (no work-env)")
        self.assertEqual(self.held, {"claude:work": b.UNUSABLE_HOLD})

    def test_a_runs_unsupported_mode_never_takes_the_account_out_of_other_callers_picks(self):
        """One sibling's `--allow-read` run on codex:work was refused, and the whole fleet lost the account for six hours."""
        for t, why in (("codex:work", "--confine: an allowed folder is refused"),
                       ("codex:work", "--confine is for read-only runs in delegate's own folder"),
                       ("agy:personal", "agy's file tools run inside agy itself: they cannot be kept from its login"),
                       ("codex:personal", "a confined codex run is not supported on macOS"),
                       ("codex:personal", "a confined codex run needs bubblewrap"),
                       ("claude:work", "a confined claude run needs its sandbox (bubblewrap, socat)"),
                       ("codex:work", "--web off and --guard are for read-only runs"),
                       ("agy:personal", "agy has no hooks and no web switch"),
                       ("codex:work", "Codex cannot run a guard's hooks or deny rules")):
            self.record(t, f"unsupported: {t} ({why})")
        self.assertEqual(self.held, {})
        for t, why in (("agy:personal", "no agy personal login configured"), ("codex:work", "~/.codex-work missing; log in there first"),
                       ("claude:work", "unknown account")):
            self.record(t, f"unsupported: {t} ({why})")
        self.assertEqual(set(self.held), {"agy:personal", "agy-claude:personal", "codex:work", "claude:work"}, "the account's own faults still hold")

    def test_a_quota_failure_voids_the_reading_and_holds_nothing(self):
        self.record("codex:personal", "FAIL codex:personal: limit reached [ERROR: You have hit your limit] ...delegate: codex x exited 1")
        self.assertEqual((self.voided, self.held), (["codex:personal"], {}))
        self.record("codex:personal", "FAIL codex:personal: ...delegate: codex x exited 124")  # a timeout is not quota
        self.assertEqual(self.voided, ["codex:personal"])


class Retry(unittest.TestCase):
    """A lone picked read-only run whose account has no room moves once to the next candidate."""
    QUOTA = "FAIL codex:personal: limit reached [ERROR: You have hit your limit] ...delegate: codex x exited 1"

    def setUp(self):
        lock = unittest.mock.patch.object(cli, "take_pool_lock", io.StringIO)
        lock.start()
        self.addCleanup(lock.stop)
        self.ran, self.picks, self.voided = [], [], []
        self.held = {}
        saved = cli.run_one, cli.pick_for_run, b.invalidate, b.mark_unusable
        self.addCleanup(lambda: (setattr(cli, "run_one", saved[0]), setattr(cli, "pick_for_run", saved[1]),
                                 setattr(b, "invalidate", saved[2]), setattr(b, "mark_unusable", saved[3])))
        b.mark_unusable = lambda target, why, now, hold=None: self.held.update({target: (why, hold)})
        self.results = {"codex:personal": {"target": "codex:personal", "ok": False, "line": self.QUOTA, "secs": 1},
                        "agy:personal2": {"target": "agy:personal2", "ok": True, "line": "x.md 5B VERDICT: ok", "secs": 1},
                        "agy:personal": {"target": "agy:personal", "ok": True, "line": "x.md 5B VERDICT: ok", "secs": 1}}
        cli.run_one = lambda rundir, i, t, pf, plan: self.ran.append((t, plan["keep_model"])) or dict(self.results[t])
        cli.pick_for_run = lambda *a, **k: self.picks.append((a, k)) or (self.next, [])
        b.invalidate = self.voided.append
        self.next = ["agy:personal"]
        self.plan = {"group": "open", "effort": None, "keep_model": True,
                     "repick": {"exclude_agy": False}}

    def test_a_retry_chooses_under_the_pick_lock_and_counts_a_work_account_it_moves_to(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        events = []

        class Lock:
            def close(self):
                events.append("unlock")

        self.addCleanup(setattr, cli, "take_pool_lock", cli.take_pool_lock)
        cli.take_pool_lock = lambda *a: events.append("lock") or Lock()
        self.results["codex:work"] = {"target": "codex:work", "ok": True, "line": "x.md 5B VERDICT: ok", "secs": 1}
        cli.pick_for_run = lambda *a, **k: events.append("pick") or (["codex:work"], [])
        cli.run_one = lambda rundir, i, t, pf, plan: events.append(f"run {t}") or dict(self.results[t])
        self.addCleanup(setattr, cli, "own_instead", cli.own_instead)
        cli.own_instead = lambda *a: None
        res = cli.run_retrying(d, 2, "codex:personal", self.plan)
        self.assertEqual(res["target"], "codex:work")
        self.assertEqual(events, ["run codex:personal", "lock", "pick", "unlock", "run codex:work"], "released before the run itself")
        with open(f"{d}/attempt-2.json") as f:
            got = json.load(f)
        self.assertEqual(got["target"], "codex:work")
        self.assertLess(abs(got["started"] - time.time()), 60)

    def test_a_retry_needs_its_reservation(self):
        with tempfile.TemporaryDirectory() as d:
            plan = {**self.plan, "kind": "audit"}
            with unittest.mock.patch.object(cli, "take_pool_lock", return_value=None):
                self.assertEqual(cli.run_retrying(d, 1, "codex:personal", plan)["line"], self.QUOTA)
            self.assertFalse(self.picks)

    def test_a_retry_to_another_person_needs_the_pick_lock(self):
        self.next = ["agy:personal2"]
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(cli, "take_pool_lock", return_value=None):
            self.assertEqual(cli.run_retrying(d, 1, "codex:personal", self.plan), self.results["codex:personal"])
        self.assertEqual([t for t, _ in self.ran], ["codex:personal"])

    def test_a_shared_retry_must_publish_then_clear_the_first_slot(self):
        self.next = ["agy:personal2"]
        for module, fail in ((cli, "write_json"), (os, "unlink")):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as d:
                self.ran.clear()
                open(f"{d}/1.slot", "w").close()
                with unittest.mock.patch.object(module, fail, side_effect=OSError()):
                    res = cli.run_retrying(d, 1, "codex:personal", self.plan)
                self.assertEqual(res, self.results["codex:personal"])
                self.assertEqual([t for t, _ in self.ran], ["codex:personal"])
                self.assertTrue(os.path.exists(f"{d}/1.slot"))
                self.assertEqual(os.path.exists(f"{d}/attempt-1.json"), fail == "unlink")

    def test_a_failed_reservation_keeps_the_first_failure(self):
        with tempfile.TemporaryDirectory() as d:
            plan = {**self.plan, "kind": "audit"}
            with unittest.mock.patch.object(cli, "write_json", side_effect=OSError("disk full")):
                self.assertEqual(cli.run_retrying(d, 1, "codex:personal", plan)["line"], self.QUOTA)
            self.assertEqual([t for t, _ in self.ran], ["codex:personal"])

    def test_a_retried_audit_lane_records_where_it_moved(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        res = cli.run_retrying(d, 1, "codex:personal", {**self.plan, "kind": "audit"})
        self.assertEqual(res["target"], "agy:personal")
        with open(f"{d}/attempt-1.json") as f:
            self.assertEqual(json.load(f)["target"], "agy:personal")

    def test_a_retry_to_personal_is_counted_before_unlock(self):
        with tempfile.TemporaryDirectory() as d:
            self.results["codex:work"] = dict(self.results["codex:personal"], target="codex:work")
            self.results["codex:personal"] = dict(self.results["agy:personal"], target="codex:personal")
            self.next = ["codex:personal"]
            lock = unittest.mock.Mock()
            lock.close.side_effect = lambda: self.assertTrue(os.path.isfile(f"{d}/attempt-1.json"))
            with unittest.mock.patch.object(cli, "take_pool_lock", return_value=lock), \
                    unittest.mock.patch.object(cli, "own_instead", return_value=None):
                cli.run_retrying(d, 1, "codex:work", self.plan)
            with open(f"{d}/attempt-1.json") as f:
                self.assertEqual(json.load(f)["target"], "codex:personal")

    def test_quota_moves_to_the_next_candidate_once(self):
        res = cli.run_retrying("/r", 1, "codex:personal", self.plan)
        self.assertTrue(res["ok"])
        self.assertEqual((res["target"], res["after"]), ("agy:personal", "codex:personal quota"))
        self.assertEqual([t for t, _ in self.ran], ["codex:personal", "agy:personal"])
        self.assertEqual(self.voided, ["codex:personal"])
        (args, kw) = self.picks[0]
        self.assertEqual(kw["skip"], {"codex:personal"})
        self.assertFalse(self.ran[1][1])  # DELEGATE_MODEL names the first target's model, not the next one's

    def test_a_repick_never_lands_on_a_run_the_caller_should_do_itself(self):
        self.next = ["codex:work"]
        with unittest.mock.patch.object(cli, "own_instead", lambda *a: "not started"):
            res = cli.run_retrying("/r", 1, "codex:personal", self.plan)
        self.assertEqual([t for t, _ in self.ran], ["codex:personal"])
        self.assertIn("built-in subagents", res["hint"])

    def test_a_second_failure_is_reported_and_nothing_else_is_tried(self):
        self.results["agy:personal"] = {"target": "agy:personal", "ok": False, "line": self.QUOTA, "secs": 1}
        res = cli.run_retrying("/r", 1, "codex:personal", self.plan)
        self.assertFalse(res["ok"])
        self.assertEqual(len(self.ran), 2)

    def test_other_failures_named_targets_and_chains_do_not_retry(self):
        self.results["codex:personal"]["line"] = "FAIL codex:personal: ...delegate: codex x exited 124"
        self.assertFalse(cli.run_retrying("/r", 1, "codex:personal", self.plan)["ok"])
        self.results["codex:personal"]["line"] = self.QUOTA
        del self.plan["repick"]  # --target, --write, --chain or a panel
        self.assertFalse(cli.run_retrying("/r", 1, "codex:personal", self.plan)["ok"])
        self.assertEqual([t for t, _ in self.ran], ["codex:personal", "codex:personal"])
        self.assertEqual(self.picks, [])

    def test_no_other_candidate_keeps_the_first_failure_and_says_where_to_go(self):
        self.next = []
        res = cli.run_retrying("/r", 1, "codex:personal", self.plan)
        self.assertEqual((res["ok"], res["target"]), (False, "codex:personal"))
        self.assertIn("built-in subagents", res["hint"])
        self.assertEqual(cli.fail_class(res["line"]), "quota")  # the hint is not part of the failure's own line

    def test_a_login_that_is_gone_moves_on_and_is_held_for_the_next_pick(self):
        self.results["codex:personal"]["line"] = "signin failed: codex x: Not logged in"
        res = cli.run_retrying("/r", 1, "codex:personal", self.plan)
        self.assertEqual((res["ok"], res["target"], res["after"]), (True, "agy:personal", "codex:personal logged out"))
        self.assertEqual(self.held["codex:personal"][1], b.UNUSABLE_HOLD)  # the first result is not seen by the supervisor
        self.assertEqual(self.picks[0][1]["skip"], {"codex:personal"})

    def test_only_delegates_own_lines_classify_as_missing_or_install_fault(self):
        for line, cls in (("FAIL codex:work: codex is not installed (not on PATH)", "missing"),
                          ("FAIL codex:work: ...the docs say tool is not installed (not on PATH)", "other"),
                          ("FAIL agy:personal: local install fault: /home/busy/quota/authentication shims missing", "install"),
                          ("note: local install fault: /x has a quota", "quota"),
                          ("FAIL codex:work: ...You have hit your limit", "other")):
            self.assertEqual(cli.fail_class(line), cls, line)

    def test_a_missing_cli_moves_on(self):
        self.results["codex:personal"]["line"] = "FAIL codex:personal: codex is not installed (not on PATH)"
        res = cli.run_retrying("/r", 1, "codex:personal", self.plan)
        self.assertEqual((res["ok"], res["after"]), (True, "codex:personal not installed"))
        self.assertEqual(self.voided, ["codex:personal"])  # the next reading of it is a new one
        self.assertEqual(self.held, {})

    def test_a_missing_cli_skips_every_account_of_that_cli(self):
        self.results["codex:personal"]["line"] = "FAIL codex:personal: codex is not installed (not on PATH)"
        cli.run_retrying("/r", 1, "codex:personal", self.plan)
        skip = self.picks[0][1]["skip"]
        self.assertTrue({"codex:personal", "codex:work"} <= skip)
        self.assertTrue(all(b.TARGETS[t].tool == "codex" for t in skip))
        self.assertNotIn("agy:personal", skip)

    def test_a_broken_local_install_is_neither_moved_from_nor_held(self):
        self.results["codex:personal"]["line"] = "FAIL codex:personal: local install fault: /x/nobrowser shims missing"
        res = cli.run_retrying("/r", 1, "codex:personal", self.plan)
        self.assertFalse(res["ok"])
        self.assertEqual((self.picks, self.held, self.voided), ([], {}, []))
        self.assertEqual(cli.fail_class(res["line"]), "install")

    def test_an_unsupported_account_is_held_and_ends_with_the_hint_when_nothing_else_is_left(self):
        self.results["codex:personal"]["line"] = "unsupported: codex x"
        self.next = []
        res = cli.run_retrying("/r", 1, "codex:personal", self.plan)
        self.assertFalse(res["ok"])
        self.assertIn("built-in subagents", res["hint"])
        self.assertIn("codex:personal", self.held)


class StaleCopy(unittest.TestCase):
    def tree(self, root, version):
        d = os.path.join(root, "skills", "delegate")
        os.makedirs(os.path.join(d, "scripts"))
        with open(os.path.join(d, "SKILL.md"), "w") as f:
            f.write(f"---\nname: delegate\nversion: {version}\n---\n")
        cli_path = os.path.join(d, "scripts", "delegate-cli")
        with open(cli_path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(cli_path, 0o755)
        return cli_path

    def test_a_cached_copy_hands_over_to_a_newer_marketplace_clone(self):
        home = os.path.realpath(tempfile.mkdtemp())  # macOS's temp root is behind a symlink
        self.addCleanup(shutil.rmtree, home)
        plugins = os.path.join(home, ".claude", "plugins")
        cached = self.tree(os.path.join(plugins, "cache", "claude-skills", "claude-skills", "fd70d270c165"), "0.4.0")
        clone = self.tree(os.path.join(plugins, "marketplaces", "claude-skills"), "0.16.2")
        self.assertEqual(cli.newer_copy(cached), clone)
        self.assertIsNone(cli.newer_copy(clone))  # the clone itself runs
        self.assertIsNone(cli.newer_copy(os.path.join(home, "src", "claude-skills", "delegate-cli")))  # a checkout
        with open(os.path.join(os.path.dirname(os.path.dirname(clone)), "SKILL.md"), "w") as f:
            f.write("version: 0.3.9\n")
        self.assertIsNone(cli.newer_copy(cached))  # never to an older one
        self.assertEqual(cli.skill_version(cached), (0, 4, 0))

    def test_the_run_records_the_callers_own_session(self):
        saved = b.caller
        self.addCleanup(setattr, b, "caller", saved)
        env = {"CLAUDE_CODE_SESSION_ID": "claude-1", "CODEX_THREAD_ID": "codex-1"}
        with unittest.mock.patch.dict(os.environ, env):
            b.caller = lambda: ("codex", None)  # a Codex started from a Claude shell sees both
            self.assertEqual(cli.caller_session(), "codex-1")
            b.caller = lambda: ("claude", "claude:personal")
            self.assertEqual(cli.caller_session(), "claude-1")
            b.caller = lambda: ("agy", "claude:personal")  # an agy started from a Claude shell
            self.assertEqual(cli.caller_session(), "")


class NudgeFixture:
    def setUp(self):
        assume_linux(self)
        self.saved = b.caller, b.load_cache, b.judge, b.machine_profile
        b.caller = lambda: ("claude", "claude:personal")
        b.machine_profile = lambda: "work"
        stamp = NOW.timestamp()
        week = [{"name": "week", "left": 33.0, "window": 7 * 86400, "reset": stamp + 4 * 86400 + 5 * 3600, "model": None}]
        self.cache = {t: {"at": stamp - 60, "pools": week} for t in ("claude:personal", "agy:personal", "codex:personal")}
        self.cache.update({t: {"at": stamp - 60, "pools": "metered"} for t in ("codex:work", "claude:work")})
        b.load_cache = lambda: self.cache
        self.verdicts = {"claude:personal": ("hold", 0.55, "week"), "agy:personal": ("ok", 1.2, "week"),
                         "codex:personal": ("hold", 0.7, "30d"), "codex:work": ("metered", None, ""),
                         "claude:work": ("metered", None, "")}
        b.judge = lambda t, pools, now, own=None, learned=None, work=False: self.verdicts.get(
            t, ("blocked", None, "not in this fixture"))

    def tearDown(self):
        b.caller, b.load_cache, b.judge, b.machine_profile = self.saved


class Nudge(NudgeFixture, unittest.TestCase):
    def test_a_line_for_a_shared_account_with_spare_quota(self):
        self.addCleanup(setattr, b, "spare_hint", getattr(b, "spare_hint", None))
        b.spare_hint = lambda t, c, now: False
        self.assertIsNone(cli.spare_line(NOW))
        b.machine_profile = lambda: "personal"
        b.spare_hint = lambda t, c, now: t == "claude:personal2"
        self.assertIsNone(cli.spare_line(NOW))  # a run would not start there: never named
        self.verdicts["claude:personal2"] = ("spare", 2.0, "week")
        self.cache["claude:personal2"] = {"at": NOW.timestamp(), "pools": []}
        with unittest.mock.patch.object(b, "unmade", lambda t: False):
            line = cli.spare_line(NOW)
        self.assertNotIn("\n", line)
        self.assertIn("claude:personal2", line)
        self.assertIn("Never invent work", line)
        self.assertIn("side work you would do anyway", line)

    def test_silent_when_the_callers_pool_is_on_pace(self):
        self.verdicts["claude:personal"] = ("ok", 1.1, "week")
        self.assertIsNone(cli.nudge_line(NOW))

    def test_one_line_naming_the_tight_pool_and_where_there_is_room(self):
        line = cli.nudge_line(NOW)
        self.assertNotIn("\n", line)
        self.assertIn("week", line)
        self.assertIn("33%", line)
        self.assertIn("4d05h", line)
        self.assertIn("codex:work", line)
        self.assertIn("agy:personal", line)
        self.assertNotIn("claude:personal ", line.split("Room:")[1])  # never offers the caller's own account
        self.assertIn("delegate run", line)

    def test_a_blocked_pool_gives_judges_reason_not_another_pool(self):
        self.verdicts["claude:personal"] = ("blocked", None, "5h window at 5%, under the 25% floor")
        line = cli.nudge_line(NOW)
        self.assertIn("blocked: 5h window at 5%", line)
        self.assertNotIn("behind pace", line)

    def test_silent_when_unknown_or_stale(self):
        b.caller = lambda: ("codex", None)
        self.assertIsNone(cli.nudge_line(NOW))
        b.caller = lambda: ("claude", "claude:personal")
        self.cache["claude:personal"]["at"] = NOW.timestamp() - 7 * 3600
        self.assertIsNone(cli.nudge_line(NOW))

    def test_the_command_never_fails(self):
        b.load_cache = lambda: 1 / 0
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.cmd_nudge()
            except SystemExit as e:
                self.assertIn(e.code, (0, None))
        self.assertEqual(out.getvalue(), "")


class OwnScarce(NudgeFixture, unittest.TestCase):
    """The caller's own week nearly used up: built-in subagents are off (haiku excepted), delegate takes everything."""
    HOOK = {"tool_name": "Agent", "tool_input": {"description": "review", "prompt": "review it"}}

    def setUp(self):
        super().setUp()
        self.saved_env = {v: os.environ.pop(v, None) for v in ("DELEGATE_ALLOW_SUBAGENTS", "CLAUDE_CODE_USE_VERTEX",
                                                               "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_FOUNDRY",
                                                               "CLAUDE_CODE_SUBAGENT_MODEL")}
        self.saved_resolve = cli.resolve_content
        cli.resolve_content = lambda asked: "open"
        self.spend(6.0)

    def tearDown(self):
        super().tearDown()
        cli.resolve_content = self.saved_resolve
        for v, value in self.saved_env.items():
            os.environ.pop(v, None)
            if value is not None:
                os.environ[v] = value

    def spend(self, left):
        stamp = NOW.timestamp()
        self.cache["claude:personal"] = {"at": stamp - 60, "pools": [
            {"name": "week", "left": left, "window": 7 * 86400, "reset": stamp + 38 * 3600, "model": None}]}

    def test_it_is_the_own_week_at_or_below_the_line_with_a_fresh_reading(self):
        self.assertIn("94% used", cli.own_scarce(NOW))
        self.spend(10.0)
        self.assertIsNotNone(cli.own_scarce(NOW), "at the line")
        self.spend(11.0)
        self.assertIsNone(cli.own_scarce(NOW))
        self.spend(6.0)
        self.cache["claude:personal"]["at"] = NOW.timestamp() - 7 * 3600
        self.assertIsNone(cli.own_scarce(NOW), "a reading that old says nothing about now")
        self.spend(6.0)
        b.caller = lambda: ("codex", None)
        self.assertIsNone(cli.own_scarce(NOW))

    def test_a_reset_in_the_past_an_other_persons_account_and_the_advice_tail(self):
        self.cache["claude:personal"]["pools"][0]["reset"] = NOW.timestamp() - 60
        self.assertIsNone(cli.own_scarce(NOW), "that week is over")
        self.spend(6.0)
        b.caller = lambda: ("claude", "claude:personal2")
        self.cache["claude:personal2"] = self.cache["claude:personal"]
        self.assertIsNone(cli.own_scarce(NOW), "not the owner's own account")
        b.caller = lambda: ("claude", "claude:personal")
        self.assertIsNone(cli.own_spare(NOW), "no built-in reviewer is suggested")
        for group in ("open",):
            tail = cli.no_target_advice(group, NOW)
            self.assertTrue(tail.endswith(".") or "Never" in tail, tail)
            self.assertIn("built-in subagents are off", tail)
            self.assertTrue(tail[0].isupper(), tail)

    def test_the_nudge_says_close_to_no_built_in_subagent_work_and_where_the_room_is(self):
        self.verdicts["claude:personal"] = ("ok", 1.2, "week")  # even a pool the pace rule calls fine
        line = cli.nudge_line(NOW)
        self.assertNotIn("\n", line)
        self.assertIn("NO built-in subagent", line)
        self.assertIn("94% used", line)
        self.assertIn("agy:personal", line.split("Room:")[1])
        self.assertIn("delegate run", line)

    def test_built_in_subagents_are_refused_except_haiku_while_delegate_has_room(self):
        for kw in ({}, {"model": "opus"}, {"subagent_type": "fork"}, {"subagent_type": "fork", "model": "haiku"}):
            got = cli.subagent_steer({**self.HOOK, "tool_input": {**self.HOOK["tool_input"], **kw}}, NOW)
            self.assertEqual(got[0], "deny", kw)
            self.assertIn("nearly spent", got[2])
            self.assertIn("delegate run --kind review --prompt-file F", got[2])
        got = cli.subagent_steer({**self.HOOK, "tool_input": {**self.HOOK["tool_input"], "model": "haiku"}}, NOW)
        self.assertNotEqual(got and got[0], "deny", "a haiku lookup is still allowed")
        os.environ["DELEGATE_ALLOW_SUBAGENTS"] = "1"
        self.assertIsNone(cli.subagent_steer(self.HOOK, NOW), "the owner can lift it")

    def test_with_no_room_anywhere_a_subagent_still_runs(self):
        for t in ("agy:personal", "codex:personal", "codex:work", "claude:work"):  # every account here, whatever its group
            self.verdicts[t] = ("blocked", None, "week empty")
        self.assertNotEqual(cli.subagent_steer(self.HOOK, NOW)[0], "deny")

    def test_no_message_sends_the_caller_to_its_own_nearly_spent_account(self):
        self.assertIn("94% used", cli.no_target("open", "x", NOW))
        self.assertNotIn("Use your built-in subagents", cli.no_target("open", "x", NOW))
        self.assertIn("defer the rest", cli.builtin_fallback(NOW))
        self.spend(40.0)
        self.assertIn("Use your built-in subagents", cli.no_target("open", "x", NOW))
        self.assertEqual(cli.builtin_fallback(NOW), "use your built-in subagents (the Agent tool)")


class SubagentSteer(NudgeFixture, unittest.TestCase):
    HOOK = {"tool_name": "Agent", "tool_input": {"description": "review", "prompt": "review it"}}

    def setUp(self):
        super().setUp()
        self.saved_env = {v: os.environ.pop(v, None) for v in ("DELEGATE_ALLOW_SUBAGENTS", "CLAUDE_CODE_USE_VERTEX",
                                                               "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_FOUNDRY",
                                                               "CLAUDE_CODE_SUBAGENT_MODEL")}
        self.saved_resolve, self.group = cli.resolve_content, "open"
        cli.resolve_content = lambda asked: self.group

    def tearDown(self):
        super().tearDown()
        cli.resolve_content = self.saved_resolve
        for v, value in self.saved_env.items():
            os.environ.pop(v, None)
            if value is not None:
                os.environ[v] = value

    def steer(self, **tool_input):
        return cli.subagent_steer({**self.HOOK, "tool_input": {**self.HOOK["tool_input"], **tool_input}}, NOW)

    def on_pace(self):
        self.verdicts["claude:personal"] = ("ok", 1.1, "week")

    def test_unnamed_built_ins_get_a_model_and_a_note_even_on_pace(self):
        self.on_pace()
        for kind, model in ((None, "sonnet"), ("general-purpose", "sonnet"), ("Explore", "haiku")):
            decision, new, note = self.steer(**({"subagent_type": kind} if kind else {}))
            self.assertEqual((decision, new["model"]), ("steer", model), kind)
            self.assertEqual(new["prompt"], "review it", "the rest of the input is kept")
            self.assertIn(f"runs on {model}", note)
            self.assertIn("model opus", note)
            self.assertNotIn("delegate run", note, "no delegate pointer while on pace")

    def test_plan_moves_to_sonnet_only_behind_pace(self):
        self.assertEqual(self.steer(subagent_type="Plan")[1]["model"], "sonnet")
        self.on_pace()
        self.assertIsNone(self.steer(subagent_type="Plan"), "on pace Plan keeps the main model")

    def test_a_named_model_is_always_kept(self):
        for model in ("opus", "sonnet", "claude-opus-5-5"):
            got = self.steer(model=model)
            self.assertEqual(got[0], "note", model)
            self.assertIsNone(got[1], "the input is not rewritten")
            self.assertIn("delegate run --kind review --prompt-file F", got[2])
        self.on_pace()
        self.assertIsNone(self.steer(model="opus"), "on pace: nothing to add")

    def test_a_fork_or_a_custom_agents_own_model_is_never_rewritten(self):
        for fork in ({"subagent_type": "fork"}, {"subagent_type": "fork", "model": "haiku"}):
            decision, new, note = self.steer(**fork)
            self.assertEqual((decision, new), ("note", None), "a fork keeps the parent's model whatever it names")
            self.assertIn("whole context", note)
        got = self.steer(subagent_type="my-reviewer")  # its definition's model is its author's choice
        self.assertEqual((got[0], got[1]), ("note", None))
        self.on_pace()
        self.assertIsNone(self.steer(subagent_type="my-reviewer"))
        self.assertIsNone(self.steer(subagent_type="fork"))

    def test_the_subagent_model_setting_is_kept_where_claude_code_applies_it(self):
        os.environ["CLAUDE_CODE_SUBAGENT_MODEL"] = "haiku"
        self.assertIsNone(self.steer(), "general-purpose follows the setting (haiku): not rewritten, no note")
        self.assertEqual(self.steer(subagent_type="Explore")[1]["model"], "haiku", "Explore ignores the setting")
        self.assertEqual(self.steer(subagent_type="Plan")[1]["model"], "sonnet", "so does Plan")
        self.verdicts["claude:personal"] = ("blocked", None, "week at 2%")
        self.assertIsNone(self.steer(), "it runs on haiku: never refused")
        self.assertEqual(self.steer(subagent_type="Plan")[0], "deny")

    def test_behind_pace_adds_the_delegate_pointer_only_with_room_somewhere(self):
        _, new, note = self.steer()
        self.assertIn("codex:work", note)
        self.assertIn("--write --in-place", note)
        for t in ("agy:personal", "codex:personal", "codex:work", "claude:work"):  # no account has room
            self.verdicts[t] = ("blocked", None, "week empty")
        _, new, note = self.steer()
        self.assertEqual(new["model"], "sonnet")
        self.assertNotIn("delegate run", note, "run --group auto would find nothing here")

    def test_refused_only_when_the_own_pool_is_spent_and_never_haiku(self):
        self.assertNotEqual(self.steer()[0], "deny", "behind pace is a steer, not a refusal")
        self.verdicts["claude:personal"] = ("blocked", None, "week at 2%, under the 5% floor")
        decision, new, why = self.steer(model="opus")
        self.assertEqual((decision, new), ("deny", None))
        self.assertIn("delegate run --kind review --prompt-file F", why)
        self.assertIn("DELEGATE_ALLOW_SUBAGENTS=1", why)
        self.assertIsNone(self.steer(model="haiku"), "a haiku subagent is never refused")
        self.assertEqual(self.steer(subagent_type="Explore")[1]["model"], "haiku")
        self.assertEqual(self.steer(subagent_type="fork", model="haiku")[0], "deny", "a fork runs on the spent model")
        for t in ("agy:personal", "codex:personal", "codex:work", "claude:work"):
            self.verdicts[t] = ("blocked", None, "week empty")
        self.assertNotEqual(self.steer()[0], "deny", "nowhere to send it: let it run")

    def test_nothing_for_overrides_other_accounts_other_tools_and_cloud_providers(self):
        self.assertIsNone(cli.subagent_steer({**self.HOOK, "tool_name": "Bash"}, NOW))
        self.assertIsNotNone(cli.subagent_steer({**self.HOOK, "tool_name": "Task"}, NOW))
        for var in ("DELEGATE_ALLOW_SUBAGENTS", "CLAUDE_CODE_USE_VERTEX"):
            os.environ[var] = "1"
            self.assertIsNone(self.steer(), var)
            del os.environ[var]
        os.environ["CLAUDE_CODE_USE_VERTEX"] = "0"  # shells that switch providers export 0 for the direct API
        self.assertIsNotNone(self.steer())
        del os.environ["CLAUDE_CODE_USE_VERTEX"]
        self.cache["claude:personal2"] = self.cache["claude:personal"]
        self.verdicts["claude:personal2"] = ("hold", 0.55, "week")
        b.caller = lambda: ("claude", "claude:personal2")
        self.assertIsNone(self.steer())
        b.caller = lambda: ("codex", "claude:personal")  # a codex shell that inherited CLAUDECODE=1
        self.assertIsNone(self.steer())

    def test_the_hook_prints_the_decision_or_nothing_and_never_fails(self):
        def hook(stdin):
            out = io.StringIO()
            with unittest.mock.patch("sys.stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as e:
                    cli.cmd_subagent_gate()
            self.assertIn(e.exception.code, (0, None))
            return out.getvalue()
        for c in self.cache.values():  # the command reads the clock: readings taken a minute ago
            c["at"] = time.time() - 60
        with unittest.mock.patch.object(cli, "nested", lambda: True):
            self.assertEqual(hook(json.dumps(self.HOOK)), "", "never inside a delegated run")
        with unittest.mock.patch.object(cli, "nested", lambda: False):
            got = json.loads(hook(json.dumps(self.HOOK)))["hookSpecificOutput"]
            self.assertEqual(got["hookEventName"], "PreToolUse")
            self.assertNotIn("permissionDecision", got, "never approves a call: the session's own rules still apply")
            self.assertEqual(got["updatedInput"]["model"], "sonnet")
            self.assertIn("delegate run", got["additionalContext"])
            named = {**self.HOOK, "tool_input": {**self.HOOK["tool_input"], "model": "Opus"}}
            got = json.loads(hook(json.dumps(named)))["hookSpecificOutput"]
            self.assertNotIn("updatedInput", got)
            self.assertNotIn("permissionDecision", got)
            self.verdicts["claude:personal"] = ("blocked", None, "week at 2%")
            got = json.loads(hook(json.dumps(named)))["hookSpecificOutput"]
            self.assertEqual(got["permissionDecision"], "deny")
            self.assertIn("delegate run", got["permissionDecisionReason"])
            self.assertEqual(hook("not json"), "")
            self.verdicts["claude:personal"] = ("ok", 1.1, "week")
            self.assertEqual(hook(json.dumps(named)), "")


class KindPick(unittest.TestCase):
    """claude:work's monthly quota: once spent it answers with Haiku only, so the kind decides who gets it."""
    tearDown, as_caller, readings = Pick.tearDown, Pick.as_caller, Pick.readings

    def setUp(self):
        Pick.setUp(self)
        b.machine_profile = lambda: "work"
        self.addCleanup(setattr, cli.mdl, "quota_spent", cli.mdl.quota_spent)
        self.spent = set()
        self.asked = []
        cli.mdl.quota_spent = lambda t, now=None, tier="balanced": self.asked.append(tier) or t in self.spent
        self.readings([row("claude:work", r=1.0), row("codex:work", r=1.4), row("agy:personal", r=1.0),
                       row("codex:personal", r=1.0)])

    def pick(self, kind):
        return cli.pick_for_run("open", 0, NOW, False, False, kind=kind)

    def test_before_the_quota_is_spent_the_kind_changes_nothing(self):
        for kind in ("lookup", "review", "audit"):
            self.assertEqual(self.pick(kind)[0], ["codex:work"], kind)

    def test_a_lookup_goes_to_the_haiku_only_account_first(self):
        self.spent = {"claude:work"}
        self.assertEqual(self.pick("lookup")[0], ["claude:work"])

    def test_a_review_goes_to_it_only_when_nothing_else_has_room(self):
        self.spent = {"claude:work"}
        self.assertEqual(self.pick("review")[0], ["codex:work"])
        self.readings([row("claude:work", r=1.0)])
        self.assertEqual(self.pick("review")[0], ["claude:work"])

    def test_an_audit_never_goes_to_it_while_a_better_model_exists(self):
        self.spent = {"claude:work"}
        got, notes = self.pick("audit")
        self.assertEqual(set(self.asked), {"top"}, "an audit asks whether the top model is refused")
        self.assertEqual(got, ["codex:work"])
        self.assertTrue(any("claude:work" in n and "quota" in n for n in notes), notes)
        self.readings([row("claude:work", r=1.0)])
        self.assertEqual(self.pick("audit")[0], [], "no better model anywhere: nothing, not a cheap audit")

    def test_a_held_account_does_not_jump_the_queue_for_a_lookup(self):
        self.spent = {"claude:work"}
        self.readings([row("claude:work", "hold", r=0.2, why="behind pace"), row("codex:work", r=1.4),
                       row("agy:personal", r=1.0)])
        self.assertNotEqual(self.pick("lookup")[0][:1], ["claude:work"])

    def test_a_surging_account_cannot_bring_it_back_ahead_of_the_others_for_a_review(self):
        self.spent = {"claude:work"}
        self.readings([row("claude:work", "surge", r=9), row("codex:work", r=1.4), row("agy:personal", r=1.0)])
        self.assertEqual(self.pick("review")[0], ["codex:work"])

    def test_a_named_account_whose_quota_is_spent_is_refused_for_an_audit(self):
        self.spent = {"claude:work"}
        saved = cli.b.available
        cli.b.available = lambda t: True
        self.addCleanup(setattr, cli.b, "available", saved)
        lock = unittest.mock.patch.object(cli, "take_pool_lock", io.StringIO)
        lock.start()
        self.addCleanup(lock.stop)
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()) as err:
            cli.cmd_run(argparse.Namespace(kind="audit", effort=None, group="open", content=None, target=["claude:work"], diverse=None,
                                           write=False, in_place=False, chain=False, prompt="x", prompt_file=None))
        self.assertEqual(e.exception.code, 3)
        self.assertIn("an audit needs a better one", err.getvalue())
        self.assertIn("top", self.asked)

    def run_single(self, picks, instead, verdict="ok"):
        """A picked single run (no --target): -> (targets it would start on, exit code). Stops before anything starts."""
        class Stop(Exception):
            pass
        seen, calls = [], []

        def pick_for_run(group, n, now, ex, write, effort=None, skip=(), kind=None):
            calls.append(set(skip))
            return (picks[len(calls) - 1], []) if len(calls) <= len(picks) else ([], [])

        def held(t, now):
            seen.append(t)
            return False

        def stop():
            raise Stop
        with unittest.mock.patch.object(cli, "pick_for_run", pick_for_run), \
                unittest.mock.patch.object(b, "rows", lambda ts, now, **k: [{"target": t, "verdict": verdict} for t in ts]), \
                unittest.mock.patch.object(cli, "own_instead", lambda t, *a: instead if t in cli.METERED_TARGETS else None), \
                unittest.mock.patch.object(cli, "budget_held", held), unittest.mock.patch.object(cli, "sweep", stop), \
                unittest.mock.patch.object(cli, "box_usable", lambda: True), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.stderr = err
            try:
                cli.cmd_run(argparse.Namespace(kind="review", effort=None, group="open", content=None, target=None, diverse=None,
                                               write=False, in_place=False, chain=False, prompt="x", prompt_file=None))
            except Stop:
                return seen, 0, calls
            except SystemExit as e:
                return seen, e.code, calls

    def test_a_steered_away_org_billed_pick_gives_way_to_an_account_with_room(self):
        seen, code, calls = self.run_single([["codex:work"], ["agy:personal"]], "not started: use the Agent tool. Use the Agent tool")
        self.assertEqual((code, seen), (0, ["agy:personal"]))
        self.assertTrue(set(cli.METERED_TARGETS) <= calls[1], "the second pick leaves every org-billed account out")

    def test_a_steered_away_pick_does_not_fall_to_an_account_that_is_behind_pace(self):
        seen, code, _ = self.run_single([["codex:work"], ["agy:personal"]], "not started: x. Use the Agent tool", verdict="hold")
        self.assertEqual((code, seen), (3, []))

    def test_a_steered_away_pick_with_nothing_else_still_says_use_built_in_subagents(self):
        seen, code, calls = self.run_single([["codex:work"]], "not started: use the Agent tool. Use the Agent tool")
        self.assertEqual((code, seen), (3, []))
        self.assertIn("Use the Agent tool", self.stderr.getvalue())

    def test_an_audit_with_nothing_else_says_why(self):
        self.spent = {"claude:work"}
        self.readings([row("claude:work", r=1.0)])
        got, notes = self.pick("audit")
        self.assertEqual(got, [])
        self.assertTrue(any(n.startswith("skipped claude:work") for n in notes), notes)


class Spill(unittest.TestCase):
    """--spill: a named other-person account that will not start a run gives it to another one with room."""
    MARGIN = ("FAIL claude:personal2: not started: the 5h window has room for 5 min above the owner's margin "
              "(runs already going may still spend 0% of it), a run needs 6")

    def setUp(self):
        self.ran, self.picks = [], []
        saved = cli.run_one, cli.pick_for_run
        self.addCleanup(lambda: (setattr(cli, "run_one", saved[0]), setattr(cli, "pick_for_run", saved[1])))
        self.results = {"claude:personal2": {"target": "claude:personal2", "ok": False, "line": self.MARGIN, "secs": 0},
                        "codex:personal2": {"target": "codex:personal2", "ok": True, "line": "x.md 5B VERDICT: ok", "secs": 1}}
        cli.run_one = lambda rundir, i, t, pf, plan: self.ran.append((t, plan["lapse_only"])) or dict(self.results[t])
        cli.pick_for_run = lambda *a, **k: self.picks.append((a, k)) or (self.next, [])
        self.next = ["codex:personal2"]
        self.plan = {"group": "open", "effort": None, "keep_model": True, "lapse_only": True,
                     "spill": {"exclude_agy": False}}

    def test_a_margin_refusal_moves_to_another_persons_account_without_the_lapse_rule(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(cli, "RUNS", f"{d}/runs"):
            res = cli.run_retrying(d, 1, "claude:personal2", self.plan)
        self.assertTrue(res["ok"])
        self.assertEqual((res["target"], res["after"]), ("codex:personal2", "claude:personal2 not started"))
        self.assertEqual(self.ran, [("claude:personal2", True), ("codex:personal2", False)])
        skip = self.picks[0][1]["skip"]
        self.assertIn("claude:personal2", skip)
        self.assertTrue({"claude:personal", "claude:work", "codex:personal", "agy:personal"} <= skip)  # never the caller's own
        self.assertNotIn("codex:personal2", skip)

    def test_without_spill_or_with_nothing_to_spill_to_the_refusal_stands(self):
        del self.plan["spill"]
        self.assertFalse(cli.run_retrying("/r", 1, "claude:personal2", self.plan)["ok"])
        self.assertEqual(self.picks, [])
        self.plan["spill"] = {"exclude_agy": False}
        self.next = []
        res = cli.run_retrying("/r", 1, "claude:personal2", self.plan)
        self.assertFalse(res["ok"])
        self.assertIn("a run needs 6", res["line"])  # a waiting loop still matches its text

    def test_spill_pick_names_the_first_account_with_room_and_none_otherwise(self):
        now = datetime.now(timezone.utc)
        self.assertEqual(cli.spill_pick("personal", now, False, None, "audit", {"claude:personal2": "x"}), "codex:personal2")
        self.assertIn("claude:personal2", self.picks[0][1]["skip"])
        self.next = []
        self.assertIsNone(cli.spill_pick("open", now, False, None, "audit", {}))

    def test_spill_needs_named_other_person_accounts_and_no_write(self):
        run = lambda *x: subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), "run", "--group", "work",
                                         "--kind", "audit", "--spill", "--prompt", "x", *x], capture_output=True, text=True,
                                        cwd=tempfile.gettempdir())
        for extra in ((), ("--target", "codex:work"), ("--target", "claude:personal2", "--in-place", "--write")):
            p = run(*extra)
            self.assertEqual(p.returncode, 2, (extra, p.stderr))
            self.assertTrue("--spill needs" in p.stderr or "--write" in p.stderr, p.stderr)


class Kinds(unittest.TestCase):
    def run_cli(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "DELEGATE_DEPTH"}
        with tempfile.TemporaryDirectory() as home:  # the real runs directory may also contain the test's cwd
            return subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), *args],
                                  capture_output=True, text=True, env={**env, "HOME": home}, cwd=home)

    def test_a_prompt_file_that_cannot_be_read_is_an_error_not_a_traceback(self):
        p = self.run_cli("run", "--group", "personal", "--kind", "review", "--prompt-file", f"{tempfile.gettempdir()}/no-such-prompt-file.md")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("cannot read --prompt-file", p.stderr)

    def test_lapse_only_needs_a_shared_account_named(self):
        for extra in ((), ("--target", "codex:personal")):
            p = self.run_cli("run", "--group", "personal", "--kind", "audit", "--lapse-only", "--prompt", "x", *extra)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertIn("--lapse-only needs --target naming only shared accounts", p.stderr)

    def test_lapse_only_with_a_mistyped_target_says_unknown_target(self):
        p = self.run_cli("run", "--group", "personal", "--kind", "audit", "--lapse-only", "--target", "claude:persnal2",
                         "--prompt", "x")
        self.assertIn("unknown target claude:persnal2", p.stderr)

    def test_a_run_needs_a_kind_and_the_error_says_what_each_is_for(self):
        p = self.run_cli("run", "--group", "personal", "--prompt", "x")
        self.assertEqual(p.returncode, 2)
        for word in ("--kind", "lookup", "review", "audit", "security review"):
            self.assertIn(word, p.stderr)
        self.assertIn("2", str(p.returncode))
        p = self.run_cli("run", "--group", "personal", "--kind", "chat", "--prompt", "x")
        self.assertEqual(p.returncode, 2)

    def test_the_kind_sets_the_tier_and_effort_and_an_override_wins(self):
        for kind, tier, effort in (("lookup", "cheap", "low"), ("review", "balanced", "medium"), ("audit", "top", "high")):
            self.assertEqual(cli.KINDS[kind][:2], (tier, effort))
        self.assertEqual(cli.kind_settings("audit", None), ("top", "high"))
        self.assertEqual(cli.kind_settings("audit", "low"), ("top", "low"), "the flag wins")
        self.assertEqual(cli.kind_settings("lookup", None), ("cheap", "low"), "the caller's environment does not")
        self.assertNotIn("--effort", subprocess.run(
            [sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), "--help"], capture_output=True, text=True).stdout)

    def test_models_prints_each_kind_on_each_target(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.run_cli = lambda *args: subprocess.run(  # no real CLI lists or cache: a bare home
            [sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), *args], capture_output=True, text=True,
            cwd=tempfile.gettempdir(), env={"HOME": home, "PATH": "/usr/bin:/bin"})
        p = self.run_cli("models", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["kinds"]["audit"], {"tier": "top", "effort": "high"})
        self.assertTrue(data["targets"], "some target is listed")
        for target, row_ in data["targets"].items():
            self.assertEqual(sorted(row_), ["audit", "lookup", "review"], target)
        text = self.run_cli("models").stdout
        self.assertIn("lookup", text)
        self.assertIn("Target", text)


class ModelMix(Pick):
    def test_single_runs_drain_accounts_toward_even_pace(self):
        # Pace here: percent left over the share of the period still to come. Each run spends 2 points of the account
        # it lands on; picks always take the best-paced account, so the paces converge.
        left = {"agy:personal": 60.0, "codex:personal": 40.0}
        share = {"agy:personal": 50.0, "codex:personal": 50.0}
        picks = []
        for _ in range(30):
            rs = [row(t, r=left[t] / share[t]) for t in left]
            self.readings(sorted(rs, key=lambda x: -x["r"]))  # b.rows returns best first (budget.order)
            (got,), _ = cli.pick("open", 0, NOW)
            picks.append(got)
            left[got] -= 2
        self.assertEqual(picks[:5], ["agy:personal"] * 5, "the account with more spare goes first")
        self.assertLessEqual(abs(left["agy:personal"] - left["codex:personal"]), 2, "then they drain evenly")
        self.assertIn("codex:personal", picks[-10:])


class OwnSpare(NudgeFixture, unittest.TestCase):
    def test_session_start_says_when_the_own_week_will_lapse(self):
        self.addCleanup(setattr, b, "surge", b.surge)
        b.surge = lambda pools, now, k, was=None: None
        self.assertIsNone(cli.own_lapse_line(NOW))
        b.surge = lambda pools, now, k, was=None: "week 70% left, 20h to reset"
        for verdict in ("hold", "blocked"):  # a nearly used 5h window: the other nudge line says to go elsewhere
            self.verdicts["claude:personal"] = (verdict, None, "5h")
            self.assertIsNone(cli.own_lapse_line(NOW), verdict)
        self.verdicts["claude:personal"] = ("ok", 1.5, "week")
        b.caller = lambda: ("claude", "claude:personal2")
        self.cache["claude:personal2"] = dict(self.cache["claude:personal"])
        self.verdicts["claude:personal2"] = ("ok", 1.5, "week")
        self.assertIsNone(cli.own_lapse_line(NOW), "another person's account is never rushed")
        b.caller = lambda: ("claude", "claude:personal")
        line = cli.own_lapse_line(NOW)
        self.assertNotIn("\n", line)
        self.assertIn("built-in subagents", line)
        self.assertIn("Never invent work", line)
        self.cache["claude:personal"]["at"] = NOW.timestamp() - 7 * 3600
        self.assertIsNone(cli.own_lapse_line(NOW), "stale reading")
        b.caller = lambda: ("codex", None)
        self.assertIsNone(cli.own_lapse_line(NOW), "not a known Claude account")

    def test_a_voided_reading_never_offers_a_reviewer(self):
        self.verdicts["claude:personal"] = ("ok", 1.5, "week")
        self.cache["claude:personal"]["invalid"] = True
        self.assertIsNone(cli.own_spare(NOW, "open"))
        self.cache["claude:personal"]["pools"][0]["left"] = 1
        self.assertIsNotNone(cli.own_scarce(NOW), "the low-week limit still applies")

    def test_a_panel_gets_one_line_when_the_own_pool_has_spare(self):
        self.assertIsNone(cli.own_spare(NOW), "behind pace: nothing")
        self.verdicts["claude:personal"] = ("ok", 1.1, "week")
        self.assertIsNone(cli.own_spare(NOW), "on pace: nothing")
        self.verdicts["claude:personal"] = ("ok", 1.5, "week")
        note = cli.own_spare(NOW)
        self.assertIn("pace 1.50", note)
        self.assertIn("built-in subagent reviewer on the other Claude model", note)
        b.caller = lambda: ("codex", "claude:personal")
        self.assertIsNone(cli.own_spare(NOW), "not a Claude caller")
        b.caller = lambda: ("claude", "claude:personal")
        self.cache["claude:personal"]["at"] = NOW.timestamp() - 7 * 3600
        self.assertIsNone(cli.own_spare(NOW), "stale reading")

class Scheduled(unittest.TestCase):
    """DELEGATE_SCHEDULED=1 (a timer started this): another person's account is never read, picked or started."""
    OTHERS = {t for t in b.TARGETS if b.TARGETS[t].other}

    def setUp(self):
        self.asked = []
        self.rows = [row("codex:personal", r=1.0), row("claude:personal2", "surge", 9, "surge"),
                     row("codex:personal2", "surge", 8, "surge"), row("agy:personal2", r=7)]

        def read(ts, now, *a, **k):
            self.asked.extend(ts)
            self.asked.extend(k.get("probe_shared") or ())
            return [dict(r) for r in self.rows if r["target"] in ts]
        for obj, name, val in ((sys, "platform", "linux"), (b, "rows", read), (b, "caller", lambda: ("other", None)),
                               (b, "unmade", lambda t: False), (b, "load_cache", lambda: {}),
                               (b, "spare_possible", lambda t, *a: b.TARGETS[t].shared and b.available(t)),
                               (cli, "shared_ok", lambda *a, **k: (True, "shared: fine")),
                               (cli, "slot_held", lambda t, k=0: False), (cli, "leases_active", lambda t, now=None: []),
                               (cli.mdl, "quota_spent", lambda *a, **k: False)):
            patch = unittest.mock.patch.object(obj, name, val)
            patch.start()
            self.addCleanup(patch.stop)
        env = unittest.mock.patch.dict(os.environ, {"DELEGATE_SCHEDULED": "1"})
        env.start()
        self.addCleanup(env.stop)

    def test_the_fixture_would_use_another_persons_account_without_the_mark(self):
        del os.environ["DELEGATE_SCHEDULED"]
        got, _ = cli.pick_for_run("open", 3, NOW, False, False, kind="review")
        self.assertTrue(self.OTHERS & set(got), got)

    def test_run_never_reads_or_picks_one(self):
        got, _ = cli.pick_for_run("open", 3, NOW, False, False, kind="review")
        self.assertEqual(set(got), {"codex:personal"})
        self.assertEqual(cli.pick_for_run("open", 0, NOW, False, False, False, kind="review")[0], ["codex:personal"])
        self.assertIsNone(cli.spill_pick("open", NOW, False, None, "review", {}))
        self.assertFalse(self.OTHERS & set(self.asked), self.asked)

    def test_pick_leaves_them_out_without_own_only(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_pick(["--content", "open", "--kind", "review", "--json", "--probe-shared"])
        got = json.loads(out.getvalue())
        self.assertFalse(self.OTHERS & {a["target"] for a in got["accounts"]}, got["accounts"])
        self.assertNotIn(got.get("target"), self.OTHERS)
        self.assertFalse(self.OTHERS & set(self.asked), self.asked)

    def test_naming_one_is_refused_before_anything_is_read(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        env = {"HOME": home, "PATH": "/usr/bin:/bin", "DELEGATE_SCHEDULED": "1"}
        for target, extra in (("claude:personal2", ()), ("codex:personal2", ("--lapse-only",)),
                              ("agy:personal2", ()), ("claude:personal2", ("--spill",))):
            p = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), "run", "--kind", "review",
                                "--content", "open", "--target", target, "--prompt", "x", *extra],
                               capture_output=True, text=True, cwd=home, env=env)
            self.assertEqual(p.returncode, 1, (target, extra, p.stderr))
            self.assertIn("a scheduled run never uses one", p.stderr)

    def test_the_launcher_refuses_one_too(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        prompt = os.path.join(home, "p.md")
        with open(prompt, "w") as f:
            f.write("x")
        env = {"HOME": home, "PATH": "/usr/bin:/bin", "TMPDIR": home, "DELEGATE_SCHEDULED": "1", "DELEGATE_SHARED_OK": "1"}
        for target in ("claude:personal2", "codex:personal2", "agy:personal2"):
            p = subprocess.run(["bash", os.path.join(SCRIPTS, "delegate.sh"), target, prompt],
                               capture_output=True, text=True, cwd=home, env=env, stdin=subprocess.DEVNULL, timeout=60)
            self.assertEqual(p.returncode, 2, (target, p.stderr))
            self.assertIn("a scheduled run never uses one", p.stderr)


class Leases(unittest.TestCase):
    """`delegate lease`: a slot hold for a session a scheduler starts itself."""

    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        for name, val in (("LEASES", os.path.join(d, "leases.json")), ("RUNS", os.path.join(d, "runs")),  # not the real pick lock
                          ("slot_held", lambda t, k=0: False),
                          ("shared_ok", lambda t, now, *a, **k: (False, "shared: owner active"))):
            patcher = unittest.mock.patch.object(cli, name, val)
            patcher.start()
            self.addCleanup(patcher.stop)
        for t in ("claude:personal2",):
            patcher = unittest.mock.patch.object(b, "available", return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def lease(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.cmd_lease(list(args))
        return code, out.getvalue().strip()

    def test_a_lease_holds_a_slot_until_released_or_its_ttl_runs_out(self):
        t = "claude:personal2"
        code, lid = self.lease("acquire", t, "--ttl", "30")
        self.assertEqual(code, 0)
        self.assertEqual(cli.held_slots(t), 1)
        self.assertEqual(self.lease("acquire", t, "--ttl", "30")[0], 1, "one slot: the second is refused")
        self.assertEqual(self.lease("release", t, lid)[0], 0)
        self.assertEqual(cli.held_slots(t), 0)
        self.lease("acquire", t, "--ttl", "1")
        self.assertEqual(len(cli.leases_active(t, time.time() + 30)), 1)
        self.assertEqual(cli.held_slots(t), 1)
        self.assertEqual(len(cli.leases_active(t, time.time() + 120)), 0, "lapsed on its own")
        self.assertGreater(cli.committed_burn(t, None, time.time()), 0, "its time counts against the window")

    def test_two_pools_of_one_login_share_the_one_slot(self):
        a, c = "agy:personal2", "agy-claude:personal2"
        with unittest.mock.patch.object(b, "available", return_value=True):
            code, lid = self.lease("acquire", c, "--ttl", "30")
            self.assertEqual(code, 0)
            self.assertEqual([cli.held_slots(a), cli.held_slots(c)], [1, 1])
            self.assertEqual(self.lease("acquire", a, "--ttl", "30")[0], 1)
            self.assertEqual(len(self.lease("list")[1].splitlines()), 1)
            self.assertEqual(self.lease("release", a, lid)[0], 0)
        self.assertEqual(cli.held_slots(c), 0)
        self.assertEqual(cli.slot_file(c, 0), cli.slot_file(a, 0))
        self.assertNotEqual(cli.slot_file("agy:personal", 0), cli.slot_file(a, 0))

    def test_a_retry_holds_both_names_of_a_shared_login_until_release(self):
        first, retry, alias = "claude:personal2", "agy:personal2", "agy-claude:personal2"
        started = time.time() - cli.PENDING_MAX - 60
        d = f"{cli.RUNS}/{datetime.fromtimestamp(started, timezone.utc):%Y%m%dT%H%M%S}-aaaaaa"
        os.makedirs(d)
        plan = {"targets": [first], "started": started, "pid": os.getpid(),
                "group": "open", "keep_model": False, "repick": {"exclude_agy": False}}
        cli.write_json(f"{d}/plan.json", plan)
        os.utime(f"{d}/plan.json", (plan["started"], plan["started"]))

        def run(rundir, i, target, prompt, plan):
            if target == first:
                open(f"{d}/1.slot", "w").close()
                return {"target": first, "ok": False, "line": f"FAIL {first}: busy with another delegated run"}
            for t in (retry, alias):
                self.assertEqual(self.lease("acquire", t, "--ttl", "5")[0], 1)
            with open(f"{d}/attempt-1.json") as f:
                self.assertEqual(cli.pending(alias), [json.load(f)["started"]])
            self.assertEqual(cli.holding(first), 0)
            with unittest.mock.patch.object(cli, "slot_held", lambda t, k=0: k == 0):
                open(f"{d}/1.slot", "w").close()
                self.assertEqual(cli.holding(alias), 1)
            self.assertEqual(cli.holding(retry), 0)
            return {"target": retry, "ok": True}

        with unittest.mock.patch.object(cli, "alive", return_value=True), \
                unittest.mock.patch.object(cli, "pick_for_run", return_value=([retry], [])), \
                unittest.mock.patch.object(cli, "own_instead", return_value=None), \
                unittest.mock.patch.object(cli, "run_one", run):
            self.assertTrue(cli.run_retrying(d, 1, first, plan)["ok"])

    def test_a_run_that_takes_its_slot_after_the_check_wins_and_the_lease_gives_way(self):
        t = "claude:personal2"
        with unittest.mock.patch.object(cli, "held_slots", return_value=0), \
                unittest.mock.patch.object(cli, "slot_held", side_effect=lambda tt, k=0: k == 0):
            self.assertEqual(self.lease("acquire", t, "--ttl", "10")[0], 1)
        self.assertEqual(cli.leases_active(t), [], "the refused lease is not left behind")

    def test_a_lease_waits_for_a_run_that_is_choosing_and_is_refused_when_the_choice_never_ends(self):
        import threading
        t = "claude:personal2"
        choosing = cli.take_pool_lock()  # a `run` between its choice and its plan.json
        done, got = threading.Event(), []
        thread = threading.Thread(target=lambda: (got.append(self.lease("acquire", t, "--ttl", "5")), done.set()))
        thread.start()
        self.assertFalse(done.wait(0.4), "the lease must not count the account before that run has announced itself")
        self.assertEqual(cli.leases_active(t), [])
        choosing.close()
        thread.join(5)
        self.assertEqual(got[0][0], 0)
        self.assertEqual(len(cli.leases_active(t)), 1)
        with unittest.mock.patch.object(cli, "take_pool_lock", return_value=None):
            self.assertEqual(self.lease("acquire", t, "--ttl", "5")[0], 1, "no lock: busy, never a lease taken blind")
        self.assertEqual(len(cli.leases_active(t)), 1)

    def test_a_read_of_the_leases_waits_for_a_lease_being_taken(self):
        t = "claude:personal2"
        done = threading.Event()
        lock = open(cli.LEASES + ".lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX)  # a lease's check and write are under this lock
        thread = threading.Thread(target=lambda: (cli.leases_active(t), done.set()))
        thread.start()
        self.assertFalse(done.wait(0.3), "a run's recheck must not read around a lease being taken")
        lock.close()
        thread.join(5)
        self.assertTrue(done.is_set())

    def test_a_damaged_lease_file_and_unknown_ids_are_harmless(self):
        t = "claude:personal2"
        for text in ('[1, 2]', '{"claude:personal2": [{"id": "x", "until": "soon"}, 5]}', "{not json"):
            with open(cli.LEASES, "w") as f:
                f.write(text)
            self.assertEqual(cli.leases_active(t), [])
            self.assertEqual(self.lease("acquire", t, "--ttl", "5")[0], 0, text)
            self.lease("release", t)
        self.assertEqual(self.lease("release", t, "nope")[0], 1)

    def test_a_lease_is_for_another_persons_account_and_a_sane_ttl(self):
        with self.assertRaises(SystemExit):
            self.lease("acquire", "claude:personal", "--ttl", "10")
        with self.assertRaises(SystemExit):
            self.lease("acquire", "claude:personal2", "--ttl", "9999")


class Advice(unittest.TestCase):
    """`delegate advice`: runs to start now and how urgent burn-down is, per account (read-only)."""

    def setUp(self):
        assume_linux(self)
        for name, val in (("slot_held", lambda t, k=0: False), ("leases_active", lambda t, now=None: [])):
            patch = unittest.mock.patch.object(cli, name, val)  # not this machine's real slots and leases: a live run holding
            patch.start()  # agy:personal2 made the "gets a run" case fail
            self.addCleanup(patch.stop)

    def week_row(self, target, verdict, used, days_left, why=""):
        pools = [b.Pool("week", 100 - used, b.WEEK, NOW + timedelta(days=days_left))]
        return {**row(target, verdict, 1.5, why), "pools": pools}

    def test_an_under_used_week_late_in_the_week_is_urgent_and_a_surge_takes_several_runs(self):
        a = cli.account_advice(self.week_row("codex:personal", "surge", 20, 2, "surge"), NOW)
        self.assertEqual(a["runs_now"], cli.ADVICE_SURGE_RUNS)
        self.assertGreater(a["urgency"], 0.6)
        self.assertEqual((a["prefer_kind"], a["long_prompts"]), ("audit", True))

    def test_another_persons_agy_week_nobody_has_started_gets_a_run_but_not_a_started_or_own_one(self):
        def agy(target, verdict, left, days, name="Gemini week"):
            return {**row(target, verdict, 1.0, ""), "pools": [b.Pool(name, left, b.WEEK, NOW + timedelta(days=days))]}
        a = cli.account_advice(agy("agy:personal2", "ok", 100, 7), NOW)
        self.assertEqual(a["runs_now"], 1)
        self.assertGreater(a["urgency"], 0)
        self.assertEqual(cli.account_advice(agy("agy:personal2", "ok", 95, 6.9), NOW)["runs_now"], 0)  # started, on plan
        self.assertEqual(cli.account_advice(agy("agy:personal", "ok", 100, 7), NOW)["runs_now"], 0)  # its own
        self.assertEqual(cli.account_advice(agy("agy:personal2", "blocked", 100, 7), NOW)["runs_now"], 0)
        mixed = {**row("agy:personal2", "ok", 1.0, ""), "pools": [  # its Gemini week is started: an idle Claude/GPT week is not its own
            b.Pool("Gemini week", 95, b.WEEK, NOW + timedelta(days=6.9)), b.Pool("Claude/GPT week", 100, b.WEEK, NOW + timedelta(days=7))]}
        self.assertEqual(cli.account_advice(mixed, NOW)["runs_now"], 0)

    def test_an_account_on_plan_or_held_gets_no_runs_and_no_urgency(self):
        line = b.total_line(5 / 7)
        a = cli.account_advice(self.week_row("codex:personal", "ok", line, 2), NOW)
        self.assertEqual((a["runs_now"], a["urgency"]), (0, 0.0))
        self.assertEqual(cli.account_advice(self.week_row("agy:personal", "hold", 5, 2), NOW)["runs_now"], 0)

    def test_a_recorded_weekly_figure_that_shows_under_use_gets_a_run(self):
        a = cli.account_advice({**row("codex:work", "ok", 2.0, "week's allowance 40% used"), "pools": "no usage source"}, NOW)
        self.assertEqual(a["runs_now"], 1)
        self.assertGreater(a["urgency"], 0)

    def pick_json(self, rows, targets, *args, group="open", asked=None):
        out = io.StringIO()

        def read(ts, now, **k):
            if asked is not None:
                asked.append(k.get("probe_shared"))
            return [r for r in rows if r["target"] in ts]
        with unittest.mock.patch.object(cli, "resolve_content", return_value=group), \
                unittest.mock.patch.object(b, "here", side_effect=lambda ts: list(ts)), \
                unittest.mock.patch.object(cli, "slot_held", lambda t, k=0: False), \
                unittest.mock.patch.object(cli, "leases_active", lambda t: []), \
                unittest.mock.patch.object(b, "group_targets", return_value=targets), \
                unittest.mock.patch.object(b, "rows", side_effect=read), contextlib.redirect_stdout(out):
            cli.cmd_pick(["--content", group, "--kind", "review", "--json", *args])
        return json.loads(out.getvalue())

    # The schema delegate-cron and other schedulers read (docs: references/accounts.md, "JSON for schedulers"):
    # keys may be added, never renamed or dropped.
    PICK_RUN = {"action", "group", "kind", "target", "pair", "urgency", "long_prompts", "prefer_kind", "runs_now",
                "reason", "tier", "room_min", "read_age_s", "click", "content", "note", "accounts"}
    PICK_SKIP = {"action", "group", "kind", "reason", "next_reset", "click", "content", "note", "accounts"}
    ADVICE_ACCOUNT = {"target", "verdict", "pace", "room_min", "pace_with_resets", "reset_extra_pct", "clicks", "pair",
                      "reason", "runs_now", "urgency", "next_reset", "long_prompts", "prefer_kind", "week_days_left",
                      "read_age_s"}

    def test_pick_caps_audits_by_slots_and_window(self):
        t = "codex:personal"
        r = self.week_row(t, "surge", 20, 2)
        with unittest.mock.patch.object(cli, "audits_in_flight", return_value=[time.time()]):
            self.assertEqual(self.pick_json([r], [t], "--kind", "audit")["action"], "skip")
        with unittest.mock.patch.object(cli, "audits_in_flight", return_value=[]):
            self.assertEqual(self.pick_json([r], [t], "--kind", "audit", "--in-flight", f"{t}=1")["action"], "skip")
        with unittest.mock.patch.object(cli, "AUDIT_SLOTS", 3):
            for left, runs in ((19, 0), (39, 1), (45, 2)):
                pools = r["pools"] + [b.Pool("5h", left, b.H5, datetime.now(timezone.utc) + timedelta(hours=2))]
                got = self.pick_json([{**r, "pools": pools}], [t], "--kind", "audit")
                self.assertEqual(got["accounts"][0]["runs_now"], runs)

    def test_pick_json_keeps_the_keys_a_scheduler_reads(self):
        rows = [self.week_row("codex:personal", "surge", 20, 2)]
        run = self.pick_json(rows, b.group_targets("personal"), group="personal")
        self.assertEqual(run["action"], "run")
        self.assertLessEqual(self.PICK_RUN, set(run))
        skip = self.pick_json([], b.group_targets("personal"), group="personal")
        self.assertEqual(skip["action"], "skip")
        self.assertLessEqual(self.PICK_SKIP, set(skip))
        self.assertLessEqual(self.ADVICE_ACCOUNT | {"tier", "in_flight"}, set(run["accounts"][0]))

    def test_advice_account_keeps_the_keys_a_scheduler_reads(self):
        a = cli.account_advice(self.week_row("codex:personal", "surge", 20, 2, "surge"), NOW)
        self.assertLessEqual(self.ADVICE_ACCOUNT, set(a))

    def test_advice_json_keeps_its_envelope(self):
        out = io.StringIO()
        with unittest.mock.patch.object(cli, "resolve_content", return_value="personal"), \
                unittest.mock.patch.object(b, "here", return_value=["codex:personal"]), \
                unittest.mock.patch.object(cli, "slot_held", lambda t, k=0: False), \
                unittest.mock.patch.object(cli, "leases_active", lambda t: []), \
                unittest.mock.patch.object(b, "rows", return_value=[self.week_row("codex:personal", "surge", 20, 2)]), \
                contextlib.redirect_stdout(out):
            cli.cmd_advice(["--content", "personal", "--json"])
        got = json.loads(out.getvalue())
        self.assertLessEqual({"now", "accounts", "resets", "anchor"}, set(got))
        self.assertLessEqual(self.ADVICE_ACCOUNT, set(got["accounts"][0]))

    def test_pick_and_run_usage_names_what_delegate_cron_matches_on(self):
        """delegate-cron matches these words in the usage text, which `pick` and `run` print to stderr with exit 2
        for --help and for a bad flag."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("DELEGATE_")}  # also run inside a delegate run
        for sub in ("pick", "run"):
            for args in ((sub, "--help"), (sub, "--kind", "review", "--bogus")):
                p = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), *args],
                                   capture_output=True, text=True, cwd="/", env=env)  # not a run directory
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn(f"usage: delegate {sub}", p.stderr)
                self.assertIn("--content", p.stderr)
                self.assertIn("DELEGATE_SCHEDULED=1: a scheduled call; never uses another person's account\n", p.stderr)

    def test_pick_with_content_never_names_an_account_the_class_forbids(self):
        rows = [self.week_row("codex:personal", "surge", 20, 2), self.week_row("codex:work", "surge", 20, 2)]
        got = self.pick_json(rows, b.group_targets("personal"), group="personal")
        self.assertEqual((got["target"], got["content"]), ("codex:personal", "personal"))
        self.assertEqual(self.pick_json(rows[1:], b.group_targets("personal"), group="personal")["action"], "skip",
                         "only a work account has room: personal content waits")
        self.assertEqual(self.pick_json(rows, b.group_targets("internal"), group="internal")["target"], "codex:work")
        self.assertEqual(self.pick_json(rows[:1], b.group_targets("internal"), group="internal")["action"], "skip")

    def test_pick_with_web_off_never_names_an_account_that_cannot_switch_it_off(self):
        rows = [self.week_row("agy:personal", "surge", 20, 2), self.week_row("codex:personal", "surge", 90, 2)]
        self.assertEqual(self.pick_json(rows, b.group_targets("open"))["target"], "agy:personal")
        self.assertEqual(self.pick_json(rows, b.group_targets("open"), "--web", "off")["target"], "codex:personal")
        self.assertEqual(self.pick_json(rows[:1], b.group_targets("open"), "--web", "off")["action"], "skip")

    def test_pick_in_flight_leaves_an_ordinary_accounts_verdict_alone(self):
        got = self.pick_json([self.week_row("codex:personal", "ok", 80, 5)], ["codex:personal"], "--in-flight", "codex:personal=1")
        self.assertEqual(got["reason"], "codex:personal ok", "an ordinary account keeps its own verdict")

    def test_pick_family_and_own_only_narrow_the_accounts(self):
        rows = [self.week_row("codex:personal", "surge", 20, 2), self.week_row("claude:personal2", "ok", 20, 2)]
        targets = ["codex:personal", "claude:personal2"]
        self.assertEqual(self.pick_json(rows, targets, "--family", "claude")["target"], "claude:personal2")
        self.assertEqual(self.pick_json(rows, targets, "--family", "codex/personal")["target"], "codex:personal")
        self.assertEqual(self.pick_json(rows, targets, "--own-only", "--family", "claude")["action"], "skip")
        self.assertEqual(self.pick_json(rows, targets, "--own-only")["target"], "codex:personal")

    def test_pick_counts_sessions_already_started_and_reports_room_and_age(self):
        rows = [self.week_row("codex:personal", "surge", 20, 2)]
        targets = ["codex:personal"]
        got = self.pick_json(rows, targets)
        self.assertEqual(got["runs_now"], cli.ADVICE_SURGE_RUNS)
        self.assertIn("read_age_s", got)
        self.assertIn("room_min", got)
        full = self.pick_json(rows, targets, "--in-flight", f"codex:personal={cli.ADVICE_SURGE_RUNS}")
        self.assertEqual(full["action"], "skip", "every run it would start is already going")

    def test_pick_probes_a_shared_account_only_when_asked(self):
        rows = [self.week_row("claude:personal2", "ok", 20, 2)]
        asked = []
        self.pick_json(rows, ["claude:personal2"], asked=asked)
        self.assertEqual(asked, [()])
        self.pick_json(rows, ["claude:personal2"], "--probe-shared", asked=asked)
        self.assertEqual(asked[-1], ["claude:personal2"])

    def lapse_advice(self, log_lines, held=0):
        """advice for a shared account in a lapse with a fresh window, given runs.jsonl lines and the slots held."""
        pools = [b.Pool("session 5h", 98, b.H5, NOW + timedelta(hours=4)), b.Pool("week", 100, b.WEEK, NOW + timedelta(days=5))]
        why = lapse_why("shared lapse: week 0% used: use each 5h window down to 5% left", 98)
        path = os.path.join(tempfile.mkdtemp(), "runs.jsonl")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        with open(path, "w") as f:
            f.write("".join(json.dumps(x) + "\n" for x in log_lines))
        with unittest.mock.patch.object(cli, "LOG", path), unittest.mock.patch.object(cli, "held_slots", return_value=held), \
                unittest.mock.patch.object(cli, "committed_burn", return_value=0.0):
            return cli.account_advice({**row("claude:personal2", "spare", 1.4, why), "pools": pools}, NOW)

    @staticmethod
    def ran(minutes_ago, target="claude:personal2"):
        return {"at": (NOW - timedelta(minutes=minutes_ago)).isoformat(), "results": [{"target": target, "ok": True}]}

    def test_a_lapsing_account_nothing_has_run_on_is_unattended(self):
        a = self.lapse_advice([self.ran(2, "codex:work")])  # a run elsewhere does not count
        self.assertGreater(a["runs_now"], 0)
        self.assertTrue(a["unattended"])
        self.assertIsNone(a["idle_min"])
        a = self.lapse_advice([self.ran(90)])
        self.assertTrue(a["unattended"])
        self.assertEqual(a["idle_min"], 90)

    def test_a_lapse_with_no_room_for_a_run_is_not_called_unattended(self):
        """At 6% of the 5h window left a run would be refused (the owner's margin), so there is nothing to start."""
        pools = [b.Pool("session 5h", 6, b.H5, NOW + timedelta(hours=4)), b.Pool("week", 100, b.WEEK, NOW + timedelta(days=5))]
        why = lapse_why("shared lapse: week 0% used: use each 5h window down to 5% left", 6)
        with unittest.mock.patch.object(cli, "LOG", os.devnull), unittest.mock.patch.object(cli, "held_slots", return_value=0), \
                unittest.mock.patch.object(cli, "committed_burn", return_value=0.0):
            a = cli.account_advice({**row("claude:personal2", "spare", 1.4, why), "pools": pools}, NOW)
        self.assertLess(a["room_min"], cli.LAPSE_MIN_RUN)
        self.assertFalse(a["unattended"])

    def test_a_failed_run_does_not_make_a_lapsing_account_attended(self):
        failed = {"at": (NOW - timedelta(minutes=2)).isoformat(), "results": [{"target": "claude:personal2", "ok": False}]}
        a = self.lapse_advice([self.ran(90), failed])
        self.assertTrue(a["unattended"])
        self.assertEqual(a["idle_min"], 90)

    def test_a_timed_out_run_spent_quota_so_it_counts_as_attention(self):
        timed_out = {"at": (NOW - timedelta(minutes=2)).isoformat(),
                     "results": [{"target": "claude:personal2", "ok": False, "fail": "timeout", "secs": 1800}]}
        a = self.lapse_advice([self.ran(90), timed_out])
        self.assertFalse(a["unattended"])
        self.assertEqual(round(a["idle_min"]), 2)

    def test_an_agy_lapse_never_suggests_lapse_only(self):
        why = lapse_why("shared lapse: week 0% used", 98)
        with unittest.mock.patch.object(cli, "LOG", os.devnull):
            for target in ("agy:personal2", "agy-claude:personal2"):
                a = cli.account_advice(self.week_row(target, "ok", 0, 2, why), NOW)
                self.assertEqual(a["runs_now"], 1)
                self.assertFalse(a["unattended"])

    def test_an_account_that_is_not_in_a_lapse_is_never_unattended(self):
        """The text view tells the reader to start `--lapse-only` runs, which a non-lapsing account refuses."""
        a = cli.account_advice(self.week_row("codex:personal", "ok", 20, 2), NOW)
        self.assertFalse(a["unattended"])
        self.assertIsNone(a["idle_min"])
        with unittest.mock.patch.object(cli, "LOG", os.devnull):
            self.assertFalse(cli.account_advice(self.week_row("agy:personal2", "ok", 100, 7), NOW)["unattended"])

    def test_a_lapsing_account_with_a_recent_run_or_a_held_slot_is_attended(self):
        a = self.lapse_advice([self.ran(90), self.ran(5)])
        self.assertFalse(a["unattended"])
        self.assertEqual(a["idle_min"], 5)
        a = self.lapse_advice([self.ran(90)], held=1)  # a run is going now
        self.assertFalse(a["unattended"])
        self.assertEqual(a["idle_min"], 0)

    def test_a_reset_worth_a_click_is_named_with_its_time_and_raises_urgency(self):
        import resets
        path = os.environ["DELEGATE_RESETS_FILE"]
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        resets.save([{"target": "claude:personal2", "kind": "full", "count": 3, "expires": NOW + timedelta(hours=20)}])
        pools = [b.Pool("session 5h", 6, b.H5, NOW + timedelta(hours=3)), b.Pool("week", 60, b.WEEK, NOW + timedelta(days=3))]
        with unittest.mock.patch.object(b, "available", return_value=True):
            a = cli.account_advice({**row("claude:personal2", "blocked"), "pools": pools}, NOW)
        self.assertEqual([c["kind"] for c in a["clicks"]], ["full"])
        self.assertEqual(a["clicks"][0]["expires"], (NOW + timedelta(hours=20)).isoformat())
        # the first full reset refills the week used (40%) up to what the 4 windows before the expiry can spend (4 x 8%)
        self.assertEqual(a["reset_extra_pct"], 4 * resets.RESET_WINDOW_WEEK + 2 * resets.RESET_WINDOW_WEEK)
        self.assertIsNotNone(a["room_min"])
        self.assertGreater(a["pace_with_resets"], 1)

    def test_pick_takes_the_most_urgent_then_the_nearest_reset(self):
        def adv(t, runs, urg, reset=None):
            return {"target": t, "runs_now": runs, "urgency": urg, "next_reset": reset}
        far, near = "2026-12-20T00:00:00+00:00", "2026-12-15T00:00:00+00:00"
        self.assertEqual(cli.pick_from([adv("codex:work", 0, 0.0), adv("claude:personal", 1, 0.2, far)])["target"],
                         "claude:personal")
        self.assertEqual(cli.pick_from([adv("a", 1, 0.2, far), adv("b", 1, 0.5, far), adv("c", 1, 0.5, near),
                                        adv("d", 0, 1.0, near)])["target"], "c")
        self.assertEqual(cli.pick_from([adv("x", 1, 0.9, far), adv("y", 1, 0.5, near)])["target"], "x")  # urgency before reset
        self.assertIsNone(cli.pick_from([adv("a", 0, 0.9), adv("b", 0, 0.9)]))

    def test_every_target_has_an_agent_start_pair(self):
        self.assertEqual({cli.pair_of(t) for t in b.TARGETS},
                         {"agy/personal", "agy/personal2", "codex/personal", "codex/personal2", "claude/personal",
                          "claude/personal2", "codex/work", "claude/work"})

    def test_a_recorded_monthly_figure_that_shows_under_use_gets_a_run(self):
        a = cli.account_advice({**row("claude:work", "ok", 1.8, "budget 20% used"), "pools": "no usage source"}, NOW)
        self.assertEqual(a["runs_now"], 1)
        self.assertEqual(a["pair"], "claude/work")

    def test_a_lapsing_shared_account_offers_the_slots_its_window_allows_minus_those_held(self):
        why = lapse_why("shared lapse: week 40% used, resets in 10h: use each 5h window down to 5% left", 80)
        with unittest.mock.patch.object(cli, "held_slots", return_value=1):
            a = cli.account_advice(self.week_row("claude:personal2", "spare", 40, 0.4, why), NOW)
        self.assertEqual(a["runs_now"], cli.slots_allowed(why) - 1)
        self.assertTrue(a["long_prompts"])

    def test_a_lapsing_shared_account_whose_reading_is_old_still_gets_runs_since_a_run_reads_it_again_first(self):
        why = lapse_why("shared lapse: week 44% used, a usage reset expires in 6h02m: use each 5h window down to 5% left", 100)
        with unittest.mock.patch.object(cli, "held_slots", return_value=0):
            a = cli.account_advice(self.week_row("claude:personal2", "stale", 44, 5, why), NOW)
            plain = cli.account_advice(self.week_row("claude:personal2", "stale", 44, 5, "shared: week 44% used"), NOW)
        self.assertEqual(a["runs_now"], cli.slots_allowed(why))
        self.assertGreater(a["runs_now"], 1)
        self.assertEqual(plain["runs_now"], 0)  # an old reading with no lapse in it: not enough to start on


class Used(NudgeFixture, unittest.TestCase):
    """`delegate used` and the hint it gives a Claude session whose own pool has more room."""

    def setUp(self):
        super().setUp()
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.addCleanup(setattr, b, "USED_FILE", b.USED_FILE)
        b.USED_FILE = os.path.join(d, "used.json")
        self.now = datetime.now(timezone.utc)
        for t in ("claude:personal", "agy:personal", "codex:personal"):
            self.cache[t]["at"] = self.now.timestamp() - 60
        self.verdicts["claude:personal"] = ("hold", 0.98, "week")
        self.addCleanup(setattr, b, "WORK_POOL_FILE", b.WORK_POOL_FILE)
        b.WORK_POOL_FILE = os.path.join(d, "no-such-work-pool.json")  # the shipped rule: phase 1 routes to codex:work only

    def idle_others(self):
        self.verdicts["agy:personal"] = self.verdicts["codex:personal"] = ("hold", 0.2, "week")

    def used(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_used(list(args))
        return out.getvalue()

    def behind(self):
        reset = self.now + timedelta(days=21)
        b.save_used("codex:work", {"used": 60, "at": self.now.timestamp(), "reset": reset.timestamp()})

    def test_advice_says_a_stale_work_figure_is_what_holds_the_work_accounts(self):
        def read(targets, now, *args, **kwargs):  # the real verdicts for accounts with no usage source
            real = self.saved[2]  # judge: the fixture stubs it
            return [dict(zip(("verdict", "r", "why"), real(t, b.METERED[0], now)), target=t, pools=[], age=None, own=False)
                    for t in targets]

        def advice(*flags):
            out = io.StringIO()
            with unittest.mock.patch.object(cli, "resolve_content", return_value="internal"), \
                    unittest.mock.patch.object(b, "here", return_value=["codex:work", "claude:work"]), \
                    unittest.mock.patch.object(b, "rows", side_effect=read), \
                    unittest.mock.patch.object(cli, "slot_held", lambda t, k=0: False), \
                    unittest.mock.patch.object(cli, "leases_active", lambda t, now=None: []), \
                    contextlib.redirect_stdout(out):
                cli.cmd_advice(list(flags))
            return out.getvalue()

        def figure(days_old, used):
            reset = self.now + timedelta(days=21)
            b.save_used("codex:work", {"used": used, "at": (self.now - timedelta(days=days_old)).timestamp(),
                                       "reset": reset.timestamp()})

        figure(5, 80)
        (note,) = json.loads(advice("--json"))["notes"]
        self.assertIn("codex:work, claude:work: held on a work figure 5d old (80% used", note)
        self.assertIn("`delegate used work --spent USD --budget USD --resets ", note)  # a reset date of its own
        self.assertIn(f"note: {note}\n", advice())  # in full: the account lines cut their reason short
        # a fresh figure behind pace holds too: the note must not promise that refreshing lifts the hold
        self.assertIn("the hold lifts only if the new figure is on pace", note)

        def refresh_as_told(note, reset):
            command = note.split("`")[1].replace("USD", "1600", 1).replace("USD", "2000", 1)
            self.used(*command.split()[2:])
            stored = b.load_used()["work"]["reset"]
            b.save_used("work", None)
            self.assertAlmostEqual(stored, reset.timestamp(), delta=0.001, msg=command)

        custom = (self.now + timedelta(days=21)).astimezone().replace(hour=13, minute=30, second=0, microsecond=0)
        close = b.next_month(self.now) + timedelta(microseconds=750000)  # nearly the default is not the default
        for reset in (b.next_month(self.now), close, custom, custom.replace(microsecond=750000)):  # the command keeps it
            b.save_used("codex:work", {"used": 95, "at": (self.now - timedelta(days=5)).timestamp(),
                                       "reset": reset.timestamp()})
            (note,) = json.loads(advice("--json"))["notes"]
            self.assertEqual("--resets" in note, reset != b.next_month(self.now), note)  # not needed where it is the default
            refresh_as_told(note, reset)

        # the figure changes while advice runs (another session records or clears it): read once, never a traceback
        figure(5, 80)
        good = b.load_used()
        rows = [{"target": "codex:work", "verdict": "hold", "why": b.recorded("codex:work", self.now)[2]}]
        for later in ({}, {"codex:work": {**good["codex:work"], "used": "bad"}}):
            answers = [good]
            with unittest.mock.patch.object(b, "load_used", lambda answers=answers, later=later: answers.pop() if answers else later):
                self.assertEqual(len(cli.stale_figure_notes(rows, self.now)), 1, later)
        for bad in (float("inf"), float("nan")):  # a hand-edited file: no dollar figure is better than a traceback
            figure(5, 80)
            b.save_used("codex:work", {**b.load_used()["codex:work"], "spent": bad, "budget": 2000.0})
            advice("--json")
            self.assertNotIn("$", b.recorded("codex:work", self.now)[2])
        for days_old, used in ((0, 80), (5, 5)):  # a fresh figure holds on its own merits; an on-pace one holds nothing
            figure(days_old, used)
            self.assertEqual(json.loads(advice("--json"))["notes"], [], (days_old, used))
            self.assertNotIn("note:", advice())

    def test_a_figure_is_recorded_shown_and_removed(self):
        self.assertIn("work: metered", self.used("codex:work", "100%"))
        self.assertIn("budget 100% used", self.used())
        self.used("codex:work", "--clear")
        self.assertIn("no figure for this month", self.used("codex:work"))

    def test_an_unreadable_figures_file_is_never_overwritten(self):
        """A corrupt file read as empty and then rewritten lost every other recorded figure: each way to record or
        clear one now stops, names the file and leaves its bytes as they were. Readers still see no figure."""
        two = '{"codex:work": {"period": "week", "used": 51, "at": 1, "reset": 2}, "codex:work": null}'
        for bad in ("{bad", "", "[1, 2]", "null", '{"codex:work": {"used": 5, "at": 1, "reset": 2}', two):
            with open(b.USED_FILE, "w") as f:
                f.write(bad)
            for args in (("codex:work", "40%"), ("codex:work", "40%", "--week", "--resets", (self.now + timedelta(days=3)).strftime("%Y-%m-%d")), ("codex:work", "--clear"),
                         ("work", "--spent", "100"), ("work", "--clear")):
                err = io.StringIO()
                with self.assertRaises(SystemExit, msg=(bad, args)) as cm, contextlib.redirect_stderr(err):
                    self.used(*args)
                self.assertEqual(cm.exception.code, 1, (bad, args))
                self.assertIn(b.USED_FILE, err.getvalue())
                self.assertIn("left as it is", err.getvalue())
                with open(b.USED_FILE) as f:
                    self.assertEqual(f.read(), bad, (bad, args))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIn("no figure for this month", self.used())
                json.loads(self.used("--json"))  # stdout stays JSON
            self.assertEqual(err.getvalue().count("delegate: "), 2, "showing the figures, in either form, says why")
            self.assertIn(b.USED_FILE, err.getvalue())
        with open(os.path.join(HERE, "fixtures", "usage-feed.json")) as f:  # a valid feed does not get past a bad file
            got = json.load(f)
        del got["resets"]
        month = b.month_before(b.next_month(self.now).replace(tzinfo=None)).astimezone()
        got["as_of"] = (self.now - timedelta(minutes=min(20, (self.now - month).total_seconds() / 60) / 2)).isoformat()
        feed = os.path.join(os.path.dirname(b.USED_FILE), "result.json")
        with open(feed, "w") as f:
            json.dump(got, f)
        with open(b.USED_FILE, "w") as f:
            f.write("{bad")
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(err):
            self.used("work", "--from", feed)
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("left as it is", err.getvalue(), "it stopped at the destination, not at the feed")
        with open(b.USED_FILE) as f:
            self.assertEqual(f.read(), "{bad")
        os.remove(b.USED_FILE)
        os.symlink(os.path.join(os.path.dirname(b.USED_FILE), "gone.json"), b.USED_FILE)  # a link to nothing
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            self.used("codex:work", "40%")
        self.assertEqual(cm.exception.code, 1)
        self.assertTrue(os.path.islink(b.USED_FILE), "the link is still there")
        os.remove(b.USED_FILE)  # a missing file is simply no figures: recording works
        self.assertIn("work: metered", self.used("codex:work", "100%"))

    def test_a_readers_result_file_is_recorded_and_a_bad_one_changes_nothing(self):
        d = os.path.dirname(b.USED_FILE)
        path = os.path.join(d, "result.json")

        def result(age_min, **change):
            with open(os.path.join(HERE, "fixtures", "usage-feed.json")) as f:
                got = json.load(f)
            del got["resets"]  # the fixture's month is its own; this test runs in today's
            got["as_of"] = (self.now - timedelta(minutes=age_min)).isoformat()
            with open(path, "w") as f:
                json.dump({**got, **change}, f)

        month = b.month_before(b.next_month(self.now).replace(tzinfo=None)).astimezone()
        span = min(20, (self.now - month).total_seconds() / 60)  # a reading must be of this month, the older one too
        weekly = {"used": 100, "at": self.now.timestamp(), "reset": (self.now + timedelta(days=3)).timestamp(), "period": "week"}
        b.save_used("codex:work", weekly)
        result(span / 2)
        self.assertIn("$1,234.56 of $2,000", self.used("work", "--from", path))
        row = json.loads(self.used("--json"))[0]
        self.assertEqual((row["percent"], row["spent_usd"], row["claude_usd"], row["source"]), (61, 1234.56, 234.56, "scout"))
        self.assertEqual(b.load_used()["codex:work"], weekly)  # a weekly allowance is not the budget: it stays
        self.assertAlmostEqual(datetime.fromisoformat(row["at"]), self.now - timedelta(minutes=span / 2),
                               delta=timedelta(seconds=1))  # the reading's time, not the time it was recorded
        def recorded_file():
            with open(b.USED_FILE) as f:
                return f.read()

        saved = recorded_file()
        result(span, spent_usd=1500)  # older than what is recorded: kept, and no failure
        self.assertIn("unchanged", self.used("work", "--from", path))
        result(0, spent_usd="lots")
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(err):
            self.used("work", "--from", path)
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("unchanged", err.getvalue())
        self.assertEqual(recorded_file(), saved)
        result(0, spent_usd=1300)
        self.used("work", "--from", path, "--source", "slack-reader")
        self.assertEqual(json.loads(self.used("--json"))[0]["source"], "slack-reader")
        newer = {"used": 90, "at": self.now.timestamp() + 60, "reset": b.next_month(self.now).timestamp()}
        locked = b.file_locked

        @contextlib.contextmanager
        def beaten_to_the_lock(p):  # another session records by hand just before this one gets the file
            with locked(p):
                with open(p, "w") as f:
                    json.dump({"work": newer}, f)
                yield

        result(0, spent_usd=1400)
        with unittest.mock.patch.object(b, "file_locked", beaten_to_the_lock):
            self.assertIn("unchanged", self.used("work", "--from", path))
        self.assertEqual(b.load_used()["work"], newer)
        for bad in (["codex:work", "--from", path], ["work", "50", "--from", path], ["work", "--spent", "1", "--from", path],
                    ["work", "--from", path, "--source", "a b"], ["--from", path], ["work", "--from", path, "--clear"]):
            with self.assertRaises(SystemExit, msg=bad) as cm, contextlib.redirect_stderr(io.StringIO()):
                self.used(*bad)
            self.assertEqual(cm.exception.code, 2, bad)

    def test_a_scheduled_reader_names_itself_and_the_listing_has_json(self):
        self.assertEqual(json.loads(self.used("--json"))[0]["percent"], None)
        self.assertEqual(json.loads(self.used("--json"))[0]["phase"], 1)
        self.assertIn("work: ", self.used("codex:work", "30", "--source", "chrome-reader"))
        self.assertIn("read by chrome-reader", self.used())
        row = json.loads(self.used("codex:work", "--json"))[0]
        self.assertEqual((row["pool"], row["percent"], row["period"], row["source"]), ("work", 30, "month", "chrome-reader"))
        self.assertTrue(row["at"] and row["reset"] and row["verdict"])
        self.used("codex:work", "31")  # a hand entry drops the source: the figure is the owner's again
        self.assertIsNone(json.loads(self.used("codex:work", "--json"))[0]["source"])
        self.assertIn("recorded figure", self.used())
        for bad in (["codex:work", "--source", "x"], ["codex:work", "5", "--source", "a b"], ["codex:work", "5", "--json"]):
            with self.assertRaises(SystemExit, msg=bad), contextlib.redirect_stderr(io.StringIO()):
                self.used(*bad)

    def test_dollars_go_to_the_shared_work_pool_with_the_split_and_the_phase(self):
        out = self.used("work", "--spent", "$1,250.50", "--budget", "2000", "--claude", "250", "--codex", "1000.50", "--source", "slack-bot")
        self.assertIn("phase 1", out)
        row = json.loads(self.used("--json"))[0]
        self.assertEqual((row["pool"], row["percent"], row["spent_usd"], row["budget_usd"], row["claude_usd"], row["codex_usd"]),
                         ("work", 62, 1250.5, 2000.0, 250.0, 1000.5))
        self.assertEqual((row["source"], row["period"], row["phase"], row["routable"]), ("slack-bot", "month", 1, ["codex:work"]))
        self.assertTrue(row["at"] and row["reset"])
        self.assertIn("$1,250.50 of $2,000", self.used())
        self.assertIn("claude $250, codex $1,000.50", self.used())
        self.assertEqual(self.used("claude:work", "--json"), self.used("--json"), "either account is the one pool")
        self.assertIn("phase 2", self.used("work", "--spent", "2000", "--budget", "2000"))
        row = json.loads(self.used("--json"))[0]
        self.assertEqual((row["phase"], row["routable"], row["tier_cap"]),
                         (2, ["codex:work", "claude:work"], {"codex:work": "cheap", "claude:work": "cheap"}))
        self.assertIn("phase 1", self.used("codex:work", "75"), "the older percent form sets the same pool")
        self.assertEqual((b.load_used()["work"]["spent"], b.load_used()["work"]["budget"]), (1500, 2000.0))
        self.assertEqual(set(b.load_used()), {"work"})
        self.used("claude:work", "--clear")
        self.assertEqual(b.load_used(), {})

    def test_clearing_the_monthly_figure_keeps_a_weekly_allowance_and_week_clear_drops_only_that(self):
        week = f"{self.now + timedelta(days=2):%Y-%m-%d}"
        self.used("work", "--spent", "100", "--budget", "2000")
        self.used("codex:work", "5", "--week", "--resets", week)
        self.used("claude:work", "--clear")
        self.assertEqual(set(b.load_used()), {"codex:work"}, "the monthly figure goes, the weekly allowance stays")
        self.used("work", "--spent", "100", "--budget", "2000")
        self.used("claude:work", "7", "--week", "--resets", week)
        self.used("codex:work", "--clear", "--week")
        self.assertEqual(set(b.load_used()), {"work", "claude:work"}, "only codex:work's weekly figure went")
        before = b.load_used()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
            self.used("codex:work", "--clear", "--week")  # none left
        self.assertEqual(e.exception.code, 2)
        b.save_used("claude:work", {"used": 50, "at": self.now.timestamp(), "reset": (self.now + timedelta(days=20)).timestamp()})
        before = b.load_used()  # a monthly figure filed under the account, from before the shared budget: the pool's
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.used("claude:work", "--clear", "--week")
        self.assertEqual(b.load_used(), before, "a weekly clear never takes a monthly figure")

    def test_a_weekly_figure_never_replaces_or_masks_the_monthly_budget(self):
        self.used("work", "--spent", "2000", "--budget", "2000", "--claude", "300", "--codex", "1700")
        self.used("codex:work", "5", "--week", "--resets", f"{self.now + timedelta(days=2):%Y-%m-%d}")
        row = json.loads(self.used("--json"))[0]
        self.assertEqual((row["phase"], row["spent_usd"], row["claude_usd"], row["period"]), (2, 2000.0, 300.0, "month"))
        self.assertEqual((row["verdict"], b.recorded("codex:work", self.now)[0]), ("metered", "ok"), "the pool row is the month's")
        self.assertIn("budget 100% used", self.used())
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.used("work", "5", "--week", "--resets", f"{self.now + timedelta(days=2):%Y-%m-%d}")
        past = self.now - timedelta(days=1)  # an expired legacy weekly figure does not hide an older live monthly one
        b.save_used("claude:work", {"used": 5, "at": self.now.timestamp() + 99, "reset": past.timestamp(), "period": "week"})
        self.assertEqual(b.work_phase(self.now), 2)

    def test_a_weekly_record_keeps_a_monthly_figure_filed_under_its_account(self):
        self.behind()  # as recorded before the two accounts shared one budget
        self.used("codex:work", "5", "--week", "--resets", f"{self.now + timedelta(days=2):%Y-%m-%d}")
        row = json.loads(self.used("--json"))[0]
        self.assertEqual((row["percent"], row["period"], row["verdict"]), (60, "month", "hold"))

    def test_a_weekly_figure_alone_is_not_listed_as_the_budget(self):
        self.used("codex:work", "100", "--week", "--resets", f"{self.now + timedelta(days=2):%Y-%m-%d}")
        row = json.loads(self.used("--json"))[0]
        self.assertEqual((row["percent"], row["period"], row["verdict"]), (None, None, None))
        self.assertIn("no figure for this month", self.used())

    def test_exact_spend_reaches_phase_2_and_malformed_dollars_write_nothing(self):
        self.assertIn("phase 2", self.used("work", "--spent", "0.17", "--budget", "0.17"))
        before = b.load_used()
        for bad in (["work", "--spent", "1,,0"], ["work", "--spent", "10", "--budget", ""], ["work", "--spent", "10", "--claude", ""],
                    ["work", "--spent", "10", "--source", ""], ["work", "--spent", "1,00"], ["work", "--spent", "12345678901"]):
            with self.assertRaises(SystemExit, msg=bad), contextlib.redirect_stderr(io.StringIO()):
                self.used(*bad)
        self.assertEqual(b.load_used(), before)
        self.assertIn("phase 1", self.used("work", "--spent", "1,234.50", "--budget", "5,000"))

    def test_a_failed_write_leaves_the_old_figure_whole(self):
        b.save_used("codex:work", {"used": 100, "at": self.now.timestamp(), "reset": (self.now + timedelta(days=9)).timestamp()})
        before = b.load_used()
        with unittest.mock.patch.object(b.os, "replace", side_effect=OSError("disk")), self.assertRaises(OSError):
            self.used("work", "--spent", "5", "--budget", "2000")
        self.assertEqual(b.load_used(), before)
        self.assertEqual(b.work_phase(self.now), 2, "readers still see the one figure that was there")

    def test_a_failed_read_leaves_the_figure_and_a_bad_dollar_call_writes_nothing(self):
        self.used("work", "--spent", "100", "--budget", "2000", "--source", "slack-bot")
        before = b.load_used()
        for bad in (["work", "--spent", "abc"], ["work", "--spent", "-5"], ["work", "--spent", "100", "--budget", "0"],
                    ["work", "--spent", "100", "--claude", "80", "--codex", "80"], ["work", "--spent", "100", "--claude", "200"],
                    ["work", "--claude", "5"], ["work", "--spent", "5", "40"], ["work", "--spent", "5", "--week"],
                    ["--spent", "5"], ["work", "--spent", "5", "--clear"], ["work", "--spent", "5", "--json"]):
            with self.assertRaises(SystemExit, msg=bad), contextlib.redirect_stderr(io.StringIO()):
                self.used(*bad)
        self.assertEqual(b.load_used(), before)

    def test_a_weekly_allowance_needs_its_reset_and_is_paced_on_the_week_line(self):
        for bad in (["codex:work", "40", "--week"], ["codex:work", "40", "--week", "--resets", f"{self.now + timedelta(days=9):%Y-%m-%d}"]):
            with self.assertRaises(SystemExit, msg=bad), contextlib.redirect_stderr(io.StringIO()):
                self.used(*bad)
        out = self.used("codex:work", "40", "--week", "--resets", f"{self.now + timedelta(days=2):%Y-%m-%d}")
        self.assertIn("codex:work: weekly allowance recorded", out)
        self.assertEqual(b.load_used()["codex:work"]["period"], "week")
        self.assertNotIn("work", b.load_used(), "a weekly allowance stays with its account")

    def test_a_mistyped_figure_or_a_far_reset_is_refused(self):
        for bad in (["codex:work", "7.5"], ["codex:work", "101"], ["codex:work", "-1"], ["codex:personal", "5"],
                    ["codex:work", "5", "--resets", "2020-01-01"], ["codex:work", "5", "--resets", "soon"],
                    ["--clear"], ["codex:work", "5", "--clear"], ["codex:work", "--resets", "2020-01-01"],
                    ["codex:work", "5", "--resets", f"{self.now + timedelta(days=33):%Y-%m-%d}"]):
            with self.assertRaises(SystemExit, msg=bad), contextlib.redirect_stderr(io.StringIO()):
                self.used(*bad)
        self.assertEqual(b.load_used(), {})

    def test_with_another_line_giving_the_advice_the_behind_note_only_says_what_to_avoid(self):
        self.behind()
        self.idle_others()
        note = cli.behind_note(self.now, alone=False)
        self.assertIn("codex:work", note)
        self.assertNotIn("subagent", note)
        self.assertNotIn("opus", note)
        self.assertEqual(cli.nudge_line(self.now, alone=False), f"delegate: {note}.")
        with unittest.mock.patch.object(cli, "spare_line", lambda now: "delegate: spare account"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                cli.cmd_nudge()
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "delegate: spare account")
        self.assertTrue(any("codex:work" in ln and "subagent" not in ln for ln in lines[1:]), lines)

    def test_a_session_with_more_room_is_told_to_use_opus_subagents(self):
        self.assertIsNone(cli.behind_note(self.now), "no figure")
        self.behind()
        self.assertIsNone(cli.behind_note(self.now), "agy:personal has more room: delegate to it")
        self.assertIsNotNone(cli.nudge_parts(self.now))
        self.idle_others()
        note = cli.behind_note(self.now)
        self.assertIn("model opus instead of codex:work", note)
        self.assertEqual(cli.own_spare(self.now, "open"), note)
        self.assertEqual(cli.nudge_line(self.now), f"delegate: {note}.")
        self.verdicts["claude:personal"] = ("blocked", None, "5h")
        self.assertIsNone(cli.behind_note(self.now))
        self.verdicts["claude:personal"] = ("hold", 0.7, "week")
        self.assertIsNone(cli.behind_note(self.now), "the own pool is tight itself")
        self.verdicts["claude:personal"] = ("hold", 1.5, "5h 20% near its 25% floor")
        self.assertIsNone(cli.behind_note(self.now), "near a floor")

    def test_a_pool_just_under_pace_does_not_count_as_tight_while_a_work_account_is_further_behind(self):
        self.assertIsNotNone(cli.nudge_parts(self.now), "no figure: the own pool is on hold at 0.98")
        self.behind()
        self.idle_others()
        self.assertIsNone(cli.nudge_parts(self.now))

    def test_a_tight_own_pool_is_not_offered_the_held_account_as_room(self):
        self.verdicts["claude:personal"] = ("hold", 0.55, "week")
        self.verdicts["codex:work"] = ("hold", 0.4, "")
        self.assertNotIn("codex:work", cli.nudge_line(NOW).split("Room:")[1])

    def start(self, *targets, diverse=None, write=False, picked="claude:work"):
        """-> (exit code, stderr) of a `run` that is refused before it starts; "started" when it would start one."""
        a = argparse.Namespace(group="open", content=None, target=list(targets) or None, diverse=diverse, chain=False, write=write,
                               in_place=write, prompt="x", prompt_file=None, effort=None, kind="review")
        saved = b.rows, cli.sweep, cli.pick_for_run
        self.addCleanup(lambda: (setattr(b, "rows", saved[0]), setattr(cli, "sweep", saved[1]),
                                 setattr(cli, "pick_for_run", saved[2])))
        b.rows = lambda ts, now, *x, **k: [row(t) for t in ts]
        cli.pick_for_run = lambda *x, **k: ([picked], [])

        def started():
            raise RuntimeError("started")
        cli.sweep = started
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                cli.cmd_run(a)
            except SystemExit as e:
                return e.code, err.getvalue()
            except RuntimeError:
                return "started", err.getvalue()

    def test_a_started_run_prints_and_writes_what_a_scheduler_reads(self):
        self.idle_others()
        runs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, runs)
        a = argparse.Namespace(group="open", content="open", target=["codex:work"], diverse=None, chain=False, write=False,
                               in_place=True, prompt="the prompt", prompt_file=None, effort=None, kind="review",
                               lapse_only=False, spill=False)
        self.addCleanup(setattr, b, "rows", b.rows)
        b.rows = lambda ts, now, *x, **k: [row(t) for t in ts]
        out, launched = io.StringIO(), []

        def popen(cmd, **kwargs):
            launched.append(cmd)
            inherited = os.dup(kwargs["stdout"].fileno())
            self.addCleanup(os.close, inherited)
            return argparse.Namespace(pid=1)

        before = time.time()
        with unittest.mock.patch.dict(os.environ), unittest.mock.patch.object(cli, "RUNS", runs), \
                unittest.mock.patch.object(cli, "sweep", lambda: None), \
                unittest.mock.patch.object(cli.subprocess, "Popen", popen), contextlib.redirect_stdout(out):
            for k in ("DELEGATE_DEPTH", "DELEGATE_CONTENT"):  # the tests may run inside a delegated or a personal run
                os.environ.pop(k, None)
            cli.cmd_run(a)
        lines = out.getvalue().splitlines()
        rundir = lines[0]
        self.assertEqual(os.path.dirname(rundir), runs)
        self.assertIn(f"  next: delegate wait {rundir}", lines)
        with open(f"{rundir}/plan.json") as f:
            plan = json.load(f)
        self.assertEqual(launched[0][-2:], ["_supervise", rundir])
        with open(f"{rundir}/supervisor.log") as log, self.assertRaises(BlockingIOError):
            fcntl.flock(log, fcntl.LOCK_SH | fcntl.LOCK_NB)
        self.assertEqual(plan["from"], os.getcwd())
        self.assertTrue(before - 1 <= plan["started"] <= time.time() + 1, plan["started"])
        with open(f"{rundir}/prompt.md") as f:
            self.assertTrue(f.read().startswith("the prompt"))

    def test_an_interrupt_during_the_spawn_leaves_the_run_directory_to_sweep(self):
        self.idle_others()
        runs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, runs)
        a = argparse.Namespace(group="open", content="open", target=["codex:work"], diverse=None, chain=False, write=False,
                               in_place=True, prompt="the prompt", prompt_file=None, effort=None, kind="review",
                               lapse_only=False, spill=False)
        self.addCleanup(setattr, b, "rows", b.rows)
        b.rows = lambda ts, now, *x, **k: [row(t) for t in ts]

        def popen(cmd, **kwargs):  # the child exists, the handle never comes back
            raise KeyboardInterrupt

        with unittest.mock.patch.dict(os.environ), unittest.mock.patch.object(cli, "RUNS", runs), \
                unittest.mock.patch.object(cli, "sweep", lambda: None), \
                unittest.mock.patch.object(cli.subprocess, "Popen", popen), self.assertRaises(KeyboardInterrupt):
            for k in ("DELEGATE_DEPTH", "DELEGATE_CONTENT"):
                os.environ.pop(k, None)
            cli.cmd_run(a)
        self.assertEqual(len(os.listdir(runs)), 1)

    def test_a_lone_run_on_a_held_work_account_goes_to_the_callers_own_subagent(self):
        self.idle_others()
        self.assertEqual(self.start("codex:work")[0], "started", "no figure: nothing is held")
        self.behind()
        for call in ({"targets": ["codex:work"]}, {"targets": ["codex:work"], "write": True},
                     {"targets": [], "picked": "codex:work"}):
            code, err = self.start(*call["targets"], write=call.get("write", False), picked=call.get("picked", "claude:work"))
            self.assertEqual(code, 3, call)
            self.assertIn("built-in subagent", err, call)
        self.assertEqual(self.start()[0], 3, "a picked claude:work shares the budget: held too")
        self.assertEqual(self.start("codex:work", "codex:work")[0], 3, "the same account twice is no panel")
        self.assertEqual(self.start("claude:work")[0], 3, "named, and the budget is one: held too")
        self.assertEqual(self.start("codex:work", "claude:work")[0], "started", "a panel")
        self.assertEqual(self.start(diverse=3)[0], "started", "a panel that found one account")
        self.verdicts["claude:personal"] = ("hold", 0.85, "week")
        self.assertEqual(self.start("codex:work")[0], "started", "the own pool is behind pace itself")
        self.assertIsNotNone(cli.behind_note(self.now), "still enough for the nudge")

    def test_a_held_work_account_runs_at_medium_effort_at_most(self):
        self.assertEqual(cli.budget_effort("codex:work", "xhigh", self.now), "xhigh", "no figure")
        self.behind()
        for asked, got in (("max", "medium"), ("xhigh", "medium"), ("high", "medium"), ("medium", "medium"),
                           ("low", "low"), (None, "medium")):
            self.assertEqual(cli.budget_effort("codex:work", asked, self.now), got, asked)
        self.assertEqual(cli.budget_effort("claude:work", "high", self.now), "medium", "one budget for both work accounts")


class ReadOnlySearch(unittest.TestCase):
    def rgs(self, *args, cwd):
        return subprocess.run([os.path.join(SCRIPTS, "rgs"), *args], capture_output=True, text=True, cwd=cwd, timeout=30)

    @unittest.skipUnless(shutil.which("rg"), "ripgrep not installed")
    def test_rgs_searches_but_never_runs_programs(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        with open(os.path.join(d, "a.txt"), "w") as f:
            f.write("needle\n")
        p = self.rgs("-l", "needle", cwd=d)  # no path: the directory, never stdin
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "a.txt"))
        for bad in (["--pre", "sh", "x"], ["--pre=sh", "x"], ["--hostname-bin", "sh", "x"], ["-z", "x"], ["-iz", "x"],
                    ["--search-zip", "x"]):
            p = self.rgs(*bad, cwd=d)
            self.assertEqual(p.returncode, 2, bad)
            self.assertIn("not allowed", p.stderr)


class Refusals(unittest.TestCase):
    def run_cli(self, *args, env=None, cwd=None, kind="review"):
        if kind and args[:1] == ("run",) and "--kind" not in args:
            args = (*args, "--kind", kind)  # the kind is required: a test of something else gives the usual one
        base = {k: v for k, v in os.environ.items() if k != "DELEGATE_DEPTH"}  # the tests may run inside a delegated run
        return subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), *args],
                              capture_output=True, text=True, env={**base, **(env or {})},
                              cwd=cwd or tempfile.gettempdir())  # not a run's snapshot, where delegate refuses

    def test_content_cannot_be_given_twice(self):
        for cmd in ("run", "pick"):
            for first, last in (("personal", "open"), ("open", "personal")):
                p = self.run_cli(cmd, "--kind", "review", "--content", first, f"--content={last}", env=self.content_env())
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn("--content is given twice", p.stderr)

    def test_nested_run_is_refused(self):
        p = self.run_cli("run", "--group", "personal", "--prompt", "x", env={"DELEGATE_DEPTH": "1"})
        self.assertEqual(p.returncode, 2)
        self.assertIn("inside a delegated run", p.stderr)

    def test_group_is_accepted_and_ignored_and_never_refuses_an_account(self):
        home, empty = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(shutil.rmtree, empty)
        env = {"HOME": home, "PATH": empty, "ANTHROPIC_VERTEX_PROJECT_ID": "", "AGENT_DATA_GROUP": ""}
        for args in ((), ("--group", "work"), ("--group", "personal"), ("--group", "auto")):
            p = self.run_cli("run", *args, "--prompt", "x", env=env)  # no CLI here: exit 3, never a refusal for the group
            self.assertEqual(p.returncode, 3, (args, p.stderr))
        for t in ("codex:work", "claude:personal2", "agy:personal2"):  # any account may serve any content
            p = self.run_cli("run", "--group", "work", "--target", t, "--prompt", "x", env=env)
            self.assertNotIn("does not take", p.stderr)
            self.assertNotIn("only on personal machines", p.stderr)
        p = self.run_cli("group", env=env)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "personal"), "the stub")

    def content_env(self):
        home, empty = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(shutil.rmtree, empty)
        return {"HOME": home, "PATH": empty, "ANTHROPIC_VERTEX_PROJECT_ID": "", "DELEGATE_CONTENT": ""}

    def test_personal_content_is_never_run_on_a_work_account_and_never_falls_back(self):
        env = self.content_env()
        for t in ("claude:work", "codex:work"):
            p = self.run_cli("run", "--content", "personal", "--target", t, "--kind", "review", "--prompt", "x", env=env)
            self.assertEqual(p.returncode, 4, (t, p.stderr))
            self.assertIn("never runs on a work account", p.stderr)
        p = self.run_cli("run", "--content", "personal", "--target", "agy:personal", "--target", "claude:work",
                         "--kind", "review", "--prompt", "x", env=env)
        self.assertEqual(p.returncode, 4, "one work account in the list refuses the whole run")
        p = self.run_cli("run", "--content", "personal", "--target", "codex:work", "--spill", "--lapse-only",
                         "--kind", "review", "--prompt", "x", env=env)
        self.assertEqual(p.returncode, 4, "the class is checked before --spill and --lapse-only")
        p = self.run_cli("run", "--content", "personal", "--kind", "review", "--prompt", "x", env=env)
        self.assertEqual(p.returncode, 3, p.stderr)  # nothing set up here: no target, and no work account tried

    def test_internal_content_runs_only_on_a_work_account(self):
        env = self.content_env()
        for t in ("agy:personal", "codex:personal", "claude:personal2", "agy:personal2", "codex:personal2"):
            p = self.run_cli("run", "--content", "internal", "--target", t, "--kind", "review", "--prompt", "x", env=env)
            self.assertEqual(p.returncode, 4, (t, p.stderr))
            self.assertIn("runs only on a work account", p.stderr)
        p = self.run_cli("run", "--content", "internal", "--target", "codex:work", "--kind", "review", "--prompt", "x", env=env)
        self.assertNotEqual(p.returncode, 4, "a work account takes internal content")

    def test_open_is_the_default_and_the_environment_sets_it_and_a_typo_fails_closed(self):
        env = self.content_env()
        p = self.run_cli("run", "--target", "codex:work", "--kind", "review", "--prompt", "x", env=env)
        self.assertNotEqual(p.returncode, 4, "open content: any account")
        p = self.run_cli("run", "--target", "codex:work", "--kind", "review", "--prompt", "x", env={**env, "DELEGATE_CONTENT": "personal"})
        self.assertEqual(p.returncode, 4, "the environment sets the class when no flag does")
        p = self.run_cli("run", "--content", "open", "--target", "codex:work", "--kind", "review", "--prompt", "x",
                         env={**env, "DELEGATE_CONTENT": "personal"})
        self.assertEqual(p.returncode, 4, "--content open does not loosen the session's class")
        p = self.run_cli("run", "--target", "codex:work", "--kind", "review", "--prompt", "x", env={**env, "DELEGATE_CONTENT": "persnal"})
        self.assertEqual(p.returncode, 2, "an unknown class is refused, not read as open")
        p = self.run_cli("run", "--content", "persnal", "--kind", "review", "--prompt", "x", env=env)
        self.assertEqual(p.returncode, 2)

    def test_a_flag_cannot_replace_the_environments_class(self):
        env = self.content_env()
        for own, asked in (("personal", "internal"), ("internal", "personal")):
            for args in (("run", "--content", asked, "--kind", "review", "--prompt", "x"),
                         ("pick", "--content", asked, "--kind", "review")):
                p = self.run_cli(*args, env={**env, "DELEGATE_CONTENT": own})
                self.assertEqual(p.returncode, 4, (own, args, p.stderr))
                self.assertIn(f"DELEGATE_CONTENT={own}", p.stderr)
        p = self.run_cli("run", "--content", "personal", "--kind", "review", "--prompt", "x",
                         env={**env, "DELEGATE_CONTENT": "personal"})
        self.assertEqual(p.returncode, 3, p.stderr)  # the same class: routed as usual

    def empty_dir(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        return d

    def guard_project(self, hooks=None, deny=("Read(~/x)",)):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        os.makedirs(f"{d}/.claude")
        entry = {"matcher": "Bash", "hooks": hooks or [{"type": "command", "command": "true"}]}
        with open(f"{d}/.claude/settings.json", "w") as f:
            json.dump({"hooks": {"PreToolUse": [entry]}, "permissions": {"deny": list(deny)}}, f)
        return os.path.realpath(d)

    def test_web_off_and_guard_refuse_what_cannot_be_confined(self):
        env = self.content_env()
        good = self.guard_project()
        for args, code, say in (
                (("--web", "off", "--target", "agy:personal"), 4, "agy has no hooks"),
                (("--guard", good, "--target", "agy:personal2"), 4, "agy has no hooks"),
                (("--guard", good, "--target", "codex:personal"), 4, "cannot run a guard"),
                (("--guard", good, "--web", "off", "--target", "codex:personal"), 4, "cannot run a guard"),
                (("--web", "off", "--in-place", "--write"), 2, "read-only runs"),
                (("--guard", good, "--in-place", "--write"), 2, "read-only runs"),
                (("--guard", "/nonexistent"), 2, "not a directory"),
                (("--guard", ""), 2, "needs a directory"),
                (("--guard", self.empty_dir()), 2, "no readable PreToolUse hooks"),
                (("--guard", self.guard_project([{"type": "prompt", "prompt": "x"}])), 2, "not a plain command")):
            p = self.run_cli("run", *args, "--kind", "review", "--prompt", "x", env=env)
            self.assertEqual(p.returncode, code, (args, p.stderr))
            self.assertIn(say, p.stderr, args)
        p = self.run_cli("run", "--guard", good, "--web", "off", "--kind", "review", "--prompt", "x", env=env)
        self.assertEqual(p.returncode, 3, p.stderr)  # nothing set up here
        self.assertIn("--web off/--guard", p.stderr)
        self.assertNotIn("built-in subagent", p.stderr)
        for cmd in (("run", "--web", "off", "--web", "on", "--kind", "review", "--prompt", "x"),
                    ("run", "--web=off", "--web=on", "--kind", "review", "--prompt", "x"),
                    ("run", "--guard", good, "--guard", good, "--kind", "review", "--prompt", "x"),
                    ("pick", "--web", "off", "--web", "on", "--kind", "review")):
            p = self.run_cli(*cmd, env=env)
            self.assertEqual(p.returncode, 2, (cmd, p.stdout, p.stderr))
            self.assertIn("given twice", p.stderr, cmd)

    def test_confine_hides_macos_var_except_tmp(self):
        top = os.path.realpath(self.empty_dir())
        var = f"{top}/private/var"
        for name in ("db/secrets", "db/timezone", "run", "tmp", "select", "folders", "apps"):
            os.makedirs(f"{var}/{name}")
        open(f"{var}/loose", "w").close()
        os.symlink(f"{var}/apps", f"{var}/db/xcode_select_link")
        os.symlink(f"{var}/apps", f"{var}/db/other_link")
        self.assertEqual(cli.confine.hidden(f"{top}/Users/me", "Darwin", top),
                         [f"{var}/{name}" for name in ("apps", "db/secrets", "folders", "loose", "run")])

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_confine_survives_an_unreadable_path_entry(self):
        locked = self.empty_dir()
        os.makedirs(f"{locked}/bin")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o700)
        self.assertFalse(cli.confine.inside(self.empty_dir(), f"{locked}/bin"))

    def test_confine_protects_the_guard_project(self):
        parent = self.guard_project()
        guard = f"{parent}/guard"
        os.mkdir(guard)
        os.rename(f"{parent}/.claude", f"{guard}/.claude")
        env = self.content_env()
        for folder in (parent, guard, f"{guard}/.claude"):
            p = self.run_cli("run", "--confine", "--guard", guard, "--allow-write", folder, "--prompt", "x", env=env)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertIn("guard project", p.stderr)

    def test_confine_recognizes_case_aliases(self):
        root = os.path.realpath(self.empty_dir())
        home = f"{root}/home"
        os.makedirs(f"{home}/.ssh/keys")
        os.makedirs(f"{root}/out/sub")
        if not os.path.exists(f"{root}/HOME"):
            self.skipTest("case-sensitive filesystem")
        with self.assertRaises(cli.confine.ConfineError):
            cli.confine.check_allowed(home, [("r", f"{root}/HOME")])
        with self.assertRaises(cli.confine.ConfineError):
            cli.confine.check_allowed(home, [("r", f"{home}/.SSH/keys")], [f"{home}/.ssh"])
        with self.assertRaises(cli.confine.ConfineError):
            cli.confine.check_allowed(home, [("w", f"{root}/out"), ("r", f"{root}/OUT/sub")])

    def test_confine_hides_every_top_level_tree_but_the_system(self):
        top = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, top)
        for d in ("usr/x", "etc", "var/tmp", "var/lib", "home/u", "data", "dev"):
            os.makedirs(f"{top}/{d}")
        for f in ("swapfile", "var/loose"):  # a file outside the system trees is hidden too
            open(f"{top}/{f}", "w").close()
        os.symlink(f"{top}/usr/x", f"{top}/link-into-usr")  # hiding it would take the system away
        os.symlink(f"{top}/home", f"{top}/link-to-home")    # one mount, not two
        os.symlink("/", f"{top}/link-to-root")
        got = cli.confine.hidden(f"{top}/home/u", "Linux", top)
        self.assertEqual(got, [f"{top}/data", f"{top}/home", f"{top}/swapfile", f"{top}/var/lib", f"{top}/var/loose"])
        os.symlink(f"{top}/data", f"{top}/swapped")  # an allowed folder that became a link since it was checked
        with self.assertRaisesRegex(cli.confine.ConfineError, "changed"):
            cli.confine.box(f"{top}/home/u", top, top, top, top, "sh", [("r", f"{top}/swapped")])

    def test_confine_closes_claudes_shared_places_to_writes_on_macos(self):
        home = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        os.makedirs(f"{home}/.claude-other/debug")
        got = cli.confine.shared_places(home, "Darwin")
        uid = os.getuid()
        for p in (f"/tmp/claude-{uid}", f"/private/tmp/claude-{uid}", "/tmp/claude", "/private/tmp/claude",
                  f"{home}/.npm/_logs", f"{home}/.claude/debug", f"{home}/.claude-other/debug"):
            self.assertIn(p, got)
        self.assertEqual(cli.confine.shared_places(home, "Linux"), [])  # the box shows none of them

    def test_confine_refuses_what_cannot_be_confined(self):
        env = self.content_env()
        d, home = os.path.realpath(tempfile.mkdtemp()), os.path.realpath(env.get("HOME") or os.path.expanduser("~"))
        self.addCleanup(shutil.rmtree, d)
        os.mkdir(f"{d}/sub")
        # the folder a later run takes its programs from is not one a run may write
        os.symlink(f"{d}/sub", f"{d}/bin")
        for entry, user in ((f"{d}/sub", os.path.dirname(d)), (f"{d}/sub", home), (f"{d}/bin", home)):
            with unittest.mock.patch.dict(os.environ, {"PATH": entry}):
                with self.assertRaisesRegex(cli.confine.ConfineError, "own folder"):
                    cli.confine.check_allowed(user, [("w", d)])
        for args, code, say in (
                (("--confine", "--target", "agy:personal"), 4, "agy's file tools"),
                (("--confine", "--in-place"), 2, "--confine"),
                (("--confine", "--in-place", "--write"), 2, "--confine"),
                (("--confine", "--chain", "--diverse", "2"), 2, "--chain"),
                (("--allow-read", d), 2, "need --confine"),
                (("--allow-write", d), 2, "need --confine"),
                (("--confine", "--allow-read", f"{d}/none"), 2, "not a directory"),
                (("--confine", "--allow-read", ""), 2, "not a directory"),
                (("--confine", "--allow-read", home), 2, "holds the home"),
                (("--confine", "--allow-write", "/"), 2, "holds the home"),
                (("--confine", "--allow-write", os.path.dirname(os.path.dirname(os.path.realpath(cli.confine.__file__)))),
                 2, "delegate's own folder"),
                (("--confine", "--allow-write", d, "--allow-read", f"{d}/sub"), 2, "sits in the writable"),
                (("--confine", "--allow-write", d, "--allow-read", d), 2, "sits in the writable")):
            p = self.run_cli("run", *args, "--kind", "review", "--prompt", "x", env=env)
            self.assertEqual(p.returncode, code, (args, p.stderr))
            self.assertIn(say, p.stderr, args)

    def test_pick_with_confine_never_names_agy(self):
        self.assertLessEqual({t for t in b.TARGETS if b.TARGETS[t].tool == "agy"}, cli.unfit_targets(False, None, True))
        self.assertEqual(cli.unfit_targets(False, None, False), set())

    def test_a_guards_hooks_run_for_its_project_and_block_on_any_failure(self):
        d = self.guard_project([{"type": "command", "command": 'test -d "${CLAUDE_PROJECT_DIR}/.claude" || exit 1',
                                 "timeout": 7}])
        out = fence.settings(d)
        hook = out["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual((hook["timeout"], out["permissions"]), (7, {"deny": ["Read(~/x)"]}))
        def run(c):
            return subprocess.run(["sh", "-c", c], timeout=5, env={**os.environ, "CLAUDE_PROJECT_DIR": "/nonexistent"}).returncode
        self.assertEqual(run(hook["command"]), 0, "the guard's project, not the child's")
        for failing in ("exit 1", "exit 2", "no-such-command-zz", "sh -c 'kill -TERM $$'"):
            self.assertEqual(run(fence.guarded(failing, d)), 2, failing)
        self.assertEqual(run(fence.guarded("true # a trailing comment", d)), 0)
        self.assertEqual(run(fence.guarded("set -e\nfalse\ntrue", d)), 2, "the hook's own set -e still stops it")
        with open(f"{d}/check.sh", "w") as f:
            f.write("exit 0\n")
        elsewhere = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, elsewhere)
        with open(f"{elsewhere}/check.sh", "w") as f:
            f.write("exit 2\n")
        p = subprocess.run(["sh", "-c", fence.guarded("sh ./check.sh", d)], cwd=elsewhere, timeout=5)
        self.assertEqual(p.returncode, 0, "a relative command runs the guard's file, not the checkout's")
        os.chmod(f"{d}/.claude/settings.json", 0o666)
        with self.assertRaises(fence.FenceError, msg="a settings file others can write"):
            fence.guard_dir(d)
        os.chmod(f"{d}/.claude/settings.json", 0o600)
        os.chmod(d, 0o777)
        with self.assertRaises(fence.FenceError, msg="a folder others can write"):
            fence.guard_dir(d)
        os.chmod(d, 0o700)
        for bad in ('a b', "a'b", 'a$b', 'a;b'):
            os.makedirs(f"{d}/{bad}")
            with self.assertRaises(fence.FenceError, msg=bad):
                fence.guard_dir(f"{d}/{bad}")

    def test_a_failed_hook_returns_before_claude_can_time_out_the_wrapper(self):
        command = fence.guarded("exit 1", self.guard_project(), limit=5)
        for shell in {"/bin/bash", "/bin/sh", shutil.which("bash")}:
            with self.subTest(shell=shell):
                p = subprocess.run([shell, "-c", command], capture_output=True, timeout=5)
                self.assertEqual(p.returncode, 2, p.stderr)

    def test_a_hook_that_runs_past_its_timeout_blocks_and_so_does_a_missing_timeout_tool(self):
        d = self.guard_project()
        marker = os.path.join(d, "started")
        # the shell exits on TERM, its child ignores it and keeps the pipes: only a kill of the group closes them in time
        hook = f"touch {marker}; (trap '' TERM; sleep 30) & wait"
        t0 = time.monotonic()
        p = subprocess.run(["/bin/sh", "-c", fence.guarded(hook, d, limit=6)], capture_output=True, timeout=20)
        self.assertTrue(os.path.exists(marker), "the hook started")
        self.assertEqual(p.returncode, 2, "cut by the inner limit: Claude Code would let a killed hook through")
        self.assertLess(time.monotonic() - t0, 6, "pipes closed before Claude Code's own limit")
        # the hook's shell exits first while its child, started in the background, still holds the pipes it was given
        hook = "(sleep 8) & echo denied >&2; exit 1"
        t0 = time.monotonic()
        p = subprocess.run(["/bin/sh", "-c", fence.guarded(hook, d, limit=10)], capture_output=True, timeout=20)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stderr, b"denied\n", "the hook's message still reaches Claude Code")
        self.assertLess(time.monotonic() - t0, 5, "a child left running holds none of the wrapper's pipes")
        for shell in {"/bin/sh", shutil.which("dash") or "/bin/sh", shutil.which("bash") or "/bin/sh"}:  # dash gives an async command no stdin
            p = subprocess.run([shell, "-c", fence.guarded("cat; echo '{\"a\": 1}'", d)], input=b"in\n", capture_output=True, timeout=20)
            self.assertEqual((p.returncode, p.stdout), (0, b'in\n{"a": 1}\n'), shell + ": stdin reaches the hook")
        for shell in (["bash", "-e", "-c"], ["/bin/sh", "-e", "-c"]):  # no stdin at all: still 2, never a status that lets the call through
            p = subprocess.run(shell + [fence.guarded("true", d)], stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
                               preexec_fn=lambda: os.close(0))
            self.assertEqual(p.returncode, 2, shell)
        p = subprocess.run(["bash", "-e", "-c", fence.guarded("exit 1", d)], capture_output=True, timeout=20)
        self.assertEqual(p.returncode, 2, "an errexit shell around the wrapper still gets 2")
        nothing = tempfile.mkdtemp()  # a PATH that holds no program at all
        self.addCleanup(shutil.rmtree, nothing)
        p = subprocess.run(["/bin/sh", "-c", fence.guarded("true", d)], env={"PATH": nothing}, capture_output=True, timeout=20)
        self.assertEqual(p.returncode, 2, "no GNU timeout: the hook cannot be bounded, so it blocks")
        hook = fence.settings(self.guard_project([{"type": "command", "command": "true"}]))["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual(hook["timeout"], fence.DEFAULT_TIMEOUT, "written out, so the inner limit is the shorter one")
        for bad in (0, 4, -1, "9", True, float("inf"), 4000):
            with self.assertRaises(fence.FenceError, msg=bad):
                fence.settings(self.guard_project([{"type": "command", "command": "true", "timeout": bad}]))

    def test_a_hook_runs_under_the_interpreter_it_names_and_only_bash_or_sh_are_carried(self):
        d = self.guard_project()
        hook = "[[ a == a ]] && exit 2; exit 0"  # bash only: under plain sh this would not block
        p = subprocess.run(["/bin/sh", "-c", fence.guarded(hook, d)], capture_output=True, timeout=20)
        self.assertEqual(p.returncode, 2, "a hook with no shell runs under bash")
        carried = fence.settings(self.guard_project([{"type": "command", "command": "true", "shell": "sh"}]))
        self.assertIn("command -v sh", carried["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
        with self.assertRaises(fence.FenceError):
            fence.settings(self.guard_project([{"type": "command", "command": "true", "shell": "powershell"}]))
        os.chmod(f"{d}/.claude", 0o777)
        with self.assertRaises(fence.FenceError, msg="a .claude folder others can write"):
            fence.guard_dir(d)

    def test_a_guard_carries_its_prompt_hooks_too(self):
        d = self.guard_project()
        with open(f"{d}/.claude/settings.json", "w") as f:
            json.dump({"hooks": {e: [{"hooks": [{"type": "command", "command": f"echo {e}"}]}]
                                 for e in ("PreToolUse", "UserPromptSubmit", "SessionStart")}}, f)
        hooks = fence.settings(d)["hooks"]
        self.assertEqual(sorted(hooks), ["PreToolUse", "UserPromptSubmit"])
        for entries in hooks.values():
            self.assertEqual(entries[0]["hooks"][0]["onFailure"], "block")
        self.assertIn("echo UserPromptSubmit", hooks["UserPromptSubmit"][0]["hooks"][0]["command"])

    def test_an_explicit_empty_class_is_unknown_not_open(self):
        env = self.content_env()
        for args in (("advice", "--content", ""), ("pick", "--content", "", "--kind", "review"),
                     ("run", "--content", "", "--kind", "review", "--prompt", "x")):
            p = self.run_cli(*args, env=env)
            self.assertEqual(p.returncode, 2, args)
            self.assertRegex(p.stderr, "--content is one of|argument --content: invalid choice", args)
        p = self.run_cli("advice", "--content=internal", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("personal", p.stdout.replace("personal2", ""), "only work accounts are considered")

    def test_the_classes_split_the_targets_by_their_account(self):
        for t in b.group_targets("personal"):
            self.assertNotEqual(b.TARGETS[t].group, "work")
        for t in b.group_targets("internal"):
            self.assertEqual(b.TARGETS[t].group, "work")
        self.assertEqual(sorted(b.group_targets("open")), sorted(b.TARGETS))
        self.assertEqual(b.group_targets("persnal"), [], "an unknown class has no account")

    def test_a_named_target_that_cannot_sign_in_is_refused(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        os.makedirs(f"{home}/.cache/delegate")
        with open(f"{home}/.cache/delegate/readings.json", "w") as f:  # a run found it logged out a minute ago
            json.dump({"codex:work": {"at": time.time() - 60, "pools": "logged out: a run failed: 401",
                                      "hold_until": time.time() + 3600}}, f)
        env = {"HOME": home, "ANTHROPIC_VERTEX_PROJECT_ID": ""}
        p = self.run_cli("run", "--group", "work", "--target", "codex:work", "--prompt", "x", env=env)
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("can't run here: logged out", p.stderr)
        self.assertIn("built-in subagents", p.stderr)
        p = self.run_cli("run", "--group", "work", "--target", "claude:work", "--prompt", "x", env=env)
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("not set up", p.stderr)

    def machine(self, home, **facts):
        os.makedirs(f"{home}/.local/share/laptop-setup", exist_ok=True)
        with open(f"{home}/.local/share/laptop-setup/machine.json", "w") as f:
            json.dump(facts, f)

    def test_another_persons_accounts_never_write(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.machine(home, profile="personal")
        for t in ("agy:personal2", "claude:personal2"):
            p = self.run_cli("run", "--group", "personal", "--in-place", "--write", "--target", t, "--prompt", "x",
                             env={"HOME": home, "AGENT_DATA_GROUP": ""})
            self.assertEqual(p.returncode, 2, (t, p.stderr))
            self.assertIn("read-only", p.stderr)

    def test_the_callers_own_account_is_refused_by_name(self):
        p = self.run_cli("run", "--group", "personal", "--target", "claude:personal", "--prompt", "x",
                         env={"CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": os.path.expanduser("~/.claude"),
                              "CODEX_THREAD_ID": "", "ANTIGRAVITY_AGENT": ""})
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("this session's own account", p.stderr)

    def test_nothing_usable_exits_3(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        os.makedirs(f"{home}/.cache/delegate")
        with open(f"{home}/.cache/delegate/readings.json", "w") as f:
            json.dump({"codex:work": {"at": time.time(), "pools": "logged out: a run failed",
                                      "hold_until": time.time() + 3600}}, f)
        empty = tempfile.mkdtemp()  # no CLI to probe: nothing here may reach a real account
        self.addCleanup(shutil.rmtree, empty)
        p = self.run_cli("run", "--group", "work", "--prompt", "x",
                         env={"HOME": home, "PATH": empty, "ANTHROPIC_VERTEX_PROJECT_ID": "", "AGENT_DATA_GROUP": ""})
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("built-in subagents", p.stderr)
        self.assertNotIn("--group personal", p.stderr)

    def test_no_cli_installed_exits_3_at_once_with_the_reason(self):
        home, empty = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(shutil.rmtree, empty)
        os.makedirs(f"{home}/.local/share/laptop-setup")
        with open(f"{home}/.local/share/laptop-setup/machine.json", "w") as f:
            json.dump({"profile": "personal"}, f)
        start = time.time()
        for group in ("personal", "work"):
            p = self.run_cli("run", "--group", group, "--prompt", "x",
                             env={"HOME": home, "PATH": empty, "ANTHROPIC_VERTEX_PROJECT_ID": "proj", "AGENT_DATA_GROUP": ""})
            self.assertEqual(p.returncode, 3, p.stderr)
            self.assertIn("not found on PATH", p.stderr)
            self.assertNotIn("FileNotFoundError", p.stderr)
            self.assertIn("built-in subagents", p.stderr)
        self.assertLess(time.time() - start, 20)

    def test_a_read_only_in_place_run_with_only_agy_usable_says_agy_was_left_out(self):
        home, bindir = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(shutil.rmtree, bindir)
        for tool in ("agy", "claude", "codex"):  # present, so no reading depends on a real account
            with open(f"{bindir}/{tool}", "w") as f:
                f.write("#!/bin/sh\nexit 1\n")
            os.chmod(f"{bindir}/{tool}", 0o755)
        os.makedirs(f"{home}/.cache/delegate")
        far = time.time() + 3600
        with open(f"{home}/.cache/delegate/readings.json", "w") as f:  # everything but agy is logged out
            json.dump({"codex:personal": {"at": time.time(), "pools": "logged out: x", "hold_until": far},
                       "claude:personal": {"at": time.time(), "pools": "logged out: x", "hold_until": far},
                       "agy-claude:personal": {"at": time.time(), "pools": "logged out: x", "hold_until": far},
                       "agy:personal": {"at": time.time(), "pools": [], "hold_until": far}}, f)
        p = self.run_cli("run", "--group", "personal", "--in-place", "--prompt", "x",
                         env={"HOME": home, "PATH": bindir, "AGENT_DATA_GROUP": ""})
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("left out (agy has no read-only mode)", p.stderr)

    def why(self, group, **kw):
        return cli.refusal_why(cli.explain(group, NOW, **kw), NOW)

    def test_nothing_picked_says_why_an_account_was_left_out(self):
        saved = b.rows, b.machine_profile, b.caller
        self.addCleanup(lambda: (setattr(b, "rows", saved[0]), setattr(b, "machine_profile", saved[1]),
                                 setattr(b, "caller", saved[2])))
        b.machine_profile = lambda: "personal"
        b.caller = lambda: ("claude", "claude:personal")
        asked = []
        b.rows = lambda targets, now, *a, **k: asked.extend(targets) or [
            row(t, "unread: a shared account is read only when a run is about to use it"
                if t == "claude:personal2" else "blocked: out") for t in targets]
        why = self.why("open", exclude_agy=True, write=True)
        self.assertIn("claude:personal2: left out", why)
        self.assertIn("another person's account", why)
        self.assertNotIn("unread", why)
        self.assertIn("agy:personal: left out (agy has no read-only mode)", why)
        self.assertIn("claude:personal: left out (this session's own account)", why)
        self.assertIn("codex:personal: blocked: out", why)
        self.assertIn("agy:personal2: left out", why)  # no owner-first rule: only when named
        self.assertEqual(set(asked), {"codex:personal", "codex:work", "claude:work"})  # nothing left out is read
        del asked[:]
        plain = self.why("personal")
        self.assertNotIn("claude:personal2: left out", plain)
        self.assertNotIn("agy has no read-only mode", plain)
        self.assertIn("claude:personal: left out (this session's own account)", plain)
        self.assertNotIn("claude:personal", asked)

    def test_a_shared_account_is_started_only_by_delegate_run(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        os.makedirs(f"{home}/.local/share/laptop-setup")
        with open(f"{home}/.local/share/laptop-setup/machine.json", "w") as f:
            f.write('{"profile": "personal"}')
        env = {k: v for k, v in os.environ.items() if k not in ("DELEGATE_SHARED_OK", "DELEGATE_DEPTH")}
        for t in ("claude:personal2", "codex:personal2"):
            p = subprocess.run(["bash", os.path.join(SCRIPTS, "delegate.sh"), t, "/dev/null"],
                               capture_output=True, text=True, env={**env, "HOME": home})
            self.assertEqual(p.returncode, 2, (t, p.stderr))
            self.assertIn("started only by `delegate run`", p.stderr)

    def test_another_persons_account_one_run_at_a_time(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        os.makedirs(f"{home}/.local/share/laptop-setup")
        with open(f"{home}/.local/share/laptop-setup/machine.json", "w") as f:
            f.write('{"profile": "personal"}')
        stub = tempfile.mkdtemp()  # agy needs a working bubblewrap, which this machine may not have
        self.addCleanup(shutil.rmtree, stub)
        with open(f"{stub}/bwrap", "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(f"{stub}/bwrap", 0o755)
        p = self.run_cli("run", "--group", "personal", "--target", "agy:personal2", "--target", "agy:personal2",
                         "--prompt", "x", env={"HOME": home, "PATH": f"{stub}:{os.environ['PATH']}"})
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("one run at a time", p.stderr)

    def test_agy_is_not_picked_in_a_snapshot_where_bubblewrap_does_not_work(self):
        stub = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, stub)
        for tool in ("bwrap", "sandbox-exec"):  # whichever box this platform picks does not work
            with open(f"{stub}/{tool}", "w") as f:
                f.write("#!/bin/sh\nexit 1\n")
            os.chmod(f"{stub}/{tool}", 0o755)
        p = self.run_cli("run", "--group", "personal", "--target", "agy:personal", "--prompt", "x",
                         env={"PATH": f"{stub}:{os.environ['PATH']}"})
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("needs bubblewrap", p.stderr)

    def test_the_reason_for_leaving_agy_out_names_bubblewrap_when_that_is_why(self):
        self.assertIn("needs bubblewrap", self.why("personal", exclude_agy=True, no_box=True))
        self.assertIn("no read-only mode", self.why("personal", exclude_agy=True))

    def test_write_needs_in_place_and_agy_cannot_be_read_only_in_place(self):
        p = self.run_cli("run", "--group", "personal", "--write", "--prompt", "x")
        self.assertIn("--write needs --in-place", p.stderr)
        p = self.run_cli("run", "--group", "personal", "--in-place", "--target", "agy:personal", "--prompt", "x")
        self.assertIn("agy cannot run read-only", p.stderr)


class Wait(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        with open(f"{self.dir}/plan.json", "w") as f:
            json.dump({"targets": ["agy:personal", "codex:personal"], "started": 0}, f)
        with open(f"{self.dir}/1.status", "w") as f:
            json.dump({"target": "agy:personal", "ok": True, "line": "x/1.md 3B VERDICT: ok"}, f)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def wait(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            cli.cmd_wait(self.dir, 0)
        return e.exception.code, out.getvalue()

    def test_only_a_real_run_with_a_valid_plan_can_trigger_cleanup(self):
        plan = {"targets": ["agy:personal"], "started": 0, "pid": 99999999, "group": "open"}
        with tempfile.TemporaryDirectory() as root, unittest.mock.patch.object(cli, "RUNS", root):
            root = os.path.realpath(root)
            run = f"{root}/20261202T170000-abc123"
            os.makedirs(f"{run}/src")
            link = f"{root}/20261202T170000-abc124"
            os.symlink(run, link)
            for path, data in [(run, []), (run, {}),
                               (run, dict(plan, targets=["unknown"])), (run, dict(plan, pid=-1)),
                               (run, dict(plan, started="bad")), (link, plan)]:
                with self.subTest(path=path, plan=data), contextlib.redirect_stderr(io.StringIO()), \
                        unittest.mock.patch.object(cli, "child_pids", return_value=[]) as children:
                    cli.write_json(f"{path}/plan.json", data)
                    with self.assertRaises(SystemExit) as e:
                        cli.cmd_wait(path, 0)
                    self.assertEqual(e.exception.code, 2)
                    children.assert_not_called()
                    self.assertTrue(os.path.isdir(f"{run}/src"))
                    self.assertFalse(os.path.exists(f"{path}/done"))
            cli.write_json(f"{self.dir}/plan.json", plan)
            with unittest.mock.patch.object(cli, "child_pids", return_value=[]) as children:
                self.wait()
                children.assert_not_called()
                self.assertFalse(os.path.exists(f"{self.dir}/done"))
            cli.write_json(f"{run}/plan.json", plan)
            with unittest.mock.patch.object(cli, "alive", return_value=False), self.assertRaises(SystemExit) as e:
                cli.cmd_wait(run, 0)
            self.assertEqual(e.exception.code, 1)
            self.assertTrue(os.path.isdir(f"{run}/src"), "keep edits of a started run")
            self.assertTrue(os.path.isfile(f"{run}/done"))

    def test_a_folder_that_is_not_there_ends_the_wait_at_once(self):
        started = time.time()
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as e:
            cli.cmd_wait(self.dir + "-missing", 10)
        self.assertEqual(e.exception.code, 2)
        self.assertIn("no run folder", err.getvalue())
        self.assertLess(time.time() - started, 5)

    def test_a_folder_that_is_not_a_run_ends_the_wait_at_once(self):
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other)
        started = time.time()
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as e:
            cli.cmd_wait(other, 600)
        self.assertEqual(e.exception.code, 2)
        self.assertIn("not a delegate run directory", err.getvalue())
        self.assertLess(time.time() - started, 5)

    def test_still_running_is_124_with_partial_results(self):
        code, out = self.wait()
        self.assertEqual(code, 124)
        self.assertIn("VERDICT: ok", out)
        self.assertIn("running", out)

    def test_a_failed_run_with_no_other_target_says_where_to_go(self):
        with open(f"{self.dir}/2.status", "w") as f:
            json.dump({"target": "codex:personal", "ok": False, "line": "FAIL codex:personal: hit your limit",
                       "hint": "no other usable target: use your built-in subagents (the Agent tool)"}, f)
        open(f"{self.dir}/done", "w").close()
        code, out = self.wait()
        self.assertEqual(code, 1)
        self.assertIn("(no other usable target: use your built-in subagents", out)

    def test_a_supervisor_that_died_at_once_points_to_its_log(self):
        done = subprocess.Popen(["true"])
        done.wait()
        with open(f"{self.dir}/plan.json", "w") as f:
            json.dump({"targets": ["agy:personal", "codex:personal"], "started": 0, "pid": done.pid}, f)
        with open(f"{self.dir}/supervisor.log", "w") as f:
            f.write("delegate: plan.json has an unknown content class\n")
        code, out = self.wait()
        self.assertEqual(code, 1)
        self.assertIn(f"the run was killed (see {os.path.realpath(self.dir)}/supervisor.log)", out)

    def test_status_is_the_command_that_answers_at_once(self):
        env = {k: v for k, v in os.environ.items() if k != "DELEGATE_DEPTH"}
        p = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), "status", self.dir],
                           capture_output=True, text=True, env=env, cwd=tempfile.gettempdir(), timeout=60)  # wait: 300 s
        self.assertEqual(p.returncode, 124, p.stderr)

    def test_finished_exit_reflects_failures(self):
        with open(f"{self.dir}/2.status", "w") as f:
            json.dump({"target": "codex:personal", "ok": False, "line": "FAIL codex:personal: quota"}, f)
        open(f"{self.dir}/done", "w").close()
        self.assertEqual(self.wait()[0], 1)
        with open(f"{self.dir}/2.status", "w") as f:
            json.dump({"target": "codex:personal", "ok": True, "line": "y"}, f)
        self.assertEqual(self.wait()[0], 0)

    def test_verdict_and_failure_classes(self):
        with open(f"{self.dir}/a.md", "w") as f:
            f.write("thinking...\n**VERDICT: `REAL`**\n")
        self.assertEqual(cli.verdict_of(f"{self.dir}/a.md"), "VERDICT: REAL")
        self.assertEqual(cli.fail_class("FAIL agy:personal: Authentication required"), "logged out")
        self.assertEqual(cli.fail_class("FAIL codex:personal: You have hit your limit"), "quota")

    def test_a_question_back_is_not_an_answer(self):
        for text, asked in (("I need to use Bash to read the repository. May I proceed?\n", True),
                            ("VERDICT: REAL\nWhy was it ever allowed?\n", False),
                            ("Four.\n", False),
                            ("A long review. " * 40 + "Should this be split?\n", False)):
            with open(f"{self.dir}/a.md", "w") as f:
                f.write(text)
            self.assertEqual(cli.only_asked(f"{self.dir}/a.md"), asked, text[:40])
        self.assertEqual(cli.fail_class("FAIL claude:work: no answer, only a question (1.md)"), "no answer")


class SharedReads(unittest.TestCase):
    """Every read of another person's account is a real request on it: as few as possible, never changing which account is picked."""
    def setUp(self):
        self.saved = b.rows, b.caller, b.machine_profile, cli.slot_held, b.spare_possible, cli.shared_ok, b.load_cache
        self.addCleanup(lambda: (setattr(b, "rows", self.saved[0]), setattr(b, "caller", self.saved[1]),
                                 setattr(b, "machine_profile", self.saved[2]), setattr(cli, "slot_held", self.saved[3]),
                                 setattr(b, "spare_possible", self.saved[4]), setattr(cli, "shared_ok", self.saved[5]),
                                 setattr(b, "load_cache", self.saved[6])))
        b.caller = lambda: ("claude", "claude:personal")
        b.machine_profile = lambda: "personal"
        cli.slot_held = lambda t, k=0: False
        b.spare_possible = lambda t, c, now, *a: False
        self.reads, self.cache, self.verdicts = [], {}, {}
        cli.shared_ok = lambda t, now, *a, **k: self.reads.append(t) or (True, "ok")
        b.load_cache = lambda: self.cache
        b.rows = lambda targets, now, *a, **k: [row(t, self.verdicts.get(t, "ok")) for t in targets]

    def test_rows_get_the_reuse_age_a_pick_and_a_run_may_use(self):
        got = []
        b.rows = lambda targets, now, *a, **k: got.append(k) or [row("claude:personal2", "spare")]
        cli.shared_ok = self.saved[5]
        self.assertEqual(cli.shared_ok("claude:personal2", NOW), (True, "spare"))
        self.assertEqual(got[-1], {"probe_shared": ["claude:personal2"], "reuse": b.SHARED_PROBE_MAX_AGE})
        self.assertTrue(cli.owner_ok("claude:personal2", NOW)[0])
        self.assertEqual(got[-1], {"probe_shared": ["claude:personal2"], "reuse": b.SHARED_RUN_REUSE})
        self.assertEqual(b.SHARED_RUN_REUSE, 30)

    def test_owner_ok_judges_the_owner_first_verdict(self):
        cli.shared_ok = self.saved[5]
        for verdict, ok in (("spare", True), ("ok", True), ("stale", False), ("blocked", False), ("hold", False)):
            b.rows = lambda targets, now, *a, **k: [row("claude:personal2", verdict, why="owner active")]
            self.assertEqual(cli.owner_ok("claude:personal2", NOW)[0], ok, verdict)
        self.assertEqual(cli.owner_ok("claude:personal2", NOW)[1], "owner active")
        asked = []  # an account that is another person's but has no shared slot: always read afresh, ok only when "ok"
        b.rows = lambda targets, now, *a, **k: asked.append(k) or [row("codex:personal", "spare")]
        self.assertFalse(cli.owner_ok("codex:personal", NOW)[0])
        self.assertEqual(asked, [{"refresh": "run"}])
        b.rows = lambda targets, now, *a, **k: [row("codex:personal", "ok")]
        self.assertTrue(cli.owner_ok("codex:personal", NOW)[0])

    def first(self, group, careful=False):
        return cli.first_tier(group, NOW, careful=careful)

    def test_a_spare_shared_account_leads_work_content_though_the_work_accounts_are_metered(self):
        self.verdicts = {t: "metered" for t in ("claude:work", "codex:work")}
        t = "claude:personal2"
        b.spare_possible = self.saved[4]  # the real rule, judged from the reading the read below leaves in the cache
        self.addCleanup(setattr, b, "unmade", b.unmade)
        b.unmade = lambda t: t == "codex:personal2"  # ~/.claude-per2 exists on this machine
        week = b.Pool("week", 90.0, b.WEEK, NOW + timedelta(days=1))  # 10% used with a day to go: on the even line
        cli.shared_ok = lambda t, now, *a, **k: self.reads.append(t) or self.cache.update(
            {t: {"at": NOW.timestamp(), "pools": b.to_json([week]), "by_run": True}}) or (True, "spare")
        self.assertEqual(self.first("open"), [t])
        self.assertEqual(self.reads, [t], "read once to learn its week")

    def test_the_shared_account_is_read_for_its_rank_in_a_personal_group_and_never_for_a_careful_run(self):
        self.first("open")
        self.assertEqual(self.reads, ["claude:personal2"])
        self.reads.clear()
        self.first("open", careful=True)
        self.first("open", careful=True)
        self.assertEqual(self.reads, [])

    def test_a_login_problem_is_not_read_again_but_a_failed_read_is(self):
        self.verdicts = {t: "-" for t in ("claude:work", "codex:work")}
        t = "claude:personal2"
        self.cache[t] = {"at": 0, "pools": "logged out: start a session in that profile and run /login"}
        self.first("open")
        self.assertEqual(self.reads, [])
        self.cache[t] = {"at": 0, "pools": "error: TimeoutError"}
        self.first("open")
        self.assertEqual(self.reads, [t])
        self.reads.clear()
        self.cache[t] = {"at": NOW.timestamp() - 60, "pools": "error: TimeoutError"}  # read a minute ago: not again yet
        self.first("open")
        self.assertEqual(self.reads, [])


class Stop(unittest.TestCase):
    """What a stopped or killed run does to its tool, on real processes."""

    def child(self, script):
        """bash in a session of its own, as run_one starts delegate.sh, once it has said it is ready."""
        p = subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE, start_new_session=True)

        def end():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            p.stdout.close()
        self.addCleanup(end)
        self.assertEqual(p.stdout.readline(), b"ready\n")
        threading.Thread(target=p.wait, daemon=True).start()  # the supervisor's threads wait for their children
        return p.pid

    def test_a_stop_ends_the_tool_with_what_it_started(self):
        pid = self.child("sleep 60 & echo ready; wait")
        self.assertTrue(cli.group_alive(pid))
        start = time.monotonic()
        cli.kill_sessions([pid], grace=30)
        self.assertLess(time.monotonic() - start, 20, "it returns when they are gone, not at the end of the grace")
        self.assertFalse(cli.group_alive(pid))

    def test_a_stop_waits_for_a_tool_that_is_still_ending_but_not_for_ever(self):
        slow = self.child("trap 'sleep 0.5; exit' TERM; echo ready; while :; do sleep 0.1; done")
        cli.kill_sessions([slow], grace=30)
        self.assertFalse(cli.group_alive(slow))
        deaf = self.child("trap '' TERM; echo ready; while :; do sleep 0.1; done")
        start = time.monotonic()
        cli.kill_sessions([deaf], grace=0.5)
        waited = time.monotonic() - start
        self.assertTrue(cli.group_alive(deaf))
        self.assertTrue(0.5 <= waited < 10, f"it waited the grace out and no longer: {waited:.2f} s")


class Sweep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        patch = unittest.mock.patch.object(cli, "RUNS", self.tmp)
        patch.start()
        self.addCleanup(patch.stop)
        self.killed = []
        patch = unittest.mock.patch.object(cli, "kill_sessions", self.killed.append)
        patch.start()
        self.addCleanup(patch.stop)
        done = subprocess.Popen(["true"])
        done.wait()
        self.dead_pid = done.pid

    def run_dir(self, name, age_days=0, src=True, plan=None, done=False):
        d = f"{self.tmp}/{name}"
        os.makedirs(f"{d}/src" if src else d)
        with open(f"{d}/result.md", "w") as f:
            f.write("VERDICT: ok\n")
        if plan is not None or done:
            cli.write_json(f"{d}/plan.json", plan or {})
        if done:
            open(f"{d}/done", "w").close()
        old = time.time() - age_days * 86400
        os.utime(d, (old, old))
        return d

    def test_a_week_old_run_goes_whole_a_finished_one_keeps_uncaptured_edits(self):
        live = self.run_dir("live", age_days=8, plan={"kind": "audit", "by": os.getpid()})
        old = self.run_dir("old", age_days=8, done=True)
        finished = self.run_dir("finished", age_days=1, done=True)
        cli.sweep()
        self.assertTrue(os.path.exists(f"{live}/plan.json"))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(f"{finished}/result.md"))  # the answer stays for its week
        self.assertTrue(os.path.exists(f"{finished}/src"))

    def test_without_proc_a_reused_pid_keeps_an_old_audit_only_while_a_lock_is_held(self):
        target = "claude:personal"
        started = time.time() - 9 * 86400
        d = self.run_dir("audit", plan={"kind": "audit", "targets": [target], "started": started, "pid": os.getpid()})
        isdir = os.path.isdir
        with open(f"{d}/supervisor.log", "w") as log, open(f"{d}/1.audit", "w") as worker, \
                unittest.mock.patch.object(os.path, "isdir", lambda path: path != "/proc/self" and isdir(path)):
            os.utime(d, (started, started))
            for lock in (log, worker):
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(cli.audits_in_flight(target), [started])
                cli.sweep()
                self.assertTrue(os.path.exists(d))
                fcntl.flock(lock, fcntl.LOCK_UN)
            self.assertFalse(cli.alive(d))
            self.assertEqual(cli.audits_in_flight(target), [])
            cli.sweep()
            self.assertFalse(os.path.exists(d))

    def test_only_a_killed_runs_snapshot_is_marked_for_recovery(self):
        killed = self.run_dir("killed", plan={"pid": self.dead_pid})
        starting = self.run_dir("starting")  # no plan yet
        live = self.run_dir("live", plan={"pid": os.getpid()})
        with unittest.mock.patch.object(cli, "is_supervisor", lambda pid, rundir, *a: pid == os.getpid()):
            cli.sweep()
        self.assertTrue(os.path.exists(f"{killed}/src"))
        self.assertTrue(os.path.exists(f"{killed}/patch-failed"))
        self.assertTrue(os.path.exists(f"{starting}/src"))
        self.assertTrue(os.path.exists(f"{live}/src"))
        self.assertEqual(self.killed, [[]], "children of the dead run only, none left here")

    def test_a_launcher_killed_after_spawn_leaves_the_snapshot_and_slot_for_the_supervisor(self):
        target = "claude:personal2"
        started = time.time()
        d = self.run_dir("starting", plan={"by": self.dead_pid, "started": started, "targets": [target], "group": "open"})
        # Only the supervisor's copy of the log is still open after the launcher dies.
        with open(f"{d}/supervisor.log", "w") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            with subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=log) as child:
                log.close()
                try:
                    cli.sweep()
                    self.assertTrue(os.path.isdir(f"{d}/src"))
                    self.assertEqual(self.killed, [])
                    self.assertEqual(cli.pending(target), [started])
                finally:
                    child.stdin.close()
        self.assertFalse(cli.alive(d), "the supervisor died before publishing its pid")

        with unittest.mock.patch.object(cli.signal, "signal", side_effect=RuntimeError("before workers")), \
                self.assertRaisesRegex(RuntimeError, "before workers"):
            cli.cmd_supervise(d)
        with open(f"{d}/plan.json") as f:
            self.assertEqual(json.load(f)["pid"], os.getpid())

    def test_a_run_whose_run_command_was_killed_before_its_supervisor_started_is_not_alive(self):
        killed = self.run_dir("killed", plan={"by": self.dead_pid, "started": time.time()})
        starting = self.run_dir("starting", plan={"by": os.getpid(), "started": time.time()})
        reused = self.run_dir("reused", plan={"by": os.getpid(), "by_start": 1, "started": time.time()})
        with unittest.mock.patch.object(cli, "proc_start", lambda pid: 2):
            self.assertFalse(cli.alive(killed))
            self.assertTrue(cli.alive(starting))
            self.assertFalse(cli.alive(reused), "that pid is another process now")
            cli.sweep()
        self.assertFalse(os.path.exists(f"{killed}/src"), "the snapshot of a run that never started is dropped")
        self.assertTrue(os.path.exists(f"{starting}/src"))

    def test_status_before_sweep_drops_only_a_never_started_runs_snapshot(self):
        base = {"by": self.dead_pid, "started": time.time(), "targets": ["claude:personal2"]}
        never = self.run_dir("20261202T170000-abc123", plan=base)
        published = self.run_dir("20261202T170000-abc124", plan={**base, "pid": self.dead_pid})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cli.report(never)
            cli.report(published)
        self.assertFalse(os.path.exists(f"{never}/src"))
        self.assertFalse(os.path.exists(f"{never}/patch-failed"))
        self.assertTrue(os.path.exists(f"{published}/src"), "a started run's edits are never dropped unsaved")

    def test_status_of_a_directory_outside_the_runs_never_deletes_its_sources(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside)
        os.makedirs(f"{outside}/src")
        cli.write_json(f"{outside}/plan.json", {"by": self.dead_pid, "started": time.time(), "targets": []})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cli.report(outside)
        self.assertTrue(os.path.isdir(f"{outside}/src"))

    def test_a_run_with_no_snapshot_is_left_and_stray_files_do_not_stop_the_sweep(self):
        plain = self.run_dir("plain", src=False, plan={"pid": self.dead_pid})
        with open(f"{self.tmp}/stray.txt", "w") as f:
            f.write("x")
        os.utime(f"{self.tmp}/stray.txt", (1, 1))
        later = self.run_dir("later", age_days=9)
        cli.sweep()
        self.assertTrue(os.path.exists(plain))
        self.assertFalse(os.path.exists(later))


class RunOne(unittest.TestCase):
    """run_one against a stand-in delegate.sh: how each way a run can end is reported and classified."""
    SCRIPT = """#!/bin/bash
out=$3
case "$FAKE_MODE" in
  ok) printf 'VERDICT: fine\\n' > "$out"; echo "delegate-model: m1" ;;
  scratch) mkdir -p "$out.tmp/clone"; printf 'VERDICT: fine\\n' > "$out" ;;
  shared) printf "VERDICT: shared=$DELEGATE_SHARED_OK\\n" > "$out" ;;
  snap) printf "VERDICT: snapshot=${DELEGATE_SNAPSHOT-unset}\\n" > "$out" ;;
  quota) echo "FAIL $1: limit reached [ERROR: You have hit your limit] ...delegate: codex x exited 1" >&2; exit 1 ;;
  timeout) echo "FAIL $1: delegate: codex x exited 124" >&2; exit 1 ;;
  signin) echo "signin failed: $1 (ERROR: 401 Unauthorized)" >&2; exit 1 ;;
  scheduled) printf "VERDICT: scheduled=${DELEGATE_SCHEDULED-unset}\\n" > "$out" ;;
  timeout_env) printf "VERDICT: timeout=${DELEGATE_TIMEOUT-unset}\\n" > "$out" ;;
  kind) printf "VERDICT: tier=${DELEGATE_TIER-unset} effort=${DELEGATE_EFFORT-unset}\\n" > "$out" ;;
  question) printf 'Shall I go ahead?\\n' > "$out" ;;
  silent) exit 3 ;;
esac
"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        with open(f"{self.tmp}/delegate.sh", "w") as f:
            f.write(self.SCRIPT)
        # slot_held and leases_active read this machine's real slots and leases: a delegated run holding claude:personal2
        # made two tests here fail with "busy with another delegated run"
        for name, val in (("HERE", self.tmp), ("take_slot", None), ("owner_ok", None),
                          ("slot_held", lambda t, k=0: False), ("leases_active", lambda t, now=None: [])):
            patch = unittest.mock.patch.object(cli, name, val)
            patch.start()
            self.addCleanup(patch.stop)
        patch = unittest.mock.patch.object(b, "load_cache", lambda: {})
        patch.start()
        self.addCleanup(patch.stop)
        patch = unittest.mock.patch.object(b, "rows", lambda ts, now, *a, **k: [{"target": t, "verdict": "ok", "why": ""} for t in ts])
        patch.start()  # the anchor's floor is read as its run starts: not a real quota request here
        self.addCleanup(patch.stop)
        self.rundir = f"{self.tmp}/run"
        os.makedirs(self.rundir)
        self.plan = {"chain": False, "targets": ["claude:personal"], "write": False, "workdir": self.tmp,
                     "keep_model": True, "group": "open"}
        self.slot = None

    def test_web_off_and_the_guard_reach_delegate_sh_from_the_plan_alone(self):
        with open(f"{self.tmp}/delegate.sh", "w") as f:
            f.write('#!/bin/bash\nprintf "VERDICT: web=${DELEGATE_WEB-unset} guard=${DELEGATE_GUARD-unset}\\n" >"$3"\n')
        inherited = {"DELEGATE_WEB": "off", "DELEGATE_GUARD": "/inherited"}
        for plan, want in (({}, "web=unset guard=unset"), ({"web_off": True, "guard": "/g"}, "web=off guard=/g")):
            self.plan.update(plan)
            with unittest.mock.patch.dict(os.environ, inherited):
                res = self.run_one("ok")
            self.assertTrue(res["ok"], res)
            self.assertIn(want, res["line"])

    def test_confinement_reaches_delegate_sh_from_the_plan_alone(self):
        with open(f"{self.tmp}/delegate.sh", "w") as f:
            f.write('#!/bin/bash\nprintf "VERDICT: c=${DELEGATE_CONFINE-unset} r=${DELEGATE_ALLOW_READ-unset} '
                    'w=${DELEGATE_ALLOW_WRITE-unset}\\n" >"$3"\n')
        inherited = {"DELEGATE_CONFINE": "1", "DELEGATE_ALLOW_READ": "/inherited", "DELEGATE_ALLOW_WRITE": "/inherited"}
        for plan, want in (({}, "c=unset r=unset w=unset"),
                           ({"confine": True, "allow_read": ["/a"], "allow_write": ["/b"]}, "c=1 r=/a w=/b")):
            self.plan.update(plan)
            with unittest.mock.patch.dict(os.environ, inherited):
                res = self.run_one("ok")
            self.assertTrue(res["ok"], res)
            self.assertIn(want, res["line"])

    def run_one(self, mode, target="claude:personal"):
        with unittest.mock.patch.dict(os.environ, {"FAKE_MODE": mode}):
            return cli.run_one(self.rundir, 1, target, f"{self.rundir}/prompt.md", {**self.plan, "targets": [target]})

    def test_an_answer_reports_its_file_verdict_and_model(self):
        res = self.run_one("ok")
        self.assertTrue(res["ok"])
        self.assertEqual(res["model"], "m1")
        self.assertEqual(res["line"], f"{self.rundir}/1.md 14B VERDICT: fine")
        self.assertEqual(os.listdir(self.rundir), ["1.md"], "no pid file is left")

    def test_a_scheduled_call_keeps_its_mark_and_a_late_step_never_starts_another_persons_account(self):
        """A chain step or retry re-picks later in a supervisor: the mark reaches the child, and run_one still refuses one."""
        with unittest.mock.patch.dict(os.environ, {"DELEGATE_SCHEDULED": "1"}):
            got = self.run_one("scheduled")
            refused = self.run_one("ok", "claude:personal2")
        self.assertTrue(got["ok"], got)
        self.assertTrue(got["line"].endswith("VERDICT: scheduled=1"), got["line"])
        self.assertFalse(refused["ok"])
        self.assertIn("not available here", refused["line"])

    def test_only_a_snapshot_run_is_marked_as_one(self):
        """delegate.sh lets a child write (and run any command) only where the copy is thrown away."""
        os.makedirs(f"{self.rundir}/src/sub")
        self.plan["workdir"] = f"{self.rundir}/src"
        self.assertIn(f"snapshot={self.rundir}/src\n", self.run_one("snap")["line"] + "\n")
        self.plan["workdir"] = f"{self.rundir}/src/sub"  # a subdirectory of the caller's repository: still the root
        self.assertIn(f"snapshot={self.rundir}/src\n", self.run_one("snap")["line"] + "\n")
        self.plan["workdir"] = self.tmp  # in place: the caller's own directory
        self.assertIn("snapshot=unset", self.run_one("snap")["line"])
        with unittest.mock.patch.dict(os.environ, {"DELEGATE_SNAPSHOT": "1"}):  # never inherited from the caller
            self.assertIn("snapshot=unset", self.run_one("snap")["line"])

    def test_the_runs_tier_and_effort_reach_delegate_sh(self):
        self.plan.update(tier="top", effort="high")
        self.assertIn("tier=top effort=high", self.run_one("kind")["line"])
        with unittest.mock.patch.dict(os.environ, {"DELEGATE_TIER": "cheap"}):  # the caller's own tier is never used
            self.assertIn("tier=top effort=high", self.run_one("kind")["line"])
            del self.plan["tier"]
            self.assertIn("tier=unset", self.run_one("kind")["line"])

    def test_an_automatic_run_on_a_work_account_the_phase_does_not_route_to_fails_but_a_named_one_runs(self):
        with unittest.mock.patch.object(b, "WORK_POOL_FILE", f"{self.tmp}/none.json"):  # the shipped rule: phase 1, codex:work only
            res = self.run_one("ok", "claude:work")
            self.assertFalse(res["ok"])
            self.assertIn("not routed to in this phase", res["line"])
            self.plan["named"] = True
            self.assertTrue(self.run_one("ok", "claude:work")["ok"], "a script that names it still runs")
            del self.plan["named"]
            self.assertTrue(self.run_one("ok", "codex:work")["ok"])

    def test_a_codex_write_runs_scratch_is_removed(self):
        self.assertTrue(self.run_one("scratch")["ok"])
        self.assertFalse(os.path.exists(f"{self.rundir}/1.md.tmp"))

    def test_each_failure_is_told_apart_by_its_line(self):
        for mode, cls in (("quota", "quota"), ("timeout", "timeout"), ("signin", "logged out")):
            res = self.run_one(mode)
            self.assertFalse(res["ok"], mode)
            self.assertEqual(cli.fail_class(res["line"]), cls, res["line"])
        res = self.run_one("silent")  # a run that failed without a word
        self.assertEqual((res["ok"], res["line"]), (False, "FAIL claude:personal: exit 3"))
        self.assertEqual(cli.fail_class(res["line"]), "other")
        res = self.run_one("question")  # an answer that is only a question is no answer
        self.assertFalse(res["ok"])
        self.assertEqual(cli.fail_class(res["line"]), "no answer")

    def test_a_target_not_on_this_machine_never_starts(self):
        with unittest.mock.patch.object(b, "available", lambda t: False):
            res = self.run_one("ok")
        self.assertEqual((res["ok"], res["secs"], res["line"]), (False, 0, "FAIL claude:personal: not available here (a work machine, or a scheduled call)"))
        self.assertFalse(os.path.exists(f"{self.rundir}/1.md"))

    def test_a_retried_audit_waits_for_a_reader_to_release_its_lock(self):
        self.plan["kind"] = "audit"
        with open(f"{self.rundir}/1.audit", "a") as reader:
            fcntl.flock(reader, fcntl.LOCK_SH)
            with unittest.mock.patch.object(cli.time, "sleep", lambda delay: reader.close()):
                res = self.run_one("ok")
        self.assertTrue(res["ok"], res)

    def test_a_worker_holds_its_audit_after_the_supervisor_is_killed(self):
        target = "claude:personal"
        self.plan.update(kind="audit", started=time.time())
        with open(f"{self.tmp}/delegate.sh", "w") as f:
            f.write('read -t 15 < "$3.pipe"\n')
        pipe = f"{self.rundir}/1.md.pipe"
        os.mkfifo(pipe)
        control = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, control)
        supervisor = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from test_cli import cli, b
cli.HERE, d, data = sys.argv[2:]
b.available = lambda t: True
b.rows = lambda ts, now: [{"verdict": "ok"}]
plan = json.loads(data)
cli.write_json(f"{d}/plan.json", dict(plan, pid=os.getpid()))
cli.run_one(d, 1, plan["targets"][0], "prompt", plan)
"""
        args = [sys.executable, "-I", "-c", supervisor, HERE, self.tmp, self.rundir, json.dumps(self.plan)]
        with unittest.mock.patch.object(cli, "RUNS", self.tmp), subprocess.Popen(args) as p:
            end = time.time() + 5
            while not os.path.exists(f"{self.rundir}/1.pid") and time.time() < end and p.poll() is None:
                time.sleep(0.01)
            p.kill()
            p.wait()
            self.assertTrue(os.path.exists(f"{self.rundir}/1.pid"))
            try:
                self.assertEqual(cli.audit_hold(target, [], NOW)[1], "busy")
            finally:
                os.write(control, b"done\n")
            end = time.time() + 5
            while cli.audits_in_flight(target) and time.time() < end:
                time.sleep(0.01)
            self.assertEqual(cli.audit_hold(target, [], NOW)[1], "ok")

    def test_a_delayed_shared_audit_checks_the_new_window_without_counting_itself_twice(self):
        t = "claude:personal2"
        self.plan["kind"] = "audit"
        for left in (19, 20):
            lock = open(f"{self.tmp}/slot", "w")
            self.addCleanup(lock.close)
            pools = [b.Pool("5h", left, b.H5, datetime.now(timezone.utc) + timedelta(hours=2))]
            with unittest.mock.patch.object(b, "available", return_value=True), \
                    unittest.mock.patch.object(cli, "take_slot", return_value=lock), \
                    unittest.mock.patch.object(cli, "owner_ok", self.real_owner_ok), \
                    unittest.mock.patch.object(cli, "audits_in_flight", return_value=[time.time()]), \
                    unittest.mock.patch.object(b, "rows", return_value=[{**row(t), "pools": pools}]):
                res = self.run_one("ok", t)
                self.assertEqual(res["ok"], left == 20, res)

    def test_another_persons_account_runs_alone_after_a_fresh_look_and_says_why_it_did_not(self):
        t = "claude:personal2"
        lock = open(f"{self.tmp}/slot", "w")
        self.addCleanup(lambda: lock.closed or lock.close())
        reads = []
        with unittest.mock.patch.object(b, "available", lambda t: True), \
                unittest.mock.patch.object(cli, "owner_ok", lambda t, now, **kw: (True, "")), \
                unittest.mock.patch.object(cli, "take_slot", lambda t, n=1: None):
            res = self.run_one("ok", t)
        self.assertEqual(cli.fail_class(res["line"]), "busy")
        with unittest.mock.patch.object(b, "available", lambda t: True), \
                unittest.mock.patch.object(cli, "take_slot", lambda t, n=1: lock), \
                unittest.mock.patch.object(cli, "owner_ok", lambda t, now, **kw: reads.append(t) or (False, "owner active")):
            res = self.run_one("ok", t)
        self.assertEqual(res["line"], f"FAIL {t}: not started: owner active")
        self.assertEqual(cli.fail_class(res["line"]), "shared")
        self.assertTrue(lock.closed)
        self.assertFalse(os.path.exists(f"{self.rundir}/1.md"))
        lock = open(f"{self.tmp}/slot", "w")
        with unittest.mock.patch.object(b, "available", lambda t: True), \
                unittest.mock.patch.object(cli, "take_slot", lambda t, n=1: lock), \
                unittest.mock.patch.object(cli, "owner_ok", lambda t, now, **kw: (True, "")):
            res = self.run_one("shared", t)
        self.assertTrue(res["ok"])
        self.assertTrue(res["line"].endswith("VERDICT: shared=1"), res["line"])
        self.assertTrue(lock.closed)
        self.assertEqual(reads, [t])

    def test_a_run_admitted_on_a_reset_ends_before_the_reset_expires(self):
        now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
        grace = cli.limits.lookup(cli.limits.KNOBS["KILL_GRACE"])[0]
        why = lapse_why("shared lapse: week 70% used, a usage reset expires in 2h: use each 5h window down to 5% left", 90)
        with unittest.mock.patch.object(cli.b, "reset_lapse", return_value=now + timedelta(minutes=40)):
            self.assertEqual(cli.reset_cut(why, 3600, "claude:personal2", now), 2400 - grace)  # the kill grace too
            self.assertEqual(cli.reset_cut(why, 600, "claude:personal2", now), 600)
            weekly = lapse_why("shared lapse: week 70% used, resets in 2h: use each 5h window down to 5% left", 90)
            self.assertEqual(cli.reset_cut(weekly, 3600, "x", now), 3600)
        with unittest.mock.patch.object(cli.b, "reset_lapse", return_value=now + timedelta(minutes=40)), \
                unittest.mock.patch.dict(os.environ, {"DELEGATE_KILL_GRACE": "90"}):  # delegate.sh honors the override
            self.assertEqual(cli.reset_cut(why, 3600, "claude:personal2", now), 2400 - 90)
        with unittest.mock.patch.object(cli.b, "reset_lapse", return_value=now + timedelta(seconds=10)):
            self.assertEqual(cli.reset_cut(why, 3600, "claude:personal2", now), 0)
        with unittest.mock.patch.object(cli.b, "reset_lapse",
                                        side_effect=lambda t, at: now + timedelta(minutes=30 if at < now else 300)):
            # the admitting reset crossed into its last minutes since: the run still ends before that one
            self.assertEqual(cli.reset_cut(why, 3600, "claude:personal2", now, now - timedelta(seconds=2)), 1800 - grace)
        with unittest.mock.patch.object(cli.b, "reset_lapse", return_value=None):  # declaration removed after admission
            self.assertEqual(cli.reset_cut(why, 3600, "claude:personal2", now), 0)

    def test_run_one_cuts_a_reset_admitted_run_and_refuses_when_the_reset_is_gone(self):
        t = "claude:personal2"
        text = "shared lapse: week 70% used, a usage reset expires in 2h: use each 5h window down to 5% left"
        soon = datetime.now(timezone.utc) + timedelta(minutes=12)
        later = soon + timedelta(hours=5)
        # the expiry the admission check judged, then the one at launch: kept, gone, gone with a later one left
        for judged, then, ran in ((soon, soon, True), (soon, None, False), (soon, later, False)):
            lock = open(f"{self.tmp}/slot", "w")

            def admit(t, now, judged=judged, **kw):
                return True, lapse_why(text, 100, judged)  # as judge() records the expiry it saw

            with unittest.mock.patch.object(b, "available", lambda t: True), \
                    unittest.mock.patch.object(cli, "take_slot", lambda t, n=1: lock), \
                    unittest.mock.patch.object(cli, "held_slots", lambda t: 1), \
                    unittest.mock.patch.object(cli, "committed_burn", lambda t, own, now: 0.0), \
                    unittest.mock.patch.object(cli.b, "reset_lapse", lambda t, now, then=then: then), \
                    unittest.mock.patch.object(cli, "owner_ok", admit):
                res = self.run_one("timeout_env", t)
            self.assertEqual(res["ok"], ran, res["line"])
            if ran:
                secs = int(res["line"].rsplit("timeout=", 1)[1])
                self.assertTrue(0 < secs < 12 * 60, res["line"])  # not the 20 min the window alone allows
            else:
                self.assertIn("declared usage reset it was admitted on", res["line"])

    real_rows, real_owner_ok = staticmethod(b.rows), staticmethod(cli.owner_ok)  # setUp replaces both

    def test_a_reset_run_starts_only_on_the_reset_its_admission_judged(self):
        """The real owner_ok() and judge(), with the declarations changing between one read of them and the next."""
        t = "claude:personal2"
        now = datetime.now(timezone.utc)
        soon, later = now + timedelta(minutes=12), now + timedelta(hours=5)
        pools = [b.Pool("week", 30, b.WEEK, now + timedelta(days=3)), b.Pool("5h", 100, b.H5, now + timedelta(hours=4))]
        real_assess = b.shared_assess
        # What the declarations say at the first read (admission's), the second (the launch check's) and any later one.
        for seq in itertools.product((soon, later), (soon, later, None), (soon, later, None)):
            reads, judged, asked, passed = [], [], [], []

            class Clock(datetime):  # the launch comes two minutes after the admission
                @classmethod
                def now(cls, tz=None, passed=passed):
                    return datetime.now(tz) + sum(passed, timedelta())

            def lapse(target, at, seq=seq, reads=reads, asked=asked):
                asked.append((target, at))
                reads.append(seq[min(len(reads), 2)])
                return reads[-1]

            def assess(p, at, expiry=None, extra=0.0, judged=judged):
                judged.append(expiry)
                return real_assess(p, at, expiry, extra)

            lock = open(f"{self.tmp}/slot", "w")
            self.addCleanup(lock.close)
            inherited = {k: v for k, v in os.environ.items() if k not in ("DELEGATE_KILL_GRACE", "DELEGATE_TIMEOUT")}
            with unittest.mock.patch.dict(os.environ, inherited, clear=True), \
                    unittest.mock.patch.object(b, "available", lambda t: True), \
                    unittest.mock.patch.object(b, "caller", lambda: ("claude", "claude:personal")), \
                    unittest.mock.patch.object(b, "rows", self.real_rows), \
                    unittest.mock.patch.object(b, "readings", lambda ts, *a, **k: {x: (pools, 0) for x in ts}), \
                    unittest.mock.patch.object(b, "reset_lapse", lapse), \
                    unittest.mock.patch.object(b, "reset_extra", lambda t, at: 50.0), \
                    unittest.mock.patch.object(b, "shared_assess", assess), \
                    unittest.mock.patch.object(cli, "owner_ok", self.real_owner_ok), \
                    unittest.mock.patch.object(cli, "take_slot", lambda t, n=1: lock), \
                    unittest.mock.patch.object(cli, "held_slots", lambda t: 1), \
                    unittest.mock.patch.object(cli, "datetime", Clock), \
                    unittest.mock.patch.object(cli, "committed_burn",
                                               lambda t, own, now, passed=passed: passed.append(timedelta(minutes=2)) or 0.0):
                res = self.run_one("timeout_env", t)
            case = (["soon" if x == soon else "later" if x == later else "gone" for x in seq], res["line"])
            self.assertEqual(judged, [seq[0]], case)  # admission judged the first read
            self.assertEqual(res["ok"], seq[1] == seq[0], case)  # and the launch read the declarations again
            self.assertEqual(asked, [(t, asked[0][1])] * 2, case)  # this account, as of the admission
            if res["ok"]:
                secs = int(res["line"].rsplit("timeout=", 1)[1])
                grace = cli.limits.lookup(cli.limits.KNOBS["KILL_GRACE"])[0]
                left = seq[0] - now - sum(passed, timedelta())  # what was left at launch, not at admission
                self.assertLessEqual(secs, int(left.total_seconds()) - grace, case)
            else:
                self.assertIn("declared usage reset it was admitted on", res["line"], case)

    def test_a_minimum_run_above_the_maximum_does_not_refuse_every_run(self):
        """LAPSE_MIN_RUN may be set to 30 and LAPSE_RUN_MAX to 6: a 6-minute run is then the least that starts."""
        with unittest.mock.patch.object(cli, "LAPSE_MIN_RUN", 30), unittest.mock.patch.object(cli, "LAPSE_RUN_MAX", 6):
            cut, why = cli.lapse_cut("claude:personal2", lapse_why("shared lapse: x", 100), datetime.now(timezone.utc), committed=0.0)
        self.assertIsNone(why)
        self.assertEqual(cut, 360)

    def test_a_lapse_run_is_cut_before_the_window_reaches_the_owners_margin(self):
        t = "claude:personal2"
        self.assertEqual(cli.lapse_minutes(lapse_why("shared lapse: x", 13)), 5.0)  # (13 - 5) / 1.6
        self.assertEqual(cli.lapse_minutes(lapse_why("shared lapse: x", 45), 8.0), 20.0)  # another run may still spend 8%
        self.assertIsNone(cli.lapse_minutes("shared lapse: no figure"))
        # 100% left: capped at LAPSE_RUN_MAX (20 min), so a second run can start; 30% left: (30 - 5) / 1.6 min
        for left, ran, timeout in ((13, False, None), (100, True, "1200"), (45, True, "1200"), (30, True, "937")):
            lock = open(f"{self.tmp}/slot", "w")
            with unittest.mock.patch.object(b, "available", lambda t: True), \
                    unittest.mock.patch.object(cli, "take_slot", lambda t, n=1: lock), \
                    unittest.mock.patch.object(cli, "held_slots", lambda t: 1), \
                    unittest.mock.patch.object(cli, "committed_burn", lambda t, own, now: 0.0), \
                    unittest.mock.patch.object(cli, "owner_ok",
                                               lambda t, now, left=left, **kw: (True, lapse_why("shared lapse: x", left))):
                res = self.run_one("timeout_env", t)
            self.assertEqual(res["ok"], ran, res["line"])
            if ran:
                self.assertTrue(res["line"].endswith(f"VERDICT: timeout={timeout}"), res["line"])
            else:
                self.assertIn("room for 5 min above the owner's margin (runs already going may still spend 0% of it), a run needs 6",
                              res["line"])
                self.assertEqual(cli.fail_class(res["line"]), "shared")
                self.assertTrue(lock.closed)

    def test_a_free_slot_does_not_start_a_run_the_window_has_no_room_for(self):
        t = "claude:personal2"
        why = lapse_why("shared lapse: x", 10)  # room for one run, but two others hold slots 1 and 2
        lock = open(f"{self.tmp}/slot", "w")
        with unittest.mock.patch.object(b, "available", lambda t: True), \
                unittest.mock.patch.object(cli, "take_slot", lambda t, n=1: lock), \
                unittest.mock.patch.object(cli, "held_slots", lambda t: 3), \
                unittest.mock.patch.object(cli, "owner_ok", lambda t, now, **kw: (True, why)):
            res = self.run_one("shared", t)
        self.assertEqual(cli.fail_class(res["line"]), "busy")
        self.assertTrue(lock.closed)
        self.assertFalse(os.path.exists(f"{self.rundir}/1.md"))

    def test_lapse_only_starts_a_shared_run_only_in_a_lapse(self):
        t = "claude:personal2"
        self.plan["lapse_only"] = True
        for why, ran in (("spare: on the even line", False), (lapse_why("shared lapse: week resets in 20h"), True)):
            lock = open(f"{self.tmp}/slot", "w")
            with unittest.mock.patch.object(b, "available", lambda t: True), \
                    unittest.mock.patch.object(cli, "take_slot", lambda t, n=1: lock), \
                    unittest.mock.patch.object(cli, "owner_ok", lambda t, now, **kw: (True, why)):
                res = self.run_one("shared", t)
            self.assertEqual(res["ok"], ran, res["line"])
            if not ran:
                self.assertEqual(res["line"], f"FAIL {t}: not started: not in a lapse ({why})")
                self.assertTrue(lock.closed)

    def test_a_stopping_supervisor_starts_nothing(self):
        cli.STOPPING.set()
        self.addCleanup(cli.STOPPING.clear)
        res = self.run_one("ok")
        self.assertEqual((res["ok"], res["line"]), (False, "FAIL claude:personal: run stopped before it started"))


class NudgeParts(NudgeFixture, unittest.TestCase):
    def test_what_is_tight_and_where_there_is_room(self):
        tight, verdict, r, room = cli.nudge_parts(NOW)
        self.assertEqual((verdict, r), ("hold", 0.55))
        self.assertIn("claude:personal week pool is at 33%", tight)
        self.assertIn("4d05h to reset", tight)
        self.assertEqual(room, ["agy:personal (ok), codex:personal 33%, codex:work (metered), claude:work (metered)"])

    def test_room_leaves_out_the_stale_the_unusable_and_the_callers_own(self):
        self.cache["codex:work"]["at"] = NOW.timestamp() - cli.NUDGE_MAX_AGE - 1
        self.verdicts["agy:personal"] = self.verdicts["codex:personal"] = ("blocked", None, "5h")
        self.cache.pop("claude:work")
        self.assertEqual(cli.nudge_parts(NOW)[3], [])

    def test_only_a_behind_pace_own_pool_with_a_good_reading_says_anything(self):
        self.verdicts["claude:personal"] = ("ok", cli.NUDGE_PACE, "week")
        self.assertIsNone(cli.nudge_parts(NOW))
        self.verdicts["claude:personal"] = ("ok", cli.NUDGE_PACE - 0.01, "week")  # ok, but slower than it should
        self.assertIsNotNone(cli.nudge_parts(NOW))
        self.verdicts["claude:personal"] = ("hold", None, "week")
        self.assertIsNotNone(cli.nudge_parts(NOW))
        self.cache["claude:personal"]["pools"] = "error: TimeoutError"  # no pools to judge
        self.assertIsNone(cli.nudge_parts(NOW))
        del self.cache["claude:personal"]
        self.assertIsNone(cli.nudge_parts(NOW))

    def test_only_a_claude_session_on_its_own_account_is_told_about_its_pool(self):
        self.assertIsNotNone(cli.nudge_parts(NOW))
        b.caller = lambda: ("codex", "claude:personal")  # codex in a Claude shell spends the codex pool, not this one
        self.assertIsNone(cli.nudge_parts(NOW))
        b.caller = lambda: ("claude", "claude:personal2")  # another person's account is not "your pool"
        self.cache["claude:personal2"] = self.cache["claude:personal"]
        self.verdicts["claude:personal2"] = ("hold", 0.55, "week")
        self.assertIsNone(cli.nudge_parts(NOW))

    def test_a_limit_with_no_pool_named_gives_judges_reason(self):
        self.verdicts["claude:personal"] = ("blocked", None, "5h window at 5%, under the 25% floor")
        tight = cli.nudge_parts(NOW)[0]
        self.assertEqual(tight, "your claude:personal pool is blocked: 5h window at 5%, under the 25% floor")


class OldPython(unittest.TestCase):
    def test_python_3_9_gets_a_clear_message_not_a_traceback(self):
        code = "import runpy, sys; sys.version_info = (3, 9, 6); runpy.run_path(sys.argv[1], run_name='__main__')"
        r = subprocess.run([sys.executable, "-I", "-c", code, os.path.join(SCRIPTS, "delegate-cli"), "group"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("needs python 3.10 or newer, found 3.9", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
