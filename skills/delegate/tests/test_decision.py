#!/usr/bin/env python3
"""tk (`delegate tokens`), `where`, `budget`, the hooks and `delegate run` give one answer: the real commands on the same faked
account states, in a throwaway home. Offline: nothing is patched but the usage readers, the child process and the platform.

    python3 -I tests/test_decision.py                     every scene, then DECISION_STATES (default 250) random states
    DECISION_STATES=5000 DECISION_SEED=7 python3 -I tests/test_decision.py Random"""
import argparse
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time
import unittest
import unittest.mock as um
from datetime import datetime, timezone

HOME = tempfile.mkdtemp(prefix="delegate-decision-")
for k in list(os.environ):
    if k.startswith(("CLAUDE", "DELEGATE", "ANTHROPIC", "CODEX", "ANTIGRAVITY", "GIT_")):
        del os.environ[k]
os.environ["HOME"] = HOME
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)
loader = importlib.machinery.SourceFileLoader("delegate_cli", os.path.join(SCRIPTS, "delegate-cli"))
cli = importlib.util.module_from_spec(importlib.util.spec_from_loader("delegate_cli", loader))
loader.exec_module(cli)
import budget as b  # noqa: E402
import models as mdl  # noqa: E402

HOUR, DAY = 3600, 86400
METERED = {"codex:work": "no usage source: API-key auth, billed to the org budget",
           "claude:work": "no quota reading: billed per token"}
AGAIN = re.compile(r" \((not read yet|last reading); a run reads it again first\)$")


def tearDownModule():
    shutil.rmtree(HOME, ignore_errors=True)


def pool(name, left, window, resets_in, model=None):
    return {"name": name, "left": float(left), "window": float(window), "reset": time.time() + resets_in, "model": model}


def usage(t, five=None, week=None):
    """A reading in the account's own words. five, week: (percent left, seconds to the reset)."""
    tool, fam = b.TARGETS[t].tool, "Claude/GPT " if b.TARGETS[t].family == "claude" else "Gemini "
    names = {"agy": (fam + "5h", fam + "week"), "codex": ("5h", "7d"), "claude": ("session 5h", "week")}[tool]
    return [pool(n, *x) for n, x in ((names[0], five and (five[0], 5 * HOUR, five[1])), (names[1], week and (week[0], 7 * DAY, week[1]))) if x]


class Child:
    """Popen's stand-in: the supervisor does nothing, delegate.sh answers."""

    def __init__(self, args, **kw):
        self.pid, self.returncode = 999999, 0
        if "_supervise" not in args:
            with open(args[4], "w") as f:
                f.write("VERDICT: ok\n")

    def communicate(self, timeout=None):
        return "", ""


