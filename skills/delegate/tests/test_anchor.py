#!/usr/bin/env python3
"""The anchor reserve: claude:personal (where sessions and the scheduler live) is the LAST account to run out.

Simulated weeks drive the real judge() and pick() with random mixes of accounts, demand and interactive use, and check:
  1. the floor: delegate never starts a run on the anchor when its week is at or below ANCHOR_FLOOR;
  2. last: it never takes the anchor while any other allowed account has room (a usable verdict);
  3. never first to zero: delegate alone never takes the anchor to zero, whatever the demand;
  4. independence: with the anchor at zero, reserved, unreadable or logged out, run/pick choose exactly as if it did not exist;
  5. even pace: under steady demand the other accounts burn down together, and content classes still hold.
"""
import importlib.machinery
import importlib.util
import os
import random
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)
for _k in [k for k in os.environ if k.startswith("DELEGATE_LIMIT")]:
    del os.environ[_k]
os.environ["DELEGATE_LIMITS_FILE"] = os.devnull
os.environ["DELEGATE_RESETS_FILE"] = os.path.join(tempfile.mkdtemp(), "no-resets.json")
_loader = importlib.machinery.SourceFileLoader("delegate_cli", os.path.join(SCRIPTS, "delegate-cli"))
_spec = importlib.util.spec_from_loader("delegate_cli", _loader)
cli = importlib.util.module_from_spec(_spec)
_loader.exec_module(cli)
b = cli.b

START = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)  # a week's start
STEP = timedelta(minutes=30)
STEPS = 7 * 48
ANCHOR = b.ANCHOR
OTHERS = ("codex:personal", "agy:personal", "agy-claude:personal")
ALL = (ANCHOR,) + OTHERS
b.USED_FILE = os.devnull
b.RUNS_DIR = os.devnull  # nor this machine's run history
b.unmade = lambda t: False


def live(w, days_left=4):
    """A world whose clock is the real one (the CLI reads it itself), with its week ending days_left from now."""
    w.now = datetime.now(timezone.utc)
    w.week_end = w.now + timedelta(days=days_left)
    return w


class World:
    """Accounts with a week pool each (percent left) plus a 5h pool; judged by the real b.judge as a cron script (no caller)."""

    def __init__(self, rng, accounts=ALL):
        self.rng, self.now, self.accounts = rng, START, list(accounts)
        self.left = {t: 100.0 for t in self.accounts}
        self.down = {}  # target -> a reading string ("logged out: x"): the account cannot be read
        self.week_end = START + b.WEEK

    def pools(self, t):
        pre = "Claude " if t == "agy-claude:personal" else "Gemini " if t == "agy:personal" else ""
        r5 = random.Random(f"{t}{self.now}")  # per account and moment, so two worlds read the same short window
        return [b.Pool(f"{pre}session 5h", r5.uniform(35, 100), b.H5, self.now + timedelta(hours=r5.uniform(0.5, 5))),
                b.Pool(f"{pre}week", max(self.left[t], 0.0), b.WEEK, self.week_end)]

    def row(self, t):
        if t in self.down:
            return {"target": t, "verdict": self.down[t], "r": None, "why": "", "age": 0, "pools": self.down[t], "own": False}
        pools = self.pools(t)
        v, r, why = b.judge(t, pools, self.now)
        return {"target": t, "verdict": v, "r": r, "why": why, "age": 0, "pools": pools, "own": False}

    def rows(self, targets, now, *a, **k):
        return [self.row(t) for t in targets if t in self.accounts]


