"""Grok: the allowance reader and the runner, with a stub `grok` and a throwaway home."""
import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)
os.environ["DELEGATE_LIMITS_FILE"] = os.devnull
import budget as b  # noqa: E402
import models  # noqa: E402

PERIOD = {"type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2027-01-01T00:00:00Z", "end": "2027-01-08T00:00:00Z"}

# `agent stdio` answers ACP (with a log line first, which the reader must skip); a run reports what it was given.
STUB = r"""#!/usr/bin/env python3
import json, os, sys
if "agent" in sys.argv:
    print("starting", flush=True)
    for line in sys.stdin:
        msg = json.loads(line)
        result = {"config": {"creditUsagePercent": 30, "currentPeriod": PERIOD}} if msg["method"] == "_x.ai/billing" else {}
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
elif os.path.exists(os.environ["GROK_HOME"] + "/signed-out"):
    sys.exit("Error: Not signed in. To authenticate without a browser, run:\n  grok login --device-code")
else:
    print("ARGS", " ".join(a for a in sys.argv[1:] if not a.startswith("--single=")))
    print("ENV", os.environ["GROK_HOME"], os.environ.get("GROK_DISABLE_API_KEY_AUTH"), os.environ.get("XAI_API_KEY"))
    try:
        open(os.environ["HOME"] + "/written", "w").close()
        print("HOME writable")
    except OSError:
        print("HOME read-only")
""".replace("PERIOD}", repr(PERIOD) + "}")


def billing(**config):
    return b.parse_grok({"result": {"config": config}})


class Allowance(unittest.TestCase):
    def test_week(self):
        [p] = billing(creditUsagePercent=30, currentPeriod=PERIOD)
        self.assertEqual((p.name, p.left, p.window, p.reset.day), ("7d", 70.0, timedelta(days=7), 8))

    def test_a_missing_percentage_in_a_period_is_zero_used(self):
        self.assertEqual(billing(currentPeriod=PERIOD)[0].left, 100.0)

    def test_monthly_legacy_shape(self):
        [p] = billing(monthlyLimit={"val": 200}, used={"val": 50}, billingPeriodStart="2027-01-01T00:00:00Z",
                      billingPeriodEnd="2027-02-01T00:00:00Z")
        self.assertEqual((p.name, p.left), ("31d", 75.0))

    def test_unknown_is_never_a_number(self):
        monthly = billing(monthlyLimit={"val": 200}, currentPeriod=PERIOD)  # no usage given: not a full allowance
        for got in (monthly, billing(), billing(creditUsagePercent=5), billing(currentPeriod={"end": "soon"})):
            self.assertEqual(got, "error: grok reported no allowance")

    def test_signed_out_reply(self):
        got = b.parse_grok({"error": {"message": "Authentication required", "data": "Run `grok login`"}})
        self.assertTrue(got.startswith("logged out: "), got)


class Routing(unittest.TestCase):
    def test_target(self):
        self.assertTrue(b.content_ok("grok:personal", "personal"))
        self.assertFalse(b.content_ok("grok:personal", "internal"))
        self.assertEqual(models.tier_models("grok:personal")["cheap"], "grok-4.5")


class Unboxed(unittest.TestCase):
    def test_left_out_without_a_box_and_when_writing(self):
        loader = importlib.machinery.SourceFileLoader("delegate_cli", os.path.join(SCRIPTS, "delegate-cli"))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader("delegate_cli", loader))
        loader.exec_module(cli)
        cli.box_usable, cli.b.unmade = lambda: False, lambda t: False
        self.assertIn("grok needs", cli.left_reason("grok:personal", None, False, False) or "")
        cli.box_usable = lambda: True
        self.assertIsNone(cli.left_reason("grok:personal", None, False, False))
        self.assertEqual(cli.left_reason("grok:personal", None, False, True), "grok takes no --write run")


def boxable():
    """Whether delegate.sh's box works here (not every CI machine, and never inside another sandbox)."""
    probe = ["sandbox-exec", "-p", "(version 1)(allow default)", "true"] if sys.platform == "darwin" else \
        ["bwrap", "--ro-bind", "/", "/", "--unshare-user", "true"]
    return bool(shutil.which(probe[0])) and subprocess.run(probe, capture_output=True, timeout=10).returncode == 0