class World(unittest.TestCase):
    """One machine: the files delegate reads (readings, slots, leases, the work budget), and every command asked about them."""

    def setUp(self):
        self.new()
        patches = [um.patch.object(b, "collect", self.collect), um.patch.object(b, "kick", lambda *a: None),
                   um.patch.object(cli.subprocess, "Popen", Child), um.patch.object(cli, "sweep", lambda: None),
                   um.patch.object(cli, "snapshot", self.no_snapshot), um.patch.object(cli, "box_usable", lambda: self.box),
                   um.patch.object(cli.render, "plan_facts", lambda *a, **k: {}),
                   um.patch.object(cli, "models_view", lambda *a, **k: {}), um.patch.object(b, "with_models", lambda rs: rs),
                   um.patch.object(b, "new_models", dict)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.free_slots)

    def new(self):
        """An empty machine: no reading, no run, this Claude session on claude:personal."""
        self.free_slots()
        for d in os.listdir(HOME):
            p = os.path.join(HOME, d)
            shutil.rmtree(p) if os.path.isdir(p) else os.unlink(p)
        for d in (".cache/delegate", ".claude", ".claude-per2", ".codex-personal2", ".local/share/laptop-setup", ".local/state/delegate"):
            os.makedirs(os.path.join(HOME, d))
        with open(f"{HOME}/.local/share/laptop-setup/machine.json", "w") as f:
            json.dump({"profile": "personal"}, f)
        self.cache, self.truth, self.box, self.platform, self.collected = {}, {}, True, "linux", None
        self.env = {"CLAUDECODE": "1"}
        b._RUN_PLANS.clear()
        for t in b.TARGETS:  # every account has room and was read just now, until the scene says otherwise
            self.read(t, METERED.get(t) or usage(t, (90, 4 * HOUR), (60, 4 * DAY)))
        self.read("claude:work", "not set up (no work-env)")

    # ---- the machine's state

    def read(self, t, pools, age=5, **more):
        self.cache[t] = {"at": time.time() - age, "pools": pools, **({"by_run": True} if b.TARGETS[t].shared else {}), **more}

    def only(self, *targets):
        """Every other account is out of quota."""
        for t in b.TARGETS:
            if t not in targets:
                self.read(t, "logged out: run login" if t in METERED else usage(t, (0, HOUR), (50, 3 * DAY)))

    slots = []

    def free_slots(self):
        for f in self.slots:
            f.close()
        self.slots = []

    def hold(self, t, secs, k=0):
        """Another run holds the account, for `secs` more at the most."""
        f = open(cli.slot_file(t, k), "w")
        f.write(str(time.time() + secs) if isinstance(secs, (int, float)) else secs)
        f.flush()
        fcntl.flock(f, fcntl.LOCK_EX)
        self.slots = self.slots + [f]
        return f

    def work_budget(self, used, last_run_ago=None):
        now = time.time()
        with open(f"{HOME}/{b.USED_FILE}", "w") as f:
            json.dump({"work": {"used": used, "spent": used * 20.0, "budget": 2000, "at": now - 600,
                                "reset": b.next_month(datetime.now(timezone.utc)).timestamp()}}, f)
        if last_run_ago is not None:
            d = f"{cli.RUNS}/{datetime.fromtimestamp(now - last_run_ago, timezone.utc):%Y%m%dT%H%M%S}-aaaaaa"
            os.makedirs(d)
            with open(f"{d}/plan.json", "w") as f:
                json.dump({"targets": ["codex:work"], "started": now - last_run_ago}, f)
            open(f"{d}/done", "w").close()

    # ---- what stands in for the outside

    def collect(self, t, now):
        """What reading the account now would give: `truth`, else what the cache says."""
        if self.collected is None and t not in b.LOCAL:
            raise AssertionError(f"a view read {t}: it must work from the last readings")
        if self.collected is not None:
            self.collected.append(t)

        def of(x):
            got = self.truth.get(x, (self.cache.get(x) or {}).get("pools", "error: nothing"))
            return b.from_json(got)
        if t in ("agy:personal", "agy-claude:personal"):  # one login, one /usage: both pool families
            got = [of("agy:personal"), of("agy-claude:personal")]
            return next((g for g in got if isinstance(g, str)), None) or got[0] + got[1]
        return of(t)

    @staticmethod
    def no_snapshot(cwd, rundir):
        os.makedirs(f"{rundir}/empty")
        return f"{rundir}/empty", "an empty directory", None

    @contextlib.contextmanager
    def machine(self):
        with open(b.cache_path(), "w") as f:
            json.dump(self.cache, f)
        gone = [k for k in os.environ if k.startswith(("CLAUDE", "DELEGATE_", "CODEX", "ANTIGRAVITY"))]
        with um.patch.dict(os.environ, self.env), um.patch.object(cli.sys, "platform", self.platform):
            for k in gone:
                os.environ.pop(k, None)
            yield

    def said(self, fn, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
            fn(*args)
        return out.getvalue()

    # ---- the check

    def decision(self):
        with self.machine():
            return cli.decision_for(datetime.now(timezone.utc))

    def run_it(self, **kw):
        """The real `run`, and its supervisor's first step -> (exit code, targets, everything printed, the run's result)."""
        a = {**dict(kind="review", effort=None, group="auto", content=None, target=None, diverse=0, write=False, in_place=False,
                    chain=False, prompt="x", prompt_file=None, lapse_only=False, spill=False, confine=False, web=None, guard=None), **kw}
        out, self.collected = io.StringIO(), []
        b._RUN_PLANS.clear()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                cli.cmd_run(argparse.Namespace(**a))
            rundir = out.getvalue().split("\n")[0]
            with open(f"{rundir}/plan.json") as f:
                plan = json.load(f)
            return 0, plan["targets"], out.getvalue(), cli.run_retrying(rundir, 1, plan["targets"][0], plan)
        except SystemExit as e:
            return e.code, [], out.getvalue(), None
        finally:
            self.collected, cli.FENCED = None, False

    def agree(self):
        """Every view and the run give one answer on this state. -> (the decision, the run's targets, what it printed)"""
        with self.machine():
            before = self.files()
            d = cli.decision_for(datetime.now(timezone.utc))
            where = self.said(lambda: print("\n".join(cli.where_lines(datetime.now(timezone.utc)))))
            hook = cli.subagent_steer({"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose", "model": "opus"}},
                                      datetime.now(timezone.utc))
            nudge = self.said(cli.cmd_nudge)
            self.assertEqual(self.files(), before, "a view wrote a file")
            code, targets, text, res = self.run_it()
        acc, ok = d["accounts"], [t for t, x in d["accounts"].items() if x["state"] == "ok"]
        info = f"\nview: {json.dumps(d, indent=1)}\nrun: exit {code} {targets} {text}\nresult: {res}"
        unread = any(t not in self.cache or self.cache[t].get("invalid") for t in acc) or self.truth
        if not (unread and d["unconfirmed"]):  # (a view marked as resting on a reading a run takes again first may change)
            self.assertEqual((code == 0, targets), (bool(d["targets"]), d["targets"]), info)
        for t in targets:
            self.assertTrue(acc[t]["state"] == "ok" or acc[t].get("unconfirmed"), info)
        self.assertEqual(bool(ok), bool(d["targets"]), info)  # "can take a run" and "would refuse" never stand together
        if res and not unread:
            self.assertTrue(res["ok"], info)  # said to start, started, and not refused by its own first step
            self.assertNotIn("after", res, info)
        if code == 3 and not d["instead"] and not d["targets"]:
            for t, x in acc.items():
                if not x.get("unconfirmed"):
                    self.assertIn(self.norm(f"{t}: "), self.norm(text), info)
                    self.assertIn(self.norm(AGAIN.sub("", x["why"])), self.norm(text), info)
        for t, x in acc.items():
            self.assertIn(t, where, info)
            if x["state"] == "busy" and x.get("free_at"):
                self.assertGreater(x["free_at"], time.time() - 60, info)
        # The hooks name only accounts a run here takes, and refuse a subagent only when there is one.
        offers = " ".join(re.findall(r"Room: [^.]*\.|delegate SURGE: .*? will|delegate: .*? has quota that would lapse", (hook and hook[2] or "") + nudge))
        named = {t for t in b.TARGETS if re.search(rf"(?<![\w-]){t}(?![\w-])", offers)}
        self.assertLessEqual(named, set(ok), (hook, nudge, info))
        if hook and hook[0] == "deny":
            self.assertTrue(ok, info)
        return d, targets, text

    def files(self):
        return {os.path.join(d, f): os.stat(os.path.join(d, f)).st_mtime_ns for d, _, fs in os.walk(HOME) for f in fs}

    @staticmethod
    def norm(text):
        return re.sub(r"\d+d\d\dh|\d+h\d\dm|\bnow\b", "T", text)  # the minutes tick between the two