class Sim(unittest.TestCase):
    def setUp(self):
        patch = unittest.mock.patch.object(sys, "platform", "linux")  # so left_out keeps agy:personal, which a Mac leaves out
        patch.start()
        self.addCleanup(patch.stop)
        for name, val in (("slot_held", lambda t, k=0: False), ("leases_active", lambda t, now=None: [])):
            patch = unittest.mock.patch.object(cli, name, val)  # not this machine's real slots and leases
            patch.start()
            self.addCleanup(patch.stop)
        self.saved = b.rows, b.caller, b.machine_profile, b.with_models, cli.shared_ok
        b.machine_profile = lambda: "personal"
        b.caller = lambda: ("other", None)  # a timer script: no Claude session, so no account of its own to skip
        b.with_models = lambda rs: rs
        cli.shared_ok = lambda *a, **k: (True, "")

    def tearDown(self):
        b.rows, b.caller, b.machine_profile, b.with_models, cli.shared_ok = self.saved

    def week(self, seed, demand, interactive=0.0, accounts=ALL, check=None):
        """One simulated week: a scheduled run each step with `demand` percent of a week's quota (sometimes), the anchor drained
        by interactive use `interactive` percent per step on average. -> the world and what each pick chose."""
        rng = random.Random(seed)
        w = World(rng, accounts)
        b.rows = w.rows
        log = []
        for i in range(STEPS):
            w.now = START + i * STEP
            if ANCHOR in w.left:
                w.left[ANCHOR] -= rng.uniform(0, 2 * interactive)
                w.left[ANCHOR] = max(w.left[ANCHOR], 0.0)
            if rng.random() < 0.9:
                before = dict(w.left)
                rows = {t: w.row(t) for t in w.accounts}
                got, _ = cli.pick("open", 0, w.now)
                if check:
                    check(w, before, rows, got)
                log.append((w.now, got[0] if got else None))
                if got:
                    w.left[got[0]] = max(w.left[got[0]] - rng.uniform(0.3, 2) * demand, 0.0)
        return w, log

    def test_the_floor_and_last_resort_hold_in_every_simulated_week(self):
        floor = b.ANCHOR_FLOOR

        def check(w, before, rows, got):
            if got and got[0] == ANCHOR:
                self.assertGreater(before[ANCHOR], floor, f"{w.now}: a run took the anchor at {before[ANCHOR]:.1f}% left")
                others = [t for t in w.accounts if t != ANCHOR and rows[t]["verdict"] in cli.USABLE]
                self.assertEqual(others, [], f"{w.now}: the anchor was used while {others} had room")

        for seed in range(40):
            rng = random.Random(1000 + seed)
            demand, interactive = rng.choice((0.4, 1, 2, 4)), rng.choice((0.0, 0.2, 0.6))
            accounts = [ANCHOR] + [t for t in OTHERS if rng.random() < 0.8]
            self.week(seed, demand, interactive, accounts, check)

    def test_delegate_alone_never_takes_the_anchor_to_zero_or_before_the_others(self):
        for seed in range(30):
            for demand in (0.5, 2, 5):  # up to far more work than the accounts hold
                w, log = self.week(seed, demand)
                self.assertGreaterEqual(w.left[ANCHOR], b.ANCHOR_FLOOR - 2 * demand, (seed, demand, w.left))
                self.assertGreater(w.left[ANCHOR], 0, (seed, demand))
                if demand >= 2:  # enough demand to exhaust: the others went first
                    self.assertLessEqual(max(w.left[t] for t in OTHERS), 12, (seed, demand, w.left))

    def test_an_anchor_at_zero_changes_nothing_for_every_other_account(self):
        for seed in range(25):
            rng = random.Random(seed)
            world = World(rng)
            world.now = START + timedelta(hours=rng.uniform(1, 150))
            for t in OTHERS:
                world.left[t] = rng.uniform(0, 100)
            gone = World(random.Random(seed), OTHERS)
            gone.now, gone.left = world.now, {t: world.left[t] for t in OTHERS}
            for how in ("zero", "reserved", "logged out: x", "error: probe timed out", "not set up"):
                world.left[ANCHOR] = 0.0 if how == "zero" else 20.0
                world.down = {ANCHOR: how} if how not in ("zero", "reserved") else {}
                for n in (0, 1, 3):
                    for careful in (False, True):
                        b.rows = world.rows
                        a = cli.pick("open", n, world.now, careful=careful)[0]
                        b.rows = gone.rows
                        c = cli.pick("open", n, world.now, careful=careful)[0]
                        self.assertEqual(a, c, (seed, how, n, careful))

    def test_even_pace_under_steady_demand_and_content_classes_hold(self):
        for seed in range(20):
            w, log = self.week(seed, 1.2)
            others = [w.left[t] for t in OTHERS]
            self.assertLessEqual(max(others) - min(others), 40, (seed, w.left))
            self.assertGreaterEqual(w.left[ANCHOR], b.ANCHOR_FLOOR - 3, (seed, w.left))
        w = World(random.Random(1))
        b.rows = w.rows
        for n in (0, 1, 3):
            for t in cli.pick("personal", n, START + timedelta(days=3))[0]:
                self.assertNotEqual(b.TARGETS[t].group, "work")

    def test_the_floor_is_shown_and_the_reserved_verdict_explains_itself(self):
        w = World(random.Random(3))
        w.now = START + timedelta(days=2)
        w.left[ANCHOR] = 25.0
        row = w.row(ANCHOR)
        self.assertEqual(row["verdict"], "reserved")
        self.assertIn("floor", row["why"])
        line = b.anchor_line({ANCHOR: row}, w.now)
        self.assertIn("AT the floor", line)
        w.left[ANCHOR] = 80.0
        self.assertIn("50 points above the floor", b.anchor_line({ANCHOR: w.row(ANCHOR)}, w.now))
        self.assertIsNone(b.anchor_line({}, w.now), "not set up on this machine: no line")
        self.assertIn("not readable", b.anchor_line({ANCHOR: {"pools": "logged out: x", "verdict": "logged out: x"}}, w.now))

    def test_advice_never_asks_for_work_on_the_anchor_and_shows_the_floor(self):
        import contextlib
        import io
        import json
        w = World(random.Random(5))
        w.now = START + timedelta(days=4)
        w.left = {ANCHOR: 90.0, "codex:personal": 10.0, "agy:personal": 10.0, "agy-claude:personal": 10.0}  # the anchor far behind
        b.rows = w.rows
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_advice(["--json"])
        got = json.loads(out.getvalue())
        mine = next(a for a in got["accounts"] if a["target"] == ANCHOR)
        self.assertEqual((mine["runs_now"], mine["urgency"]), (0, 0.0))
        self.assertIn("points above the floor", got["anchor"])

    def test_an_unreadable_week_fails_closed_and_the_anchor_never_surges(self):
        now = START + timedelta(days=5)
        no_week = [b.Pool("session 5h", 90, b.H5, now + timedelta(hours=2))]
        self.assertIn("no week reading", b.reserved(ANCHOR, no_week, now))
        self.assertIsNone(b.reserved("codex:personal", no_week, now), "only the anchor is reserved")
        early = [b.Pool("session 5h", 100, b.H5, now + timedelta(hours=5)), b.Pool("week", 100, b.WEEK, now + timedelta(days=1))]
        self.assertNotEqual(b.judge(ANCHOR, early, now, learned={"on": True})[0], "surge")

    def test_the_providers_exact_seventy_percent_used_is_at_the_floor(self):
        now = START + timedelta(days=2)
        week = [b.Pool("week", 30.000000000000004, b.WEEK, now + timedelta(days=5))]  # utilization 0.7 as a float
        self.assertIn("floor", b.reserved(ANCHOR, week, now))

    def test_a_panel_takes_the_anchor_once_and_only_for_a_family_nobody_else_has(self):
        w = World(random.Random(7), accounts=(ANCHOR, "codex:personal", "agy-claude:personal"))  # agy-claude is the claude family
        w.now = START + timedelta(days=1)
        b.rows = w.rows
        got, _ = cli.pick("open", 3, w.now)
        self.assertNotIn(ANCHOR, got, f"the claude family is already there: {got}")
        w = World(random.Random(7), accounts=(ANCHOR, "codex:personal"))
        w.now = START + timedelta(days=1)
        b.rows = w.rows
        got, _ = cli.pick("open", 3, w.now)
        self.assertEqual(got.count(ANCHOR), 1, f"one anchor reviewer at most: {got}")
        w = World(random.Random(7), accounts=(ANCHOR,))
        w.now = START + timedelta(days=1)
        b.rows = w.rows
        got, _ = cli.pick("open", 3, w.now)
        self.assertEqual(got, [ANCHOR], "alone, once, not three times")

    def test_a_named_anchor_below_its_floor_is_refused_with_exit_3(self):
        w = World(random.Random(9))
        live(w)
        w.left[ANCHOR] = 20.0
        b.rows = w.rows
        import argparse
        import contextlib
        import io
        a = argparse.Namespace(kind="review", effort=None, group="open", content=None, target=[ANCHOR], diverse=None, write=False,
                               in_place=False, chain=False, prompt="x", prompt_file=None)
        saved = cli.sweep
        cli.sweep = lambda: self.fail("a named anchor below its floor must be refused before anything starts")
        self.addCleanup(setattr, cli, "sweep", saved)
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()) as err:
            cli.cmd_run(a)
        self.assertEqual(e.exception.code, 3)
        self.assertIn("anchor reserve", err.getvalue())
        w.left[ANCHOR] = 0.0  # empty: blocked, not reserved, and still not the caller's call
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
            cli.cmd_run(a)
        self.assertEqual(e.exception.code, 3)
        w.down[ANCHOR] = "error: probe timed out"  # unreadable
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
            cli.cmd_run(a)
        self.assertEqual(e.exception.code, 3)

    def test_a_chain_step_checks_the_floor_again_as_it_starts(self):
        w = World(random.Random(13))
        live(w)
        w.left[ANCHOR] = 25.0  # crossed the floor since the chain was planned
        b.rows = w.rows
        res = cli.run_one("/nonexistent-run", 2, ANCHOR, "/nonexistent-prompt", {"write": False, "workdir": "/x", "effort": None})
        self.assertFalse(res["ok"])
        self.assertIn("anchor reserve", res["line"])
        plan = {"write": False, "workdir": "/x", "effort": None}
        w.left[ANCHOR] = 0.0
        self.assertFalse(cli.run_one("/nonexistent-run", 2, ANCHOR, "/nonexistent-prompt", plan)["ok"], "an empty week")
        w.down[ANCHOR] = "error: probe timed out"
        self.assertFalse(cli.run_one("/nonexistent-run", 2, ANCHOR, "/nonexistent-prompt", plan)["ok"], "an unreadable week")

    def test_a_baseline_pick_from_the_anchors_own_session_still_honors_the_floor(self):
        w = World(random.Random(15))
        live(w)
        w.left[ANCHOR] = 20.0
        b.rows = lambda ts, now, *a, **k: [{**w.row(t), "verdict": "ok", "why": ""} if t == ANCHOR else w.row(t) for t in ts]  # own: exempt
        import contextlib
        import io
        import json
        import unittest.mock
        out = io.StringIO()
        with unittest.mock.patch.object(b, "group_targets", return_value=[ANCHOR]), unittest.mock.patch.object(b, "here", lambda ts: list(ts)), \
                contextlib.redirect_stdout(out):
            cli.cmd_pick(["--kind", "review", "--json", "--baseline"])
        self.assertEqual(json.loads(out.getvalue())["action"], "skip")

    def test_pick_never_reads_the_anchor_unless_a_baseline_run_has_nothing_else(self):
        w = World(random.Random(11))
        live(w)
        asked = []

        def rows(ts, now, *a, **k):
            asked.extend(ts)
            return w.rows(ts, now)
        b.rows = rows
        import contextlib
        import io
        import unittest.mock
        targets = [ANCHOR, "codex:personal"]
        with unittest.mock.patch.object(b, "group_targets", return_value=targets), unittest.mock.patch.object(b, "here", lambda ts: list(ts)), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_pick(["--kind", "review", "--json"])
            self.assertNotIn(ANCHOR, asked, "a slow anchor cannot delay a scheduled pick")
            cli.cmd_pick(["--kind", "review", "--json", "--baseline"])
            self.assertNotIn(ANCHOR, asked, "another account can serve the baseline, so the anchor is still not read")

    def test_the_anchor_override_must_be_one_of_the_users_own_personal_accounts(self):
        import subprocess
        for bad in ("claude:personal2", "claude:work", "nonsense"):
            out = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r); import budget; print(budget.ANCHOR)" % SCRIPTS],
                                 env={**os.environ, "DELEGATE_ANCHOR": bad, "DELEGATE_LIMITS_FILE": os.devnull},
                                 capture_output=True, text=True)
            self.assertEqual(out.stdout.strip(), "claude:personal", bad)
            self.assertIn("not one of your own personal accounts", out.stderr, bad)
        ok = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r); import budget; print(budget.ANCHOR)" % SCRIPTS],
                            env={**os.environ, "DELEGATE_ANCHOR": "codex:personal", "DELEGATE_LIMITS_FILE": os.devnull},
                            capture_output=True, text=True)
        self.assertEqual(ok.stdout.strip(), "codex:personal")

    def test_an_anchor_on_a_shared_account_is_reserved_before_its_lapse_rule(self):
        saved = b.ANCHOR
        self.addCleanup(setattr, b, "ANCHOR", saved)
        b.ANCHOR = "claude:personal2"
        now = START + timedelta(days=6, hours=12)
        pools = [b.Pool("session 5h", 95, b.H5, now + timedelta(hours=4)), b.Pool("week", 20, b.WEEK, now + timedelta(hours=12))]
        self.assertEqual(b.judge("claude:personal2", pools, now)[0], "reserved")


if __name__ == "__main__":
    unittest.main()