class Stubbed(unittest.TestCase):
    def setUp(self):
        # Not under /tmp where the box runs: the Linux one hides it, stub and all. Elsewhere HOME may be read-only.
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix=".grok-test-", dir=os.path.expanduser("~") if boxable() else None))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home, bin_ = f"{self.tmp}/home", f"{self.tmp}/bin"
        os.makedirs(f"{self.home}/.grok-personal")
        os.makedirs(bin_)
        with open(f"{bin_}/grok", "w") as f:
            f.write(STUB)
        os.chmod(f"{bin_}/grok", 0o755)
        with open(f"{self.tmp}/prompt", "w") as f:
            f.write("hi")
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("DELEGATE_")},
                    "HOME": self.home, "PATH": f"{bin_}:{os.environ['PATH']}", "XAI_API_KEY": "k",
                    "DELEGATE_LIMITS_FILE": os.devnull}

    def login(self):
        open(f"{self.home}/.grok-personal/auth.json", "w").close()

    def read(self):
        code = "import sys; sys.path.insert(0, sys.argv[1]); import budget as b; print(b.collect('grok:personal', None))"
        return subprocess.run([sys.executable, "-I", "-c", code, SCRIPTS], env=self.env, capture_output=True,
                              text=True, timeout=60).stdout

    def run_grok(self, **env):
        p = subprocess.run(["bash", f"{SCRIPTS}/delegate.sh", "grok:personal", f"{self.tmp}/prompt", f"{self.tmp}/out"],
                           env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        try:
            with open(f"{self.tmp}/out") as f:
                return p.returncode, p.stderr, f.read()
        except OSError:
            return p.returncode, p.stderr, ""

    def test_signed_out_starts_nothing(self):
        os.remove(f"{self.tmp}/bin/grok")
        with open(f"{self.tmp}/bin/grok", "w") as f:
            f.write(f"#!/bin/sh\ntouch {self.tmp}/started\n")
        os.chmod(f"{self.tmp}/bin/grok", 0o755)
        self.assertIn("logged out: run `GROK_HOME=~/.grok-personal grok login`", self.read())
        rc, err, _ = self.run_grok()
        self.assertEqual((rc, err.startswith("signin failed: grok:personal")), (3, True), err)
        self.assertFalse(os.path.exists(f"{self.tmp}/started"))

    def test_a_cached_reading_does_not_outlive_a_logout(self):
        code = """import sys, time; sys.path.insert(0, sys.argv[1]); import budget as b
from datetime import datetime, timezone
b.load_cache = lambda: {"grok:personal": {"at": time.time(), "pools": "error: x", "by_run": True}}
b.collect, b.save_cache, b.kick = lambda t, now: "error: y", lambda c: None, lambda *a: None  # another account is read too
print(b.readings(["grok:personal", "codex:personal"], datetime.now(timezone.utc))["grok:personal"][0])"""
        out = subprocess.run([sys.executable, "-I", "-c", code, SCRIPTS], env=self.env, capture_output=True, text=True,
                             timeout=60).stdout
        self.assertTrue(out.startswith("logged out: "), out)

    def test_another_account_is_refused(self):
        self.login()
        p = subprocess.run(["bash", f"{SCRIPTS}/delegate.sh", "grok:work", f"{self.tmp}/prompt", f"{self.tmp}/out"],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stderr.startswith("unsupported: grok:work")), (2, True), p.stderr)

    def test_allowance_over_acp(self):
        self.login()
        self.assertIn("left=70.0", self.read())

    @unittest.skipUnless(boxable(), "no working sandbox here")
    def test_run_is_boxed_and_uses_the_plan(self):
        self.login()
        rc, err, out = self.run_grok()
        self.assertEqual(rc, 0, err)
        self.assertIn("--no-auto-update", out)
        self.assertIn("--model grok-4.6", out)
        self.assertIn(f"ENV {self.home}/.grok-personal 1 None", out)
        self.assertIn("HOME read-only", out)

    @unittest.skipUnless(boxable(), "no working sandbox here")
    def test_expired_login(self):
        self.login()
        open(f"{self.home}/.grok-personal/signed-out", "w").close()
        rc, err, _ = self.run_grok()
        self.assertEqual((rc, "signin failed: grok:personal" in err, "grok login" in err), (3, True, True), err)

    def test_unfenceable_runs_are_refused(self):
        self.login()
        for env in ({"DELEGATE_CONFINE": "1"}, {"DELEGATE_WEB": "off"}, {"DELEGATE_WRITE": "1"}):
            rc, err, _ = self.run_grok(**env)
            self.assertEqual((rc, err.startswith("unsupported: grok:personal")), (2, True), err)


if __name__ == "__main__":
    unittest.main()