class Scenes(World):
    def test_just_after_a_weekly_reset(self):
        """The cache still says the week is empty; the reset has passed. Both must see the new week, before and after a read."""
        self.only("codex:personal")
        self.read("codex:personal", usage("codex:personal", (0, -60), (0, -60)))
        d, targets, _ = self.agree()
        self.assertEqual(targets, ["codex:personal"])
        self.assertEqual(d["accounts"]["codex:personal"]["state"], "ok")
        self.new()
        self.only("claude:personal2")  # another person's account: its new week is its owner's until it is read
        self.read("claude:personal2", usage("claude:personal2", (100, 5 * HOUR), (0, -60)))
        self.agree()

    def test_a_week_that_resets_in_a_minute(self):
        for t in ("codex:personal", "claude:personal2", "agy:personal"):
            with self.subTest(t):
                self.new()
                self.only(t)
                self.read(t, usage(t, (50, HOUR), (40, 60)))
                self.agree()

    def test_an_expired_login(self):
        """Out by its last reading, out by a run's own sign-in failure (held), and found out only when the run reads it."""
        self.only("codex:personal", "agy:personal")
        self.read("codex:personal", "logged out: run codex login")
        _, targets, _ = self.agree()
        self.assertEqual(targets, ["agy:personal"])
        self.new()
        self.only("codex:personal")
        self.read("codex:personal", "logged out: a run failed: 401", hold_until=time.time() + 3000)
        d, targets, text = self.agree()
        self.assertEqual(targets, [])
        self.assertIn("logged out", d["accounts"]["codex:personal"]["why"])
        self.assertIn("codex:personal: logged out", text)
        self.new()
        self.only("codex:personal")
        self.read("codex:personal", usage("codex:personal", (90, HOUR), (60, 3 * DAY)), age=b.CACHE_TTL + 60)
        self.truth["codex:personal"] = "logged out: run codex login"
        d, targets, _ = self.agree()
        self.assertEqual((targets, d["unconfirmed"]), ([], ["codex:personal"]))  # it said that this could change

    def test_several_runs_at_once(self):
        """Another person's account takes one run: busy in every view, with the time it frees; the next account serves."""
        self.only("claude:personal2", "codex:personal")
        self.hold("claude:personal2", 600)
        d, targets, _ = self.agree()
        self.assertEqual((d["accounts"]["claude:personal2"]["state"], targets), ("busy", ["codex:personal"]))
        self.read("codex:personal", usage("codex:personal", (0, HOUR), (50, 3 * DAY)))
        d, targets, text = self.agree()
        self.assertEqual(targets, [])
        self.assertIn("busy with another delegated run", text)
        self.assertIn("retry after", text)

    def test_two_runs_hold_an_account_that_now_takes_one(self):
        """Started in a lapse, then the 5h window drained: it frees when both are done, not when the first is."""
        self.only("codex:personal2")
        self.read("codex:personal2", usage("codex:personal2", (18, 3 * HOUR), (50, 10 * HOUR)))
        self.hold("codex:personal2", 60)
        self.hold("codex:personal2", 1500, k=1)
        d, _, _ = self.agree()
        self.assertEqual(d["accounts"]["codex:personal2"]["state"], "busy")
        self.assertAlmostEqual(d["accounts"]["codex:personal2"]["free_at"], time.time() + 1500, delta=30)

    def test_a_deadline_that_is_past_or_unreadable_is_not_a_time_to_wait_for(self):
        for deadline in (-300, "inf", "nan", "-1e18", "1e300", "junk"):
            with self.subTest(deadline=deadline):
                self.new()
                self.only("agy:personal2")
                self.hold("agy:personal2", deadline)
                d, targets, text = self.agree()
                self.assertEqual((d["accounts"]["agy:personal2"]["state"], targets), ("busy", []))
                if deadline != "junk":  # (junk: being written, so the longest a run can last)
                    self.assertIsNone(d["accounts"]["agy:personal2"]["free_at"])
                    self.assertNotIn("retry after", text)

    def test_an_agy_run_says_how_long_it_may_really_hold_the_account(self):
        self.only("agy:personal2")
        with self.machine():
            seen = []
            real = cli.mark_slot
            with um.patch.object(cli, "mark_slot", lambda lock, secs: seen.append(secs) or real(lock, secs)):
                self.assertEqual(self.run_it()[1], ["agy:personal2"])
        self.assertEqual(seen, [cli.limits.lookup(cli.limits.KNOBS["TIMEOUT_AGY"])[0] + cli.limits.lookup(cli.limits.KNOBS["KILL_GRACE"])[0]])

    def test_one_pool_empty(self):
        """The 5h window, the week, and one tool's pool while its login's other pool has room."""
        for five, week in (((0, HOUR), (60, 3 * DAY)), ((90, HOUR), (0, 3 * DAY))):
            with self.subTest(five=five, week=week):
                self.new()
                self.only("codex:personal", "agy-claude:personal")
                self.read("codex:personal", usage("codex:personal", five, week))
                d, targets, _ = self.agree()
                self.assertEqual((d["accounts"]["codex:personal"]["state"], targets), ("no", ["agy-claude:personal"]))
                self.assertEqual(d["accounts"]["agy:personal"]["state"], "no")
        self.only()
        _, targets, text = self.agree()  # every account empty
        self.assertEqual(targets, [])
        self.assertIn("built-in subagents", text)

    def test_a_lapse_with_too_little_left_for_a_run(self):
        """A run needs LAPSE_MIN_RUN minutes above the owner's margin: with less, `run` used to say started and then fail."""
        for left, other, starts in ((12, False, "codex:personal"), (60, True, "codex:personal2"), (60, False, "codex:personal2")):
            with self.subTest(left=left, other_run=other):
                self.new()
                self.only("codex:personal2", "codex:personal")
                self.read("codex:personal2", usage("codex:personal2", (left, 3 * HOUR), (50, 10 * HOUR)))
                if other:
                    self.hold("codex:personal2", 600)
                _, targets, _ = self.agree()
                self.assertEqual(targets, [starts])

    def test_the_owner_comes_back_between_the_pick_and_the_start(self):
        """The run moves to the next account instead of ending there."""
        self.only("claude:personal2", "codex:personal")
        self.read("claude:personal2", usage("claude:personal2", (95, 4 * HOUR), (90, 2 * DAY)))
        with self.machine(), um.patch.object(cli, "owner_ok", lambda t, now: (False, "shared: owner active")):
            _, targets, _, res = self.run_it()
        self.assertEqual(targets, ["claude:personal2"])
        self.assertEqual((res["ok"], res["target"]), (True, "codex:personal"))

    def test_an_account_the_content_or_the_budget_phase_rules_out_is_never_called_available(self):
        for content, out in ((None, "claude:work"), ("personal", "codex:work"), ("internal", "codex:personal")):
            with self.subTest(content=content):
                self.new()
                self.read("claude:work", METERED["claude:work"])
                if content:
                    self.env["DELEGATE_CONTENT"] = content
                d, targets, _ = self.agree()
                self.assertEqual(d["accounts"][out]["state"], "left out")
                self.assertNotIn(out, targets)
                with self.machine(), um.patch.object(b, "caller", lambda: ("claude", "claude:personal")):
                    text = self.said(cli.cmd_tokens, [])
                mine = text.split(f"\n{out}", 1)[1].split("\n\n")[0]
                self.assertNotIn("Available", mine.split("delegate:")[0])
                self.assertIn("delegate: not used by this kind of run", " ".join(mine.split()))

    def test_a_machine_with_no_reading_yet(self):
        """Nothing read: `where` must not send the caller away, a run reads first and starts."""
        for case in ("no cache", "voided", "failed"):
            with self.subTest(case):
                self.new()
                self.only("codex:personal")
                good = self.cache["codex:personal"]["pools"]
                if case == "no cache":
                    self.cache, self.truth = {}, {t: x["pools"] for t, x in self.cache.items()}
                elif case == "failed":
                    self.read("codex:personal", "error: did not answer in time", age=900)
                    self.truth = {"codex:personal": good}
                else:
                    self.cache["codex:personal"]["invalid"] = True
                d, targets, _ = self.agree()
                self.assertEqual(targets, ["codex:personal"])
                self.assertIn("codex:personal", d["unconfirmed"])
                self.assertNotIn("would refuse", d["summary"])

    def test_a_held_work_budget_between_two_runs(self):
        """Used faster than the month passes: one run now and then. The view and the run space them alike."""
        for ago in (None, 60):
            with self.subTest(last_run_ago=ago):
                self.new()
                self.only("codex:work")
                self.read("codex:work", METERED["codex:work"])
                self.env = {"CODEX_THREAD_ID": "x"}  # no Claude session to steer the run to
                self.work_budget(99, ago)
                d, targets, _ = self.agree()
                self.assertEqual(targets, ["codex:work"] if ago is None else [])

    def test_a_steered_run_and_an_account_on_hold(self):
        """The work budget is held and the caller's own pool has room: the run ends at the steer, so no account "can take a run"."""
        self.only("claude:personal", "codex:work", "codex:personal")
        self.read("claude:personal", usage("claude:personal", (95, 4 * HOUR), (95, 2 * DAY)))
        self.read("codex:work", METERED["codex:work"])
        self.read("codex:personal", usage("codex:personal", (90, 4 * HOUR), (10, 6 * DAY)))  # far ahead of its line: on hold
        self.work_budget(90)
        d, _, _ = self.agree()
        self.assertTrue(d["instead"], d)
        self.assertNotIn("can take a run", d["summary"])

    def test_a_fenced_refusal_gives_the_same_reasons(self):
        self.only("claude:personal2")
        self.hold("claude:personal2", 600)
        with self.machine():
            code, _, text, _ = self.run_it(web="off")
        self.assertEqual(code, 3)
        self.assertIn("claude:personal2: busy with another delegated run", text)
        self.assertIn("retry after", text)

    def test_the_agent_hook_and_run_never_point_at_each_other(self):
        """The caller's own pool is spent, and what has room a run here cannot use: the hook must let the subagent through."""
        spent = usage("claude:personal", (0, 2 * HOUR), (50, 3 * DAY))
        for case in ("voided", "content", "mac", "no box", "room"):
            with self.subTest(case):
                self.new()
                keep = "codex:work" if case == "content" else "agy:personal"
                self.only(keep)
                self.read("claude:personal", spent)
                if case == "voided":
                    self.cache[keep]["invalid"] = True
                self.env.update({"DELEGATE_CONTENT": "personal"} if case == "content" else {})
                self.platform, self.box = "darwin" if case == "mac" else "linux", case != "no box"
                self.agree()
                with self.machine():
                    hook = cli.subagent_steer({"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose", "model": "opus"}},
                                              datetime.now(timezone.utc))
                self.assertEqual(bool(hook and hook[0] == "deny"), case == "room", hook)

    def test_a_bad_content_setting_never_blocks_a_hook(self):
        self.read("claude:personal", usage("claude:personal", (0, 2 * HOUR), (50, 3 * DAY)))
        self.env["DELEGATE_CONTENT"] = "typo"
        for cmd in (cli.cmd_nudge, cli.cmd_subagent_gate):
            hook = io.StringIO(json.dumps({"tool_name": "Agent", "tool_input": {"model": "opus"}}))
            with self.machine(), um.patch.object(sys, "stdin", hook), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as e:
                cmd()
            self.assertEqual(e.exception.code, 0)  # 2 would block the tool call

    def test_budget_says_under_each_row_what_a_run_does_with_it(self):
        self.hold("agy:personal2", 600)
        self.platform = "darwin"
        self.read("agy:personal", usage("agy:personal", (100, 4 * HOUR), (90, 9 * HOUR)))
        d = self.decision()
        with self.machine():
            text = self.said(b.main, [], cli.decision_for)
            data = json.loads(self.said(b.main, ["--json"], cli.decision_for))
        self.assertEqual(data["delegate"]["targets"], d["targets"])
        rows = re.split(r"\n  (?=\S)", text)
        for t, x in d["accounts"].items():
            row = next((r for r in rows if re.search(rf"^\S+ +{t} ", r)), None)
            if row and not row.startswith("-"):
                self.assertEqual("delegate: " in row, x["state"] != "ok", row)
        self.assertNotIn("SURGE on agy:personal", text)  # a run never takes it on a Mac
        self.assertIn(d["summary"], text)

    def test_tokens_headings_never_contradict_the_line_under_them(self):
        self.read("claude:personal2", usage("claude:personal2", (90, 4 * HOUR), (60, 10 * HOUR)))  # lapsing: "Use it"
        for k in range(cli.LAPSE_SLOTS):
            self.hold("claude:personal2", 600, k)
        del self.cache["codex:personal2"]
        with self.machine():
            text = self.said(cli.cmd_tokens, [])
        busy = text.split("\nclaude:personal2", 1)[1]
        self.assertIn("BUSY", busy)
        self.assertNotIn("Use it", busy.split("delegate:")[0])
        self.assertNotIn("delegate skips it", text.split("\ncodex:personal2", 1)[1].split("delegate:")[0])


