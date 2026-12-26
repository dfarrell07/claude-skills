#!/usr/bin/env python3
"""tk (`delegate tokens`), `where`, `budget`, the hooks and `delegate run` give one answer: the real commands on the same faked
account states, in a throwaway home. Offline: nothing is patched but the usage readers, the child process and the platform.

    python3 -I tests/test_decision.py                     every scene, then DECISION_STATES (default 100) random states
    DECISION_STATES=5000 DECISION_SEED=7 python3 -I tests/test_decision.py Random"""
import argparse
import atexit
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
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as um
from datetime import datetime, timezone

HOME = tempfile.mkdtemp(prefix="delegate-decision-")
atexit.register(shutil.rmtree, HOME, ignore_errors=True)  # also after ^C or a mistyped test name, which run no tearDownModule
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
SPACES = {ord(c): None for c in " \n"}  # `tokens` wraps its lines, also inside a name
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


HOOK = {"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose", "model": "opus"}}
ARGS = dict(kind="review", effort=None, group="auto", content=None, target=None, diverse=0, write=False, in_place=False,
            chain=False, prompt="x", prompt_file=None, lapse_only=False, spill=False, confine=False, web=None, guard=None)


class Child:
    """Popen's stand-in: the supervisor does nothing, delegate.sh answers."""

    def __init__(self, args, **kw):
        self.pid, self.returncode = 999999, 0
        if "_supervise" not in args:
            with open(args[4], "w") as f:
                f.write("VERDICT: ok\n")

    def communicate(self, timeout=None):
        return "", ""


REAL_POPEN = subprocess.Popen


class World(unittest.TestCase):
    kill = staticmethod(os.kill)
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
                                "reset": now + 15 * DAY}}, f)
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
        out, self.collected = io.StringIO(), []
        b._RUN_PLANS.clear()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                cli.cmd_run(argparse.Namespace(**{**ARGS, **kw}))
            rundir = next(x for x in out.getvalue().split("\n") if x.startswith(cli.RUNS))  # (after what a wait says)
            with open(f"{rundir}/plan.json") as f:
                plan = json.load(f)
            return 0, plan["targets"], out.getvalue(), cli.run_retrying(rundir, 1, plan["targets"][0], plan)
        except SystemExit as e:
            return e.code, [], out.getvalue(), None
        finally:
            self.collected, cli.FENCED = None, False

    def agree(self, named=True, views=True):
        """Every view and the run give one answer on this state. -> (the decision, the run's targets, what it printed)"""
        with self.machine():
            before = self.files()
            d = cli.decision_for(datetime.now(timezone.utc))
            where = cli.where_lines(datetime.now(timezone.utc))
            hook = cli.subagent_steer(HOOK, datetime.now(timezone.utc))
            nudge = self.said(cli.cmd_nudge)
            self.assertEqual(self.files(), before, "a view wrote a file")
            code, targets, text, res = self.run_it()
            if code == 0:  # the run's folder would count as one more run on the work budget
                shutil.rmtree(text.split("\n")[0])
            b._RUN_PLANS.clear()
            after = cli.decision_for(datetime.now(timezone.utc))  # on what the run itself read
            gate = cli.subagent_steer(HOOK, datetime.now(timezone.utc))
        acc, ok = d["accounts"], [t for t, x in d["accounts"].items() if x["state"] == "ok"]
        info = f"\nview: {json.dumps(d, indent=1)}\nrun: exit {code} {targets} {text}\nresult: {res}\nafter: {json.dumps(after, indent=1)}"
        self.assertIn(code, (0, 3), info)  # 3 is "nothing can take it"; any other refusal is not the decision's
        changed = self.changed(d, after)
        self.assertLessEqual(changed, set(d["unconfirmed"]), "an answer changed that the view did not mark" + info)
        took = ([res["target"]] if res["ok"] else []) if res else []  # (a run moves on once when its account's owner is back)
        self.allowed(took, info)
        self.assertEqual(took, after["targets"], "where the run went is not what its own readings say" + info)
        if not (d["unconfirmed"] and self.truth):  # (a new reading may change the order even where it changes no answer)
            self.assertEqual((code == 0, targets), (bool(d["targets"]), d["targets"]), info)
        for t in targets:
            self.assertTrue(acc[t]["state"] == "ok" or acc[t].get("unconfirmed"), info)
        self.assertEqual(bool(ok), bool(d["targets"]), info)  # "can take a run" and "would refuse" never stand together
        self.assertLessEqual(set(d["targets"]), set(ok), info)
        if res and not changed:
            self.assertTrue(res["ok"], info)  # said to start, started, and not refused by its own first step
            self.assertNotIn("after", res, info)
        if d["instead"] and not changed:
            self.assertIn(d["instead"], text, info)
        if code == 3 and not d["instead"] and not d["targets"]:
            for t, x in acc.items():
                if not x.get("unconfirmed"):
                    self.assertIn(self.norm(f"{t}: "), self.norm(text), info)
                    self.assertIn(self.norm(AGAIN.sub("", x["why"])), self.norm(text), info)
        for t, x in acc.items():
            if x["state"] == "busy" and x.get("free_at"):
                self.assertGreater(x["free_at"], time.time() - 60, info)
        # `where`: the state each account is listed under, and one closing sentence.
        usable = {re.sub(r"\?$| \(behind pace\)\??$", "", x) for x in where[0].split(";")[0].removeprefix("usable: ").split(", ")}
        self.assertEqual(usable, set(ok) or {"none"}, (where, info))
        for t, x in acc.items():
            word = {"busy": "busy", "no": "unchecked" if x.get("unread") else "not usable"}.get(x["state"])
            if word:
                self.assertIn(self.norm(f"; {word}: {t} ({x['why']})"), self.norm(where[0]), info)
        if d["targets"]:
            self.assertIn("would start on: " + ", ".join(d["targets"]), d["summary"], info)
        else:
            self.assertNotIn("would start on", d["summary"], info)
            self.assertNotIn("can take a run", d["summary"], info)
            self.assertEqual("would refuse" in d["summary"], not d["instead"] and not any(x.get("unread") for x in acc.values()), info)
        # The hooks name only accounts a run here takes, and refuse a subagent only when there is one.
        offers = " ".join(re.findall(r"Room: [^.]*\.|delegate SURGE: .*? will|delegate: .*? has quota that would lapse", (hook and hook[2] or "") + nudge))
        offered = {t for t in b.TARGETS if re.search(rf"(?<![\w-]){t}(?![\w-])", offers)}
        self.assertLessEqual(offered, set(ok), (hook, nudge, info))
        if hook and hook[0] == "deny":
            self.assertTrue(offered, (hook, info))
            for word in ("use built-in subagents", "se your built-in subagents", "Use the Agent tool"):  # refused by the hook: advised by nobody
                self.assertNotIn(word, nudge + d["summary"], (hook, info))
        if gate and gate[0] == "deny" and code == 3:
            self.assertNotIn("built-in subagents (the Agent tool)", text, (gate, info))
        if named and not changed:
            self.by_name(d, info)
        if views:
            self.shown(d, info)
        return d, targets, text

    def shown(self, d, info):
        """`tokens` and `budget` read the caller's own stale accounts first: they then say what a run right after them does."""
        for name, fn in (("tokens", lambda *a: cli.cmd_tokens(list(a))), ("budget", lambda *a: b.main(list(a), cli.decision_for))):
            with self.machine():
                self.collected = []
                text = self.said(fn)
                got = json.loads(self.said(fn, "--json"))["delegate"]
                self.collected = None
                code, targets, out, _ = self.run_it()
                if code == 0:
                    shutil.rmtree(out.split("\n")[0])
                b._RUN_PLANS.clear()
                after = cli.decision_for(datetime.now(timezone.utc))
            where = f"\n{name}: {json.dumps(got, indent=1)}\n{text}\nrun: {code} {targets} {out}{info}"
            changed = self.changed(got, after)
            self.assertLessEqual(changed, set(got["unconfirmed"]), name + " did not mark what changed" + where)
            if not (got["unconfirmed"] and self.truth):
                self.assertEqual((code == 0, targets), (bool(got["targets"]), got["targets"]), where)
            self.assertLessEqual(self.changed(d, got), set(d["unconfirmed"]), where)
            self.assertIn(self.norm(got["summary"]).translate(SPACES), self.norm(text).translate(SPACES), where)
            for t in re.findall(r"SURGE on (.*?): its week", text):
                self.assertLessEqual(set(t.split(", ")), {t for t, x in got["accounts"].items() if x["state"] == "ok"}, where)

    def allowed(self, targets, info):
        """What the scene itself knows, asked of none of the code that both the views and the run share: a rule that breaks in
        that code breaks for both alike, and they still agree."""
        try:
            with open(cli.LEASES) as f:
                leases = json.load(f)
        except OSError:
            leases = {}
        with open(b.cache_path()) as f:
            read = json.load(f)  # the readings the run went by
        now, content = time.time(), self.env.get("DELEGATE_CONTENT")
        for t in set(targets):
            x, got = b.TARGETS[t], read[t]["pools"]
            self.assertNotEqual(x.group, {"personal": "work", "internal": "personal"}.get(content), info)
            self.assertFalse(x.other and self.env.get("DELEGATE_SCHEDULED"), info)
            self.assertFalse(x.tool == "agy" and (not self.box or self.platform == "darwin" and x.account == "personal"), info)
            held = sum(f.name in (cli.slot_file(t, k) for k in range(cli.LAPSE_SLOTS_MAX)) for f in self.slots) + sum(
                e["until"] > now for e in leases.get(t, []))
            self.assertLess(held, cli.LAPSE_SLOTS if x.shared else 1 if x.other else 99, info)
            self.assertFalse(isinstance(got, str) and not got.startswith(b.METERED), info)
            for q in got if isinstance(got, list) else ():
                if q["model"] is None and q["reset"] > now and b.routed(x.tool, b.from_json([q])[0], x.family):
                    self.assertGreater(q["left"], 0, info)

    @staticmethod
    def changed(d, after):
        """The accounts whose answer is another one now. (Whether the run is steered away hangs on every account's reading, so
        that part of the answer is the marked accounts' too; held and out of quota both mean no run.)"""
        def answer(x, t):
            no = x["state"] == "no" and "steered to a built-in subagent" not in x["why"] or x["state"] == "busy"
            return "no" if no else x["state"], bool(x.get("held"))
        one_steers = bool(d["instead"]) != bool(after["instead"]) and d["unconfirmed"]
        return {t for t, x in d["accounts"].items() if answer(x, t) != answer(after["accounts"][t], t)
                and not (one_steers and not x.get("unconfirmed"))}

    def by_name(self, d, info):
        """What the decision says of each account is also what a run that names it gets."""
        for t, x in d["accounts"].items():
            if t in self.truth:  # a named run reads another person's account again, whatever the view had to go by
                continue
            if x["state"] == "ok" or (x["state"] in ("no", "busy") and b.TARGETS[t].other and not x.get("unconfirmed")
                                      and "this run is steered" not in x["why"]):
                with self.machine():
                    code, targets, text, res = self.run_it(target=[t], group="open")
                    if code == 0:
                        shutil.rmtree(text.split("\n")[0])
                    b._RUN_PLANS.clear()
                if x["state"] == "ok":
                    if not x.get("unconfirmed"):
                        self.assertEqual((code, bool(res and res["ok"])), (0, True), f"--target {t}: {code} {text} {res}{info}")
                else:
                    self.assertNotEqual(code, 0, f"--target {t} started, the view says {x}: {text}{info}")

    def files(self):
        return {os.path.join(d, f): os.stat(os.path.join(d, f)).st_mtime_ns for d, _, fs in os.walk(HOME) for f in fs}

    @staticmethod
    def norm(text):
        return re.sub(r"\d+d\d\dh|\d+h\d\dm|\bnow\b|\d\d:\d\dZ|(?<=room for )\d+ min|(?<=may still spend )\d+%", "T", text)  # these tick between the two

    def resets(self, target, secs, kind="weekly", count=1):
        os.makedirs(f"{HOME}/.config/delegate", exist_ok=True)
        with open(f"{HOME}/.config/delegate/resets.json", "w") as f:
            json.dump([{"target": target, "kind": kind, "count": count,
                        "expires": datetime.fromtimestamp(time.time() + secs, timezone.utc).isoformat()}], f)

    def lease(self, target, *secs):
        with open(cli.LEASES, "w") as f:
            json.dump({target: [{"id": str(i), "until": time.time() + s} for i, s in enumerate(secs)]}, f)

    def lines(self):
        with self.machine():
            return cli.where_lines(datetime.now(timezone.utc))

    def hooks(self):
        with self.machine():
            return cli.subagent_steer(HOOK, datetime.now(timezone.utc)), self.said(cli.cmd_nudge)

    def lapse(self, t, five, hours=10):
        self.read(t, usage(t, (five, 3 * HOUR), (50, hours * HOUR)))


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
                hook = self.hooks()[0]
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

    def test_a_named_run_on_agy_personal2_starts_where_a_picked_one_does(self):
        """In a lapse with 5h room for under LAPSE_MIN_RUN: that rule sizes runs on a shared account only."""
        self.only("agy:personal2")
        self.lapse("agy:personal2", 14)
        d, targets, _ = self.agree()
        self.assertEqual((d["accounts"]["agy:personal2"]["state"], targets), ("ok", ["agy:personal2"]))
        with self.machine():
            code, targets, text, _ = self.run_it(target=["agy:personal2"])
        self.assertEqual((code, targets), (0, ["agy:personal2"]), text)

    def test_an_account_a_run_reads_as_it_starts_is_marked(self):
        """run_one reads another person's account again as it starts there: agy:personal2 always, a shared one when its reading
        is over SHARED_RUN_REUSE old."""
        for t, age in (("agy:personal2", 5), ("claude:personal2", 60), ("codex:personal2", 110)):
            with self.subTest(t):
                self.new()
                self.only(t)
                self.read(t, usage(t, (90, 4 * HOUR), (60, 4 * DAY)), age=age)
                self.truth[t] = usage(t, (5, 4 * HOUR), (60, 4 * DAY))  # its owner is back
                with self.machine():
                    d = cli.decision_for(datetime.now(timezone.utc))
                    code, targets, _, res = self.run_it()
                self.assertEqual((d["targets"], code, targets, res["ok"]), ([t], 0, [t], False))  # announced, then refused
                self.assertIn(t, d["unconfirmed"], res["line"])

    def test_a_held_agy_personal2_with_an_old_reading_is_marked(self):
        """Held or not, a run reads agy:personal2 again once its reading is over CACHE_TTL, and may then name another reason."""
        self.only("agy:personal2")
        self.hold("agy:personal2", 600)
        self.cache["agy:personal2"]["at"] -= b.CACHE_TTL + 60
        self.truth["agy:personal2"] = usage("agy:personal2", (0, 4 * HOUR), (60, 4 * DAY))
        with self.machine():
            d = cli.decision_for(datetime.now(timezone.utc))
            _, _, text, _ = self.run_it()
        self.assertEqual(d["accounts"]["agy:personal2"]["state"], "busy")
        self.assertNotIn("busy with another delegated run", text)
        self.assertIn("agy:personal2", d["unconfirmed"], text)

    def test_a_lapse_too_short_by_an_old_reading_is_marked(self):
        """Not "read as unavailable" and skipped unread: its verdict is spare, so the pick reads it again, and may start there."""
        self.only("claude:personal2")
        self.lapse("claude:personal2", 12)
        self.cache["claude:personal2"]["at"] -= b.SHARED_PROBE_MAX_AGE + 60
        self.truth["claude:personal2"] = usage("claude:personal2", (90, 5 * HOUR), (50, 10 * HOUR))
        with self.machine():
            d = cli.decision_for(datetime.now(timezone.utc))
            code, targets, _, res = self.run_it()
        self.assertEqual((d["targets"], code, targets, res["ok"]), ([], 0, ["claude:personal2"], True))
        self.assertIn("claude:personal2", d["unconfirmed"], d["summary"])

    def start(self, **kw):
        """`run` alone: said to have started, its supervisor (a live process) not yet at its slot -> everything printed."""
        out, self.collected = io.StringIO(), []
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), contextlib.suppress(SystemExit):
                cli.cmd_run(argparse.Namespace(**{**ARGS, **kw}))
        finally:
            self.collected = None
        return out.getvalue()

    def test_two_runs_started_at_once_never_both_announce_one_account(self):
        """Another person's account is reserved by its supervisor, a moment after `run` said "started" and let go of the pick
        lock: a second run (picked or named) and every view in that moment count the first."""
        for t in ("claude:personal2", "agy:personal2"):
            for first, second in ((None, None), ([t], None), (None, [t])):
                with self.subTest(t, first=first, second=second), um.patch.object(cli, "is_supervisor", lambda *_: True), \
                        um.patch.object(cli.os, "kill", lambda *_: None):
                    self.new()
                    self.only(t)
                    with self.machine():
                        self.assertIn(f"1 {t}", self.start(target=first))
                        d = cli.decision_for(datetime.now(timezone.utc))
                        self.assertNotIn("  started ", self.start(target=second))
                    self.assertEqual(d["accounts"][t]["state"], "busy", d["summary"])
                    self.assertGreater(d["accounts"][t]["free_at"], time.time() + 1700)

    def test_a_run_whose_supervisor_died_or_that_took_its_slot_is_not_counted_twice(self):
        self.only("claude:personal2")
        with self.machine():
            self.start()  # (the stand-in's process id is nobody's)
            self.assertEqual(cli.pending("claude:personal2"), [])
        with um.patch.object(cli, "is_supervisor", lambda *_: True), um.patch.object(cli.os, "kill", lambda *_: None), self.machine():
            self.assertEqual(len(cli.pending("claude:personal2")), 1)
            run = max(os.listdir(cli.RUNS))
            open(f"{cli.RUNS}/{run}/1.slot", "w").close()
            self.assertEqual(cli.pending("claude:personal2"), [])

    def test_tokens_never_breaks_an_account_name_over_two_lines(self):
        """textwrap breaks at the hyphen: "can take a run: agy-" / "claude:personal" on the next line names another account."""
        self.only("agy-claude:personal")
        with self.machine():
            text = self.said(cli.cmd_tokens, [])
        self.assertNotRegex(text, r"(?m)agy-\s*$")

    def test_where_puts_each_account_under_its_own_state(self):
        """the words, not only the names."""
        self.only("codex:personal", "claude:personal2")
        self.read("codex:personal", usage("codex:personal", (90, 4 * HOUR), (30, 6 * DAY)))  # behind pace
        self.hold("claude:personal2", 600)
        self.cache["agy:personal2"]["invalid"] = True
        first, summary = self.lines()[:2]
        self.assertTrue(first.startswith("usable: codex:personal (behind pace); "), first)
        self.assertIn("; busy: claude:personal2 (", first)
        self.assertIn("; not usable: codex:personal2 (", first)
        self.assertIn("would start on: codex:personal", summary)
        self.assertIn("; busy: claude:personal2 (free by ", summary)
        self.read("codex:personal", usage("codex:personal", (90, 4 * HOUR), (60, 4 * DAY)), age=b.CACHE_TTL + 60)
        self.assertTrue(self.lines()[0].startswith("usable: codex:personal?; "))
        self.only()
        self.cache["codex:personal"].update(invalid=True, pools="error: x")
        self.assertIn("; unchecked: codex:personal (", self.lines()[0])
        self.assertIn("; not usable: agy:personal (", self.lines()[0])

    def test_an_old_reading_that_says_empty_is_not_called_unread(self):
        self.only()
        self.cache["codex:personal"]["at"] -= b.CACHE_TTL + 60
        d = self.decision()
        self.assertEqual((d["accounts"]["codex:personal"].get("unread"), d["unconfirmed"]), (None, ["codex:personal"]))
        self.assertIn("would refuse", d["summary"])

    def test_a_work_account_with_its_quota_spent_waits_behind_the_others(self):
        """--kind review tries a Haiku-only account last, and the view knows that it speaks of a review."""
        self.only("claude:work", "codex:personal")
        self.read("claude:work", METERED["claude:work"])
        self.read("codex:personal", usage("codex:personal", (90, 4 * HOUR), (30, 6 * DAY)))  # behind pace: ranks under metered
        os.makedirs(f"{HOME}/.config/delegate", exist_ok=True)
        with open(f"{HOME}/{b.WORK_POOL_FILE}", "w") as f:  # by default claude:work is routed to only where it is capped to Haiku,
            json.dump({"phases": {"1": {"accounts": ["codex:work", "claude:work"]}}}, f)  # and then never counts as spent
        with open(mdl.STATE, "w") as f:
            json.dump({"denied": {"claude:work": dict.fromkeys(("sonnet", "opus"), time.time())}}, f)
        with self.machine():
            self.assertTrue(mdl.quota_spent("claude:work", tier="balanced"))
        self.assertEqual(self.agree()[1], ["codex:personal"])
        self.read("codex:personal", usage("codex:personal", (0, HOUR), (50, 3 * DAY)))
        with self.machine():
            code, _, text, _ = self.run_it(kind="audit")
        self.assertEqual(code, 3)
        self.assertIn("claude:work: its quota is spent for the month", text)

    def test_the_other_work_account_is_judged_by_this_session(self):
        """claude:work is evaluated from this session's own settings each time: never the cached word, never marked."""
        for now_says, targets in ((METERED["claude:work"], ["claude:work"]), ("not set up (no work-env)", [])):
            with self.subTest(now_says):
                self.new()
                self.only("claude:work")
                self.read("claude:work", METERED["claude:work"] if not targets else "not set up (no work-env)", age=9)
                self.truth["claude:work"] = now_says
                self.work_budget(100)  # phase 2: it is routed to
                with self.machine():
                    d = cli.decision_for(datetime.now(timezone.utc))
                    got = self.run_it()[1]
                self.assertEqual((d["targets"], got, d["unconfirmed"]), (targets, targets, []))

    def test_a_shared_account_read_as_unavailable_lately_is_not_read_again_by_a_pick(self):
        """each reading is a request on its owner's account."""
        self.only()
        for t in ("claude:personal2", "codex:personal2"):
            self.cache[t]["at"] -= b.SHARED_PROBE_MAX_AGE + 60
        seen = []
        with self.machine(), um.patch.object(b, "collect", lambda t, now: seen.append(t) or self.collect(t, now)):
            self.assertEqual(self.run_it()[0], 3)
        self.assertFalse({t for t in seen if b.TARGETS[t].shared})

    def test_quota_about_to_lapse_that_no_run_can_take_says_so(self):
        self.read("claude:personal2", usage("claude:personal2", (90, 4 * HOUR), (60, 10 * HOUR)))
        self.lease("claude:personal2", 600, 600, 600)
        with self.machine():
            text = " ".join(self.said(cli.cmd_tokens, []).split())
        self.assertRegex(text, r"! claude:personal2: week: \d+% of the quota will lapse [^!]*delegate is not using it now: busy with another")

    def test_a_write_run_leaves_other_peoples_accounts_out(self):
        self.only("claude:personal2", "agy:personal2")
        with self.machine():
            code, _, text, _ = self.run_it(write=True, in_place=True)
        self.assertEqual(code, 3)
        self.assertEqual(text.count("another person's account: not for --write"), 3)

    def test_the_content_rule_is_told_the_right_way_round(self):
        for content, said in (("personal", "codex:work (personal content never runs on a work account)"),
                              ("internal", "codex:personal (internal content runs only on a work account)")):
            self.new()
            self.env["DELEGATE_CONTENT"] = content
            self.assertIn(said, self.lines()[0])

    def test_a_refusal_is_never_worded_as_a_start(self):
        self.only()
        self.assertIn("delegate would refuse", self.decision()["summary"])
        self.new()
        self.only("claude:personal2")
        self.hold("claude:personal2", 600)
        self.assertRegex(self.decision()["summary"], r"would refuse.*; busy: claude:personal2 \(free by \d\d:\d\dZ")

    def test_tokens_and_budget_carry_the_same_decision(self):
        """every form of both commands."""
        self.only("codex:personal", "claude:personal2")
        self.hold("claude:personal2", 600)
        d = self.decision()
        with self.machine():
            for fn, args in ((cli.cmd_tokens, ["--json"]), (lambda a: b.main(a, cli.decision_for), ["--json"])):
                got = json.loads(self.said(fn, args))["delegate"]
                self.assertEqual(({t: x["state"] for t, x in got["accounts"].items()}, got["targets"], got["summary"]),
                                 ({t: x["state"] for t, x in d["accounts"].items()}, d["targets"], d["summary"]))
            text = " ".join(self.said(cli.cmd_tokens, []).split())
        self.assertRegex(text, r"claude:personal2 .*?delegate: BUSY, cannot take a run now: busy")
        self.assertRegex(text, r"codex:personal .*?delegate: can take a run now: room")

    def test_a_steer_names_the_account_and_every_view_repeats_it(self):
        """steered with nothing else; not steered when another account has room, or for restricted content."""
        for case in ("alone", "other has room", "internal"):
            with self.subTest(case):
                self.new()
                self.only("claude:personal", "codex:work", *(["codex:personal"] if case == "other has room" else []))
                self.read("claude:personal", usage("claude:personal", (95, 4 * HOUR), (95, 2 * DAY)))
                self.read("codex:work", METERED["codex:work"])
                self.work_budget(90)
                if case == "internal":
                    self.env["DELEGATE_CONTENT"] = "internal"
                d, targets, text = self.agree()
                self.assertEqual(bool(d["instead"]), case == "alone", d)
                self.assertEqual(targets, {"alone": [], "other has room": ["codex:personal"], "internal": ["codex:work"]}[case])
                if case == "alone":
                    self.assertIn("Use the Agent tool", text)
                    self.assertIn("behind pace", d["accounts"]["codex:work"]["why"])
                    self.assertNotIn("steered to a built-in subagent first", d["accounts"]["codex:work"]["why"])  # its own reason

    def test_leases_hold_an_account_like_runs(self):
        """counted, timed, and the earliest account to free is the one to wait for."""
        for t in ("agy:personal2", "claude:personal2", "codex:personal2"):
            with self.subTest(t):
                self.new()
                self.only(t)
                self.lease(t, 900)
                d, targets, _ = self.agree()
                self.assertEqual((d["accounts"][t]["state"], targets), ("busy", []))
                self.assertAlmostEqual(d["accounts"][t]["free_at"], time.time() + 900, delta=30)
        self.new()
        self.only("agy:personal2", "claude:personal2")
        self.lease("agy:personal2", 3000)
        self.hold("claude:personal2", 1200)
        _, _, text = self.agree()
        self.assertIn(f"retry after {datetime.fromtimestamp(self.free('claude:personal2'), timezone.utc):%H:%M}Z", text)
        self.new()  # in a lapse a lease may still burn the 5h window: too little is left for a second run
        self.only("codex:personal2", "codex:personal")
        self.lapse("codex:personal2", 60)
        self.lease("codex:personal2", 1800)
        d, targets, _ = self.agree()
        self.assertEqual((d["accounts"]["codex:personal2"]["state"], targets), ("busy", ["codex:personal"]))
        self.assertIn("runs already going may still spend", d["accounts"]["codex:personal2"]["why"])

    def free(self, t):
        with open(cli.slot_file(t, 0)) as f:
            return float(f.read())

    def test_a_lapse_with_three_runs_frees_when_the_first_ends(self):
        """as many as it allows hold it, so one more may start when the EARLIEST is done."""
        self.only("claude:personal2")
        self.lapse("claude:personal2", 95)
        for k, secs in enumerate((300, 900, 1500)):
            self.hold("claude:personal2", secs, k)
        d, _, _ = self.agree()
        self.assertEqual(d["accounts"]["claude:personal2"]["state"], "busy")
        self.assertAlmostEqual(d["accounts"]["claude:personal2"]["free_at"], time.time() + 300, delta=30)

    def test_a_lapse_run_needs_the_minimum_and_no_more(self):
        """just under and just over LAPSE_MIN_RUN minutes."""
        need = b.SHARED_LAPSE_KEEP_5H + cli.LAPSE_MIN_RUN * cli.LAPSE_BURN
        for left, starts in ((int(need), False), (int(need) + 1, True)):
            with self.subTest(left=left):
                self.new()
                self.only("claude:personal2")
                self.lapse("claude:personal2", left)
                d, targets, _ = self.agree()
                self.assertEqual(targets, ["claude:personal2"] if starts else [], d["accounts"]["claude:personal2"])
                with self.machine():
                    code, _, text, _ = self.run_it(target=["claude:personal2"])  # the same answer when it is named
                self.assertEqual(code, 0 if starts else 1, text)

    def test_a_declared_reset_about_to_expire(self):
        """it opens a lapse from 36 h to 30 min before it expires; in the last minutes too short for a run plus its kill
        grace, the pick, the named run and the start all say so."""
        grace = cli.limits.lookup(cli.limits.KNOBS["KILL_GRACE"])[0]
        for t in ("claude:personal2", "codex:personal2"):
            for secs, starts in ((37 * HOUR, False), (30 * HOUR, True), (45 * 60, True), (31 * 60, True), (29 * 60, False), (-60, False)):
                with self.subTest(t, secs=secs):
                    self.new()
                    self.only(t)
                    self.read(t, usage(t, (30, 3 * HOUR), (60, 4 * DAY)))  # its owner is at work: only a lapse opens it
                    self.resets(t, secs)
                    d, targets, _ = self.agree()
                    self.assertEqual(targets, [t] if starts else [], d["accounts"][t])
        # A longer kill grace leaves no room before the expiry.
        self.new()
        self.only("claude:personal2")
        self.read("claude:personal2", usage("claude:personal2", (30, 3 * HOUR), (60, 4 * DAY)))
        self.resets("claude:personal2", 31 * 60)
        self.env["DELEGATE_KILL_GRACE"] = str(31 * 60 - 60 * cli.LAPSE_MIN_RUN + 30)
        self.assertGreater(int(self.env["DELEGATE_KILL_GRACE"]), grace)
        d, targets, _ = self.agree()
        self.assertEqual(targets, [])
        self.assertIn("expires too soon", d["accounts"]["claude:personal2"]["why"])

    def test_the_callers_own_limits_count_in_how_long_an_agy_run_holds(self):
        self.only("agy:personal2")
        self.env.update(DELEGATE_TIMEOUT="120", DELEGATE_KILL_GRACE="7")
        with self.machine():
            seen, real = [], cli.mark_slot
            with um.patch.object(cli, "mark_slot", lambda lock, secs: seen.append(secs) or real(lock, secs)):
                self.assertEqual(self.run_it()[1], ["agy:personal2"])
        self.assertEqual(seen, [127])

    def test_the_marks_say_which_answers_a_run_may_change(self):
        """no mark where nothing is read again, a mark where it is."""
        self.only("codex:personal")
        old = b.SHARED_PROBE_MAX_AGE + 60
        self.read("claude:work", METERED["claude:work"], age=99999)  # LOCAL: evaluated by the view itself
        self.read("codex:personal2", usage("codex:personal2", (0, HOUR), (50, 3 * DAY)), age=old)  # unavailable, read lately: skipped unread
        self.read("claude:personal2", usage("claude:personal2", (90, HOUR), (60, 4 * DAY)), age=old)  # has room: read again
        self.assertEqual(self.decision()["unconfirmed"], ["claude:personal2"])
        self.read("claude:personal2", "logged out: a run failed: 401", age=cli.SHARED_RECHECK + 60, hold_until=time.time() + 900)  # held
        self.assertEqual(self.decision()["unconfirmed"], [])
        self.lapse("claude:personal2", 95)
        self.cache["claude:personal2"]["at"] -= old
        for k in range(cli.LAPSE_SLOTS):  # full: refused unread, whatever a new reading would say
            self.assertEqual(self.decision()["unconfirmed"], ["claude:personal2"], k)
            self.hold("claude:personal2", 60, k)
        self.assertEqual(self.decision()["unconfirmed"], [])

    def test_this_sessions_own_shared_account(self):
        """this session on claude:personal2; no home for codex:personal2; a timer's call."""
        self.env["CLAUDE_CONFIG_DIR"] = f"{HOME}/.claude-per2"
        self.only("claude:personal2", "codex:personal")
        d, targets, _ = self.agree()
        self.assertEqual((d["accounts"]["claude:personal2"]["why"], targets), ("this session's own account", ["codex:personal"]))
        self.new()
        shutil.rmtree(f"{HOME}/.codex-personal2")
        self.only("codex:personal2", "codex:personal")
        d, targets, _ = self.agree()
        self.assertEqual((d["accounts"]["codex:personal2"]["state"], targets), ("left out", ["codex:personal"]))
        self.assertIn("not set up", d["accounts"]["codex:personal2"]["why"])
        self.new()
        self.only("claude:personal2", "agy:personal2")
        self.env["DELEGATE_SCHEDULED"] = "1"
        d, targets, _ = self.agree()
        self.assertEqual((targets, {t for t in d["accounts"] if b.TARGETS[t].other}), ([], set()))

    def test_other_callers(self):
        """A Codex or agy session, or one inside a Claude session: the same answer in the view and the run, and no Claude hook."""
        for env, first in (({"CODEX_THREAD_ID": "x"}, "agy:personal"), ({"ANTIGRAVITY_AGENT": "1"}, "codex:personal"),
                           ({"CODEX_THREAD_ID": "x", "CLAUDECODE": "1"}, "agy:personal")):
            with self.subTest(env=env):
                self.new()
                self.only("agy:personal", "codex:personal")
                self.env = env
                _, targets, _ = self.agree()
                self.assertEqual(targets, [first])
                self.assertIsNone(self.hooks()[0])

    def surging(self, t, week=80):
        self.read(t, usage(t, (90, 2 * HOUR), (week, 20 * HOUR)), ratio={"d5": 200.0, "dw": 20.0})

    def test_a_surging_account_goes_first_and_the_hooks_say_so_only_where_a_run_takes_it(self):
        self.only("agy:personal", "codex:personal")
        self.surging("codex:personal")
        _, targets, _ = self.agree()
        self.assertEqual(targets, ["codex:personal"])
        self.assertIn("delegate SURGE: codex:personal will", self.hooks()[1])
        self.new()
        self.only("agy:personal", "codex:personal")
        self.surging("agy:personal")
        self.platform = "darwin"  # its login is out of the box's reach there
        _, targets, _ = self.agree()
        self.assertEqual(targets, ["codex:personal"])
        with self.machine():
            text = self.said(b.main, [], cli.decision_for)
        for said in (self.hooks()[1], text):
            self.assertNotIn("SURGE on", said)
            self.assertNotIn("delegate SURGE", said)

    def test_what_the_hooks_leave_out(self):
        """a reading over NUDGE_MAX_AGE, a work account that takes a run only now and then; and no advice to use
        subagents freely while they are refused."""
        spent = usage("claude:personal", (0, 2 * HOUR), (50, 3 * DAY))
        self.only("codex:personal")
        self.read("claude:personal", spent)
        self.cache["codex:personal"]["at"] -= cli.NUDGE_MAX_AGE + 60
        self.assertIsNone(self.hooks()[0])
        self.new()
        self.only("codex:work")
        self.read("claude:personal", spent)
        self.read("codex:work", METERED["codex:work"])
        self.assertIn("Room: codex:work (metered).", self.hooks()[0][2])
        self.work_budget(99)
        self.assertIsNone(self.hooks()[0])
        self.new()  # nearly spent AND about to lapse
        self.read("claude:personal", usage("claude:personal", (90, 2 * HOUR), (9, HOUR)), ratio={"d5": 200.0, "dw": 10.0})
        gate, nudge = self.hooks()
        self.assertEqual(gate[0], "deny")
        self.assertNotIn("use built-in subagents freely", nudge)

    def test_another_persons_new_week_is_not_offered_by_the_hook(self):
        self.read("claude:personal2", usage("claude:personal2", (100, HOUR), (90, -60)))
        self.assertNotIn("would lapse", self.hooks()[1])

    def test_a_model_only_pool_that_is_empty(self):
        """The one model's week is spent, the account's is not: Opus while the account's own week lapses, Sonnet always."""
        for model, week, starts in (("opus", 4 * DAY, True), ("opus", 10 * HOUR, True), ("sonnet", 4 * DAY, False), ("sonnet", 10 * HOUR, True)):
            with self.subTest(model=model, week=week):
                self.new()
                self.only("claude:personal2")
                pools = usage("claude:personal2", (90, 3 * HOUR), (60, week)) + [pool(f"week {model}", 0, 7 * DAY, week, model)]
                self.read("claude:personal2", pools)
                _, targets, _ = self.agree()
                self.assertEqual(targets, ["claude:personal2"] if starts else [])

    def test_a_reading_from_the_future(self):
        """Another machine's clock, or this one's set back: the view and the run treat it alike."""
        for t in ("codex:personal", "claude:personal2", "agy:personal2"):
            for left in (0, 90):
                with self.subTest(t, left=left):
                    self.new()
                    self.only(t)
                    self.read(t, usage(t, (left, 3 * HOUR), (60, 4 * DAY)), age=-1800)
                    self.agree()

    def test_the_week_resets_between_the_view_and_the_run(self):
        """Out in the view, which names the time; a run a second later, past it, starts. The other way round (another person's
        account): "about to reset" on both sides of it, so nothing is spent from the owner's new week unread."""
        self.only("codex:personal")
        self.read("codex:personal", usage("codex:personal", (0, 1), (0, 1)))
        d = self.decision()
        self.assertEqual(d["targets"], [])
        self.assertIn("resets in now", d["accounts"]["codex:personal"]["why"])
        time.sleep(1.1)
        _, targets, _ = self.agree()
        self.assertEqual(targets, ["codex:personal"])
        self.new()
        self.only("claude:personal2")
        self.read("claude:personal2", usage("claude:personal2", (90, 1), (60, 1)))
        self.assertIn("about to reset", self.decision()["accounts"]["claude:personal2"]["why"])
        time.sleep(1.1)
        d, targets, _ = self.agree()

    def test_another_process_replaces_the_reading_between_the_view_and_the_run(self):
        """The run goes by the newest reading, and the next view agrees with it."""
        self.only("codex:personal", "agy:personal")
        first = self.decision()["targets"]
        self.read(first[0], usage(first[0], (0, HOUR), (50, 3 * DAY)))
        d, targets, _ = self.agree()
        self.assertNotEqual(targets, first)
        self.assertEqual(targets, d["targets"])

    def panel(self, n):
        with self.machine():
            code, targets, text, _ = self.run_it(diverse=n)
        return code, targets, text

    def test_a_panel_uses_only_accounts_the_view_calls_usable(self):
        for n in (2, 3):
            with self.subTest(n=n):
                self.new()
                self.hold("claude:personal2", 600)
                self.read("codex:personal2", usage("codex:personal2", (0, HOUR), (50, 3 * DAY)))
                ok = {t for t, x in self.decision()["accounts"].items() if x["state"] == "ok"}
                code, targets, _ = self.panel(n)
                self.assertEqual((code, len(targets)), (0, n))
                self.assertLessEqual(set(targets), ok)
        self.new()
        self.only()
        self.assertEqual(self.panel(3)[0], 3)

    def test_advice_and_pick_never_send_a_run_where_run_refuses(self):
        for t, five in (("claude:personal2", 14), ("claude:personal2", 60), ("codex:personal2", 95), ("agy:personal2", 95)):
            with self.subTest(t, five=five):
                self.new()
                self.only(t)
                self.lapse(t, five)
                with self.machine():
                    advice = next(x for x in json.loads(self.said(cli.cmd_advice, ["--json"]))["accounts"] if x["target"] == t)
                    pick = json.loads(self.said(cli.cmd_pick, ["--kind", "review", "--json"]))
                _, targets, _ = self.agree()
                self.assertEqual((advice["runs_now"] > 0, pick["action"], pick.get("target")),
                                 (bool(targets), "run" if targets else "skip", t if targets else None))

    def supervised(self):
        """The stand-in supervisor of a started run counts as alive, so the run is pending until it takes its slot."""
        for p in (um.patch.object(cli, "is_supervisor", lambda *_: True), um.patch.object(cli.os, "kill", lambda *_: None)):
            p.start()
            self.addCleanup(p.stop)

    def test_a_run_about_to_start_is_counted_like_one_going(self):
        """Its share of the 5h window, its place in a panel, how long it may last, and once only when it has its slot."""
        self.supervised()
        self.only("claude:personal2")
        self.lapse("claude:personal2", 40)  # room for one run of LAPSE_RUN_MAX, not for that and another of LAPSE_MIN_RUN
        with self.machine():
            self.assertIn("1 claude:personal2", self.start())
            self.assertNotIn("  started ", self.start())
            why = cli.decision_for(datetime.now(timezone.utc))["accounts"]["claude:personal2"]["why"]
        self.assertIn("still spend 33% of it", why)
        self.new()  # the second of two parallel targets takes its slot at once, a chain's second step in its turn
        with self.machine():
            for chain, n in ((False, 1), (True, 0)):
                self.start(target=["codex:personal", "agy:personal2"], chain=chain)
                self.assertEqual(cli.holding("agy:personal2"), n, chain)
                end = cli.free_at("agy:personal2", datetime.now(timezone.utc))
                self.assertAlmostEqual(end or 0, n * (time.time() + cli.run_limit({})), delta=30)
                run = f"{cli.RUNS}/{max(os.listdir(cli.RUNS))}"
                open(f"{run}/2.status", "w").close()  # refused before it had a slot, while the other one goes on
                self.assertEqual(cli.holding("agy:personal2"), 0)
                shutil.rmtree(run)

    def test_a_run_holds_its_account_once_and_for_as_long_as_its_child_may_last(self):
        self.supervised()
        grace, real = cli.limits.lookup(cli.limits.KNOBS["KILL_GRACE"])[0], Child.communicate
        cut = int((40 - b.SHARED_LAPSE_KEEP_5H) / cli.LAPSE_BURN * 60)
        for t, left, asked, timeout, lasts in (
                ("claude:personal2", None, None, None, 900), ("claude:personal2", None, "60", "60", 60),
                ("claude:personal2", None, "9999", "9999", 900), ("agy:personal2", None, "9999", "9999", 9999),  # (delegate.sh caps a shared one)
                ("claude:personal2", 40, None, "1200", 1200), ("claude:personal2", 40, "600", "600", 600),
                ("claude:personal2", 40, "9999", "1200", 1200), ("claude:personal2", 20, None, "562", 562)):
            with self.subTest(t, left=left, asked=asked):
                self.new()
                self.only(t)
                self.read(t, usage(t, (90, 4 * HOUR), (60, 4 * DAY)))
                if left:
                    self.lapse(t, left)
                self.env.update({"DELEGATE_TIMEOUT": asked} if asked else {})
                seen = []

                def popen(args, **kw):
                    if "_supervise" not in args:
                        with open(cli.slot_file(t, 0)) as f:
                            seen.append((kw["env"].get("DELEGATE_TIMEOUT"), float(f.read()) - time.time(), cli.holding(t)))
                    return Child(args, **kw)
                with self.machine(), um.patch.object(cli.subprocess, "Popen", popen):
                    self.assertEqual(self.run_it()[1], [t])
                self.assertEqual((seen[0][0], seen[0][2]), (timeout, 1))
                self.assertAlmostEqual(seen[0][1], lasts + grace, delta=5)

    def test_a_named_account_of_another_person_is_chosen_under_the_pick_lock(self):
        for target, locked in ((None, 1), (["agy:personal2"], 1), (["codex:personal"], 0)):
            with self.subTest(target), self.machine(), um.patch.object(cli, "take_pool_lock") as lock:
                self.start(target=target)
                self.assertEqual(lock.call_count, locked)

    def test_a_lapse_with_two_runs_frees_when_the_first_ends(self):
        self.only("claude:personal2")
        self.lapse("claude:personal2", 25)  # two at once by its 5h window
        for k, secs in enumerate((60, 300)):  # (what both may still spend leaves room for a third)
            self.hold("claude:personal2", secs, k)
        self.assertAlmostEqual(self.decision()["accounts"]["claude:personal2"]["free_at"], time.time() + 60, delta=30)

    def test_a_lapse_is_not_called_free_when_what_is_left_then_allows_fewer_runs(self):
        t = "claude:personal2"
        self.only(t)
        self.lapse(t, 36)  # three at once now; when the first ends its window has room for two, and two still hold it
        for k, secs in enumerate((100, 200, 300)):
            self.hold(t, secs, k)
        self.assertAlmostEqual(self.decision()["accounts"][t]["free_at"], time.time() + 300, delta=30)

    @unittest.skipUnless(shutil.which("timeout"), "delegate.sh needs timeout")
    def test_a_lookup_on_the_shared_codex_account_runs_on_the_model_that_models_names(self):
        with open(f"{HOME}/p.md", "w") as f:
            f.write("x")
        os.makedirs(f"{HOME}/tools", exist_ok=True)
        with open(f"{HOME}/tools/codex", "w") as f:
            f.write('#!/bin/bash\nwhile (($#)); do [[ $1 != -o ]] || o=$2; [[ $1 != -m ]] || m=$2; shift; done; echo "VERDICT: $m" >"$o"\n')
        os.chmod(f"{HOME}/tools/codex", 0o755)
        for tier, model in (("cheap", "gpt-6-luna"), ("balanced", "gpt-6.2-sol")):
            p = REAL_POPEN(["bash", f"{SCRIPTS}/delegate.sh", "codex:personal2", f"{HOME}/p.md", f"{HOME}/o.md"], text=True,
                           env={"HOME": HOME, "PATH": f"{HOME}/tools:{os.environ['PATH']}", "DELEGATE_SHARED_OK": "1", "DELEGATE_TIER": tier},
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.assertIn(f"delegate-model: {model}\n", p.communicate(timeout=60)[0])

    def test_a_voided_reading_that_says_empty_is_read_by_a_run_first(self):
        self.only()
        self.cache["codex:personal"]["invalid"] = True
        self.truth["codex:personal"] = usage("codex:personal", (90, 4 * HOUR), (60, 4 * DAY))
        d, targets, _ = self.agree()
        self.assertEqual((d["targets"], targets), ([], ["codex:personal"]))
        self.assertIn("it reads codex:personal first", d["summary"])

    def test_a_fenced_refusal_names_the_accounts_that_cannot_be_fenced(self):
        """agy has room and cannot run with the web off: that is the reason, and not a time to wait for."""
        self.only("agy:personal")
        with self.machine():
            code, _, text, _ = self.run_it(web="off")
        self.assertEqual(code, 3)
        self.assertIn("agy:personal: left out (cannot take this run's --web off", text)

    def test_a_run_still_starting_keeps_the_account_it_announced(self):
        """For a minute from its last plan.json, or for as long as `run` itself is alive and copying the tree."""
        gone = REAL_POPEN(["true"])
        gone.wait()
        self.supervised()
        self.only("agy:personal2")
        for ago, by, pid, n in ((40, None, 5, 1), (70, None, 5, 0), (300, os.getpid(), None, 1), (5, gone.pid, None, 0),
                                (70, os.getpid(), 5, 0), (1000, os.getpid(), None, 0)):
            with self.subTest(ago=ago, by=by, pid=pid), um.patch.object(cli.os, "kill", self.kill if by else lambda *_: None):
                started = time.time() - ago
                run = f"{cli.RUNS}/{datetime.fromtimestamp(started, timezone.utc):%Y%m%dT%H%M%S}-aaaaaa"
                os.makedirs(run)
                with open(f"{run}/plan.json", "w") as f:
                    json.dump({"targets": ["agy:personal2"], "started": started, "by": by, "pid": pid}, f)
                os.utime(f"{run}/plan.json", (started, started))
                self.assertEqual(len(cli.pending("agy:personal2")), n)
                shutil.rmtree(run)

    def test_a_dead_runs_reused_pid_does_not_keep_the_account_it_announced(self):
        """`run` was killed during its snapshot and its pid now belongs to another process: not the run that announced it."""
        self.supervised()
        self.only("agy:personal2")
        mine = cli.proc_start(os.getpid())
        if mine is None:
            self.skipTest("no /proc here")
        for by_start, n in ((mine, 1), (mine + 1000, 0), (None, 1)):
            started = time.time() - 30
            run = f"{cli.RUNS}/{datetime.fromtimestamp(started, timezone.utc):%Y%m%dT%H%M%S}-bbbbbb"
            os.makedirs(run)
            with open(f"{run}/plan.json", "w") as f:
                json.dump({"targets": ["agy:personal2"], "started": started, "by": os.getpid(), "by_start": by_start}, f)
            os.utime(f"{run}/plan.json", (started, started))
            self.assertEqual(len(cli.pending("agy:personal2")), n, by_start)
            shutil.rmtree(run)

    def test_a_run_that_waited_for_the_pick_lock_goes_by_the_reading_just_taken(self):
        """and does not ask the owner's account once more."""
        t = "claude:personal2"
        self.supervised()
        self.only(t)
        self.cache[t]["at"] -= 300
        with self.machine():
            lock = cli.take_pool_lock()

            def other():
                time.sleep(0.3)
                with b.cache_locked():
                    c = b.load_cache()
                    c[t]["at"] = time.time()
                    b.save_cache(c)
                lock.close()
            th = threading.Thread(target=other)
            th.start()
            with um.patch.object(b, "collect", um.Mock(side_effect=self.collect)) as collect:
                self.assertIn("  started ", self.start())
            th.join()
        self.assertNotIn(t, [c.args[0] for c in collect.call_args_list])

    def test_a_run_that_lost_its_slot_no_longer_counts_there(self):
        t = "agy:personal2"
        self.supervised()
        self.only(t, "codex:personal")
        with self.machine():
            self.start(target=[t])
            run = f"{cli.RUNS}/{max(os.listdir(cli.RUNS))}"
            with open(f"{run}/plan.json") as f:
                plan = json.load(f)
            self.hold(t, 1000)  # a lease or an older run got there first
            self.collected = []
            self.assertFalse(cli.run_one(run, 1, t, "p", plan)["ok"])
            self.collected = None
        self.assertEqual(cli.pending(t), [])

    def test_two_runs_announced_in_a_lapse_both_start(self):
        """What the pick counted for the first is what the first counts for itself: neither is refused by its own first step."""
        t, both = "claude:personal2", 0
        self.supervised()
        for left in (50, 55, 60):
            self.new()
            self.only(t)
            self.lapse(t, left)
            with self.machine():
                if any("  started " not in self.start() for _ in range(2)):
                    continue
                both, plans, res, met, real = both + 1, [], {}, threading.Barrier(2), cli.owner_ok
                for name in sorted(os.listdir(cli.RUNS)):
                    with open(f"{cli.RUNS}/{name}/plan.json") as f:
                        plans.append((f"{cli.RUNS}/{name}", json.load(f)))

                def ok(t, now):  # both read the account at the same time
                    met.wait(10)
                    got = real(t, now)
                    met.wait(10)
                    return got
                self.collected = []
                with um.patch.object(cli, "owner_ok", ok):
                    ths = [threading.Thread(target=lambda d=d, p=p: res.__setitem__(d, cli.run_one(d, 1, t, "p", p))) for d, p in plans]
                    for th in ths:
                        th.start()
                    for th in ths:
                        th.join()
                self.collected = None
                self.assertEqual([x["line"] for x in res.values() if not x["ok"]], [], left)
        self.assertTrue(both)

    def test_a_chain_reserves_only_its_first_account_from_the_start(self):
        t, seen = "agy:personal2", []
        self.supervised()
        self.only(t, "codex:personal")
        real = cli.snapshot
        with self.machine(), um.patch.object(cli, "snapshot", lambda cwd, d: (seen.append(cli.holding(t)), real(cwd, d))[1]):
            self.start(target=["codex:personal", t], chain=True)
            self.start(target=["codex:personal", t])
        self.assertEqual(seen, [0, 1])

    @unittest.skipUnless(shutil.which("timeout"), "delegate.sh needs timeout")
    def test_an_account_is_held_for_as_long_as_the_tool_runs(self):
        """With the real delegate.sh: when the supervisor is killed the tool goes on, and so does its hold; when the tool is
        done, a process it leaves behind keeps neither the account nor the run."""
        t, tools = "claude:personal2", f"{HOME}/tools"
        os.makedirs(tools, exist_ok=True)

        def child(script):
            with open(f"{tools}/claude", "w") as f:
                f.write(f"#!/bin/sh\necho $$ >{HOME}/tool\n{script}\necho 'VERDICT: ok'\n")
            os.chmod(f"{tools}/claude", 0o755)
            run = tempfile.mkdtemp(dir=HOME)
            os.mkdir(f"{run}/empty")
            with open(f"{run}/prompt.md", "w") as f:
                f.write("x")
            pid = os.fork()
            if not pid:
                code = 1
                with contextlib.suppress(BaseException):
                    self.collected = []
                    code = 0 if cli.run_one(run, 1, t, f"{run}/prompt.md", {"write": False, "workdir": f"{run}/empty"})["ok"] else 1
                os._exit(code)
            return pid

        def wait(what, secs=10):
            end = time.time() + secs
            while not what() and time.time() < end:
                time.sleep(0.05)
            return what()
        self.only(t)
        self.env["PATH"] = f"{tools}:{os.environ['PATH']}"
        with self.machine(), um.patch.object(cli.subprocess, "Popen", REAL_POPEN):
            pid = child("sleep 3")
            self.assertTrue(wait(lambda: os.path.exists(f"{HOME}/tool")))
            self.kill(pid, 9)
            os.waitpid(pid, 0)
            self.assertEqual(cli.held_slots(t), 1)
            self.assertTrue(wait(lambda: not cli.held_slots(t)))
            started = time.time()
            pid = child(f"sleep 20 >/dev/null 2>&1 </dev/null & echo $! >{HOME}/left")
            self.assertEqual(os.waitpid(pid, 0)[1], 0)
            with open(f"{HOME}/left") as f:
                self.addCleanup(self.kill, int(f.read()), 9)
            self.assertLess(time.time() - started, 15)
            self.assertEqual(cli.held_slots(t), 0)
            os.unlink(f"{HOME}/left")  # and neither does it when delegate-cli was killed before the tool was done
            pid = child(f"(sleep 20 >/dev/null 2>&1 </dev/null & echo $! >{HOME}/left); sleep 1")
            self.assertTrue(wait(lambda: os.path.exists(f"{HOME}/left") and open(f"{HOME}/left").read()))
            self.kill(pid, 9)
            os.waitpid(pid, 0)
            with open(f"{HOME}/left") as f:
                left = int(f.read())
            self.addCleanup(self.kill, left, 9)
            self.assertEqual(cli.held_slots(t), 1)
            self.assertTrue(wait(lambda: not cli.held_slots(t)))
            self.kill(left, 0)  # still there
            # `timeout` killed: its tool does not go on beside the next model, on an account that then reads as free
            shutil.rmtree(f"{HOME}/first", ignore_errors=True)
            pid = child(f"mkdir {HOME}/first 2>/dev/null && {{ echo $$ $PPID >{HOME}/pids; sleep 8; }}")
            self.assertTrue(wait(lambda: os.path.exists(f"{HOME}/pids") and open(f"{HOME}/pids").read()))
            with open(f"{HOME}/pids") as f:
                tool, limit = map(int, f.read().split())
            self.kill(limit, 9)
            os.waitpid(pid, 0)
            self.assertEqual(cli.held_slots(t), 0)
            state = REAL_POPEN(["ps", "-o", "stat=", "-p", str(tool)], stdout=subprocess.PIPE, text=True).communicate()[0].strip()
            self.assertIn(state[:1], ("", "Z"))  # gone, or not reaped yet

    def test_no_lease_on_an_account_a_run_was_just_announced_on(self):
        t = "agy:personal2"
        self.supervised()
        self.only(t)
        with self.machine():
            self.start()
            self.assertEqual(self.said(cli.cmd_lease, ["acquire", t, "--ttl", "5"]), "")

    def test_a_lapse_run_leaves_the_other_run_its_share_of_the_window(self):
        """What the run already going may still spend comes off this one's time: else both together go below the owner's margin."""
        self.only("claude:personal2")
        self.lapse("claude:personal2", 45)
        self.hold("claude:personal2", 600)
        seen, child = [], Child
        with self.machine(), um.patch.object(cli.subprocess, "Popen", lambda args, **kw: seen.append(kw.get("env")) or child(args, **kw)):
            self.assertEqual(self.run_it()[1], ["claude:personal2"])
        room = (45 - b.SHARED_LAPSE_KEEP_5H) / cli.LAPSE_BURN * 60 - 600
        self.assertAlmostEqual(int(seen[-1]["DELEGATE_TIMEOUT"]), room, delta=5)

    def advised(self, t):
        with self.machine():
            return next(x["runs_now"] for x in json.loads(self.said(cli.cmd_advice, ["--json"]))["accounts"] if x["target"] == t)

    def test_advice_asks_for_as_many_runs_as_start(self):
        """Started one after the other, each holding its slot for as long as it said it may."""
        t, counts = "claude:personal2", set()
        for left in (12, 40, 47, 48, 60, 81, 83, 100):
            for others in (0, 1):
                with self.subTest(left=left, others=others):
                    self.new()
                    self.only(t)
                    self.lapse(t, left)
                    if others:
                        self.hold(t, 600)
                    n, started = self.advised(t), 0
                    while self.run_it()[1] == [t]:
                        k = others + started
                        with open(cli.slot_file(t, k)) as f:
                            self.hold(t, float(f.read()) - time.time(), k)
                        started += 1
                    self.assertEqual(n, started)
                    counts.add(n)
        self.assertEqual(counts, {0, 1, 2, 3})
        self.new()
        self.read("agy:personal2", usage("agy:personal2", (90, 4 * HOUR), (60, DAY)))
        self.assertEqual(self.advised("agy:personal2"), 1)
        self.hold("agy:personal2", 600)
        self.assertEqual(self.advised("agy:personal2"), 0)

    def test_the_hook_names_the_tightest_window(self):
        self.only("codex:personal")
        self.read("claude:personal", usage("claude:personal", (0, 2 * HOUR), (50, 3 * DAY)))
        self.assertIn("Room: codex:personal 60%.", self.hooks()[0][2])

    def test_words_in_a_childs_output_are_not_a_run_that_did_not_start(self):
        for line, cls in (("FAIL codex:personal: not started: shared: owner active", "shared"),
                          ("FAIL codex:personal: error: the MCP server was not started: usage limit reached", "quota"),
                          ("FAIL codex:personal: error: the MCP server was not started", "other")):
            self.assertEqual(cli.fail_class(line), cls, line)

    def test_budget_shows_its_rows_under_a_bad_content_setting(self):
        self.env["DELEGATE_CONTENT"] = "typo"
        err = io.StringIO()
        with self.machine(), contextlib.redirect_stderr(err):
            text = self.said(b.main, [], cli.decision_for)
        self.assertIn("codex:personal", text)
        self.assertIn("what a run would do is not shown", err.getvalue())

    def test_quota_about_to_lapse_that_a_run_takes_is_not_called_unused(self):
        self.only("claude:personal2")
        self.lapse("claude:personal2", 90)
        with self.machine():
            text = self.said(cli.cmd_tokens, []).split("NEEDS ACTION")[1].split("\n\n")[0]
        mine = next(x for x in " ".join(text.split()).split("! ") if x.startswith("claude:personal2: week:"))
        self.assertIn("will lapse", mine)
        self.assertNotIn("not using it now", mine)

    def test_a_subagent_is_not_sent_to_the_shared_accounts_when_only_those_have_room(self):
        """`run` takes them, but the hook is about the user's own accounts: with none free the subagent goes ahead."""
        self.only("claude:personal2")
        steer, nudge = self.hooks()
        self.assertFalse(steer, steer)
        self.assertNotIn("claude:personal2", nudge)

    # ---- run --wait

    def waiting(self, secs, sleep=None, **kw):
        """`run --wait` with every sleep handed to `sleep` -> (exit code, targets, everything printed, seconds slept)."""
        slept, clock, start = [], [0.0], time.monotonic()  # the fake clock moves only by what is slept

        def nap(s):
            slept.append(s)
            clock[0] += s
            if sleep:
                sleep(len(slept))
        with um.patch.object(cli.time, "sleep", nap), um.patch.object(cli.time, "monotonic", lambda: start + clock[0]), self.machine():
            code, targets, text, _ = self.run_it(wait=secs, **kw)
        return code, targets, text, slept

    def test_a_waiting_run_starts_once_the_account_is_free_and_reads_nobody_meanwhile(self):
        for t in ("agy:personal2", "claude:personal2"):
            with self.subTest(t):
                self.new()
                self.only(t)
                held, reads = self.hold(t, 900), []

                def step(n):
                    reads.append(len(self.collected))
                    if n == 3:
                        held.close()
                code, targets, text, slept = self.waiting(300, step)
                self.assertEqual((code, targets, len(slept)), (0, [t], 3), text)
                self.assertIn(f"waiting up to 300s for {t} (free by ", text)
                self.assertEqual(text.count("waiting up to"), 1)
                self.assertEqual(len(set(reads)), 1, "the owner's account is not asked while a run waits")

    def test_a_waiting_run_lets_other_runs_choose_meanwhile(self):
        self.only("agy:personal2")
        held, got = self.hold("agy:personal2", 900), []

        def step(n):
            lock = cli.take_pool_lock(0)
            got.append(lock is not None)
            if lock:
                lock.close()
            if n == 2:
                held.close()
        self.assertEqual(self.waiting(300, step)[0], 0)
        self.assertEqual(got, [True, True])

    def test_of_many_waiting_runs_one_takes_the_account_that_frees(self):
        """Real processes: the others see it announced and go on waiting, then say so."""
        t = "agy:personal2"
        self.supervised()
        self.only(t)
        held, kids = self.hold(t, 900), []
        with self.machine(), um.patch.object(cli, "WAIT_POLL", 0.1):
            for _ in range(4):
                pid = os.fork()
                if not pid:
                    text = ""
                    with contextlib.suppress(BaseException):
                        text = self.start(wait=3)
                    os._exit(0 if f"1 {t}" in text else 3 if "Waited " in text and "busy with another" in text else 9)
                kids.append(pid)
            time.sleep(0.8)
            fcntl.flock(held, fcntl.LOCK_UN)  # (not only close: the children have the file too)
            self.assertEqual(sorted(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in kids), [0, 3, 3, 3])

    def test_a_run_waits_for_nothing_but_another_run(self):
        self.only()
        self.assertEqual(self.waiting(300)[::3], (3, []))
        self.new()
        self.only("agy:personal2")
        self.hold("agy:personal2", 900)
        code, _, text, slept = self.waiting(40)
        self.assertEqual((code, slept), (3, [15, 15, um.ANY]), text)
        self.assertIn("Waited 40s", text)
        self.assertIn("retry after", text)
        self.assertNotIn("Waited", self.waiting(0)[2])

    def test_a_waiting_run_never_chooses_without_the_pick_lock(self):
        self.only("agy:personal2")
        held, locks = self.hold("agy:personal2", 900), iter((True, False, True))
        real = cli.take_pool_lock
        with um.patch.object(cli, "take_pool_lock", lambda *a: real(*a) if next(locks) else None):
            code, targets, text, slept = self.waiting(300, lambda n: held.close())
        self.assertEqual((code, targets, len(slept)), (0, ["agy:personal2"], 2), text)

    def test_a_waiting_run_that_just_lost_the_account_does_not_give_up_on_it(self):
        """The run that got there first is done before this one looks again: the account is free, and nobody is busy."""
        self.only("agy:personal2")
        held, real, picks = self.hold("agy:personal2", 900), cli.pick_for_run, []

        def pick(*a, **kw):
            if kw.get("kind") != "review" or cli.CACHE_ONLY:  # (a look's own pick)
                return real(*a, **kw)
            picks.append(1)
            return ([], []) if len(picks) == 2 else real(*a, **kw)
        with um.patch.object(cli, "pick_for_run", pick):
            code, targets, text, slept = self.waiting(300, lambda n: held.close())
        self.assertEqual((code, targets, len(slept)), (0, ["agy:personal2"], 2), text)

    def test_a_wait_for_the_pick_lock_ends_with_the_wait(self):
        self.only("agy:personal2")
        held, real, asked = self.hold("agy:personal2", 900), cli.take_pool_lock, []

        def take(*wait):
            asked.extend(wait)
            return None if wait else real()
        with um.patch.object(cli, "take_pool_lock", take):
            self.assertEqual(self.waiting(40, lambda n: held.close())[0], 3)
        self.assertEqual([round(x) for x in asked], [25, 10, 1])

    def test_wait_takes_seconds_and_no_named_account(self):
        for kw in (dict(wait=-5), dict(wait=30, target=["agy:personal2"])):
            with self.machine():
                self.assertEqual(self.run_it(**kw)[0], 2, kw)

    # ---- the surfaces and flags agree() does not ask

    def own_spent(self):
        self.read("claude:personal", usage("claude:personal", (20, 2 * HOUR), (60, 4 * DAY)))  # its 5h window is at the floor

    def test_nothing_advises_the_subagents_the_hook_refuses(self):
        """`where`'s last line, a named refusal and a run whose flags leave the default run's account out."""
        for case, kw in (("own", dict(target=["claude:personal"])), ("logged out", dict(target=["codex:personal"])),
                         ("in place", dict(in_place=True))):
            with self.subTest(case):
                self.new()
                self.only("agy:personal")
                self.own_spent()
                self.read("codex:personal", "logged out: run codex login")
                self.assertEqual(self.hooks()[0][0], "deny")
                self.assertNotIn("use them for small work", self.lines()[2])
                with self.machine():
                    code, _, text, _ = self.run_it(**kw)
                self.assertNotEqual(code, 0)
                self.assertNotIn("(the Agent tool)", text)
                self.assertIn("agy:personal", text)

    def test_the_session_start_line_follows_the_content_class(self):
        for content, said in ((None, True), ("internal", False), ("personal", False)):
            with self.subTest(content):
                self.new()
                self.only("claude:personal", "codex:work")
                self.read("claude:personal", usage("claude:personal", (95, 4 * HOUR), (95, 2 * DAY)))
                self.read("codex:work", METERED["codex:work"])
                self.work_budget(90)
                if content:
                    self.env["DELEGATE_CONTENT"] = content
                self.assertEqual("instead of codex:work" in self.hooks()[1], said)
                self.assertEqual("when delegate has no target" in self.lines()[2], said)
                self.assertEqual(self.decision()["targets"], ["codex:work"] if content == "internal" else [])

    def test_a_baseline_pick_leaves_a_work_account_alone_until_its_next_run_is_due(self):
        for others, want in ((("codex:personal",), "codex:personal"), ((), "codex:work")):  # with nobody else it still runs
            with self.subTest(others):
                self.new()
                self.only("codex:work", *others)
                self.read("codex:work", METERED["codex:work"])
                self.read("codex:personal", usage("codex:personal", (90, HOUR), (20 if others else 0, 5 * DAY)))
                self.work_budget(60, last_run_ago=60)  # closer to its line than codex:personal
                with self.machine():
                    self.assertGreater(b.hold_gap("codex:work", datetime.now(timezone.utc)), 0)
                    got = json.loads(self.said(cli.cmd_pick, ["--kind", "review", "--json", "--baseline"]))
                self.assertEqual((got["target"], got["baseline"]), (want, True))

    def test_a_named_account_the_mac_box_shuts_out_is_refused(self):
        self.only("agy:personal")
        self.platform = "darwin"
        with self.machine():
            code, _, text, _ = self.run_it(target=["agy:personal"])
        self.assertNotEqual(code, 0)
        self.assertIn(self.decision()["accounts"]["agy:personal"]["why"], text)

    def test_advice_and_pick_name_no_account_run_refuses_outright(self):
        for case in ("mac", "no box", "own"):
            with self.subTest(case):
                self.new()
                t = "claude:personal2" if case == "own" else "agy:personal"
                self.only(t)
                self.read(t, usage(t, (95, 4 * HOUR), (80, 3 * DAY)))
                if case == "own":
                    self.lapse(t, 95)
                    self.env["CLAUDE_CONFIG_DIR"] = f"{HOME}/.claude-per2"
                self.platform, self.box = "darwin" if case == "mac" else "linux", case != "no box"
                with self.machine():
                    text = self.said(cli.cmd_advice, [])
                    advice = json.loads(self.said(cli.cmd_advice, ["--json"]))["accounts"]
                    pick = json.loads(self.said(cli.cmd_pick, ["--kind", "review", "--json"]))
                self.assertEqual([x["target"] for x in advice if x["runs_now"]], [])
                self.assertNotIn("UNATTENDED", text)
                if case != "own":  # (a scheduler may start a session there with agent-start)
                    self.assertEqual(pick["action"], "skip")

    def test_the_time_a_lapsing_account_frees_is_one_a_run_can_start_at(self):
        """the first of two runs ends in 2 min, but the second may still spend the window a third needs."""
        t = "claude:personal2"
        self.only(t)
        self.lapse(t, 40)
        self.hold(t, 120)
        self.hold(t, 1080, k=1)
        end = self.agree()[0]["accounts"][t]["free_at"]
        self.free_slots()
        left = time.time() + 1080 - end  # what the second still has at that time
        if left > 0:
            self.hold(t, left, k=1)
        self.assertEqual(self.agree()[1], [t])

    def test_a_named_refusal_says_busy_and_until_when(self):
        t = "claude:personal2"
        self.only(t)
        self.lapse(t, 60)
        self.hold(t, 1800)
        x = self.agree()[0]["accounts"][t]
        with self.machine():
            text = self.run_it(target=[t])[2]
        self.assertEqual(x["state"], "busy")
        self.assertIn(self.norm(x["why"]), self.norm(text))
        with self.machine():
            self.assertEqual(self.said(cli.cmd_lease, ["acquire", t, "--ttl", "30"]), "")

    def test_a_bad_time_limit_is_refused_before_a_run_is_said_to_start(self):
        for value, code in (("30m", 2), ("0", 2), ("600", 0), ("", 0)):
            with self.subTest(value):
                self.new()
                self.env["DELEGATE_TIMEOUT"] = value
                with self.machine():
                    self.assertEqual(self.run_it()[0], code)

    def test_agy_and_agy_claude_share_a_reading_but_no_figure(self):
        """Gemini on pace, Claude/GPT unused: `budget` lists each with its own, `advice` sends no run to agy."""
        gem, gpt = "agy:personal", "agy-claude:personal"
        both = usage(gem, (90, 3 * HOUR), (50, 3.5 * DAY)) + usage(gpt, (0, 3 * HOUR), (100, 3.5 * DAY))
        self.only(gem, gpt)
        for t in (gem, gpt):
            self.read(t, both)
        budget = lambda *a: self.said(b.main, [*a, gem])
        with self.machine():
            shown = budget() + str(json.loads(budget("--json"))["groups"])
            advice = {x["target"]: x for x in json.loads(self.said(cli.cmd_advice, ["--json"]))["accounts"]}
        self.assertIn("Gemini week", shown)
        self.assertNotIn("Claude/GPT", shown)
        self.assertEqual((advice[gem]["runs_now"], advice[gem]["urgency"]), (0, 0.0))
        self.assertGreater(advice[gem]["room_min"], 0)
        self.assertEqual(advice[gpt]["room_min"], 0)

    def test_a_spill_does_not_call_the_callers_own_accounts_full(self):
        self.only("codex:personal")
        self.hold("claude:personal2", 600)
        with self.machine():
            text = self.run_it(target=["claude:personal2"], spill=True)[2]
        self.assertNotIn("no other personal account has room", text)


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
        first, count = int(os.environ.get("DECISION_SEED") or 1), int(os.environ.get("DECISION_STATES") or 100)
        for seed in range(first, first + count):
            with self.subTest(seed=seed):
                self.state(random.Random(seed))
                self.agree(named=seed % 4 == 0, views=seed % 4 == 1)  # (each doubles the time)

    def test_what_a_pick_may_never_take_in_any_state(self):
        """Whatever the machine, a call with --write or --diverse never takes another person's account to write on, the same
        account of another person twice, more metered accounts than METERED_MAX, or a held shared account that is full."""
        first, count = int(os.environ.get("DECISION_SEED") or 1), max(int(os.environ.get("DECISION_STATES") or 100) // 4, 1)
        for seed in range(first, first + count):
            with self.subTest(seed=seed):
                self.state(random.Random(seed))
                for kw in ({"write": True, "in_place": True}, {"diverse": 3}, {"diverse": 3, "write": True, "in_place": True}):
                    with self.machine():
                        code, targets, text, _ = self.run_it(**kw)
                        if code == 0:
                            shutil.rmtree(text.split("\n")[0])
                        b._RUN_PLANS.clear()
                    info = f"\n{kw}: exit {code} {targets} {text}"
                    others = [t for t in targets if b.TARGETS[t].other]
                    self.assertFalse(kw.get("write") and others, info)
                    self.assertEqual(len(others), len(set(others)), info)
                    self.assertLessEqual(sum(t in METERED for t in targets), cli.METERED_MAX, info)
                    self.assertFalse(self.env.get("DELEGATE_SCHEDULED") and others, info)
                    self.assertFalse({"personal": "work", "internal": "personal"}.get(self.env.get("DELEGATE_CONTENT"))
                                     in {b.TARGETS[t].group for t in targets}, info)

    def test_no_reason_reaches_the_page_in_the_budgets_internal_words(self):
        """render.summary rewrites budget.py's reasons by their wording: a reason it stops matching would show raw."""
        first, count = int(os.environ.get("DECISION_SEED") or 1), max(int(os.environ.get("DECISION_STATES") or 100) // 4, 1)
        for seed in range(first, first + count):
            self.state(random.Random(seed))
            self.collected = []
            with self.machine():
                now = datetime.now(timezone.utc)
                rows = b.rows(list(b.TARGETS), now)
            self.collected = None
            for x in rows:
                text = cli.render.summary(x, now)
                for jargon in ("floor", "<=", "rolls over", "R=", "lapse:", "anchor reserve", "share so far"):
                    self.assertNotIn(jargon, text, f"seed {seed} {x['target']}: {x['why']}")
                self.assertTrue(text[0].isupper() and text.endswith("."), f"seed {seed} {x['target']}: {text}")


if __name__ == "__main__":
    unittest.main()