class Random(World):
    """Random machines, seeded: any state that breaks agree() is a bug, and its seed repeats it."""

    def random_pools(self, r, t, tight):
        if t in METERED and r.random() < 0.9:
            return METERED[t]
        if r.random() < 0.07:
            return r.choice(["logged out: x", "error: did not answer in time"])
        edge = (0, 4, 5, 8, 10, 12, 14, 15, 18, 20, 100)
        left = (lambda: r.choice((0, 0, 3))) if tight and r.random() < 0.8 else (lambda: r.choice((r.choice(edge), r.randint(0, 100))))
        got = usage(t, (left(), r.randint(60, 5 * HOUR)), (left(), r.randint(60, 7 * DAY)))
        if b.TARGETS[t].tool == "claude" and r.random() < 0.4:
            got.append(pool("week opus", left(), 7 * DAY, got[-1]["reset"] - time.time(), "opus"))
        return got

    def state(self, r):
        self.new()
        tight = r.random() < 0.6
        for t in b.TARGETS:
            self.read(t, self.random_pools(r, t, tight), age=r.choice((5, 60, 110)) if r.random() < 0.8 else r.choice((400, 700, 5000)))
        a, c = self.cache["agy:personal"], self.cache["agy-claude:personal"]
        c["at"] = a["at"]  # one login, read together
        if isinstance(a["pools"], str) or isinstance(c["pools"], str):
            a["pools"] = c["pools"] = next(x["pools"] for x in (a, c) if isinstance(x["pools"], str))
        for t in b.TARGETS:
            if b.TARGETS[t].other and r.random() < 0.3:
                for k in range(r.choice((1, 1, 2, 3))):
                    self.hold(t, r.choice((-60, 120, 600, 1800)), k)
        if r.random() < 0.2:
            with open(cli.LEASES, "w") as f:
                json.dump({t: [{"id": "a", "until": time.time() + r.choice((-5, 300, 3600))}]
                           for t in b.TARGETS if b.TARGETS[t].other and r.random() < 0.4}, f)
        if r.random() < 0.6:
            self.work_budget(r.choice((20, 60, 90, 99, 100)), r.choice((None, 60, 4000, 20000)))
        if r.random() < 0.2:
            with open(mdl.STATE, "w") as f:
                json.dump({"denied": {"claude:work": {"sonnet": time.time() - 60}}}, f)
        self.env = r.choice(({"CLAUDECODE": "1"}, {"CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": f"{HOME}/.claude-per2"}, {},
                             {"CODEX_THREAD_ID": "x"}, {"ANTIGRAVITY_AGENT": "1"}))
        self.env = {**self.env, **r.choice(({}, {}, {}, {"DELEGATE_CONTENT": "personal"}, {"DELEGATE_CONTENT": "internal"},
                                            {"DELEGATE_SCHEDULED": "1"}))}
        self.platform, self.box = r.choice(("linux", "linux", "darwin")), r.random() < 0.8

    def test_random_states(self):
        first, count = int(os.environ.get("DECISION_SEED") or 1), int(os.environ.get("DECISION_STATES") or 250)
        for seed in range(first, first + count):
            with self.subTest(seed=seed):
                self.state(random.Random(seed))
                self.agree()


if __name__ == "__main__":
    unittest.main()
