"""Grok: the allowance reader and the runner, with a stub `grok` and a throwaway home."""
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
        self.assertEqual((p.name, p.left, p.window, p.reset.day), ("week", 70.0, timedelta(days=7), 8))

    def test_a_missing_percentage_in_a_period_is_zero_used(self):
        self.assertEqual(billing(currentPeriod=PERIOD)[0].left, 100.0)

    def test_monthly_legacy_shape(self):
        [p] = billing(monthlyLimit={"val": 200}, used={"val": 50}, billingPeriodStart="2027-01-01T00:00:00Z",
                      billingPeriodEnd="2027-02-01T00:00:00Z")
        self.assertEqual((p.name, p.left), ("31d", 75.0))

    def test_unknown_is_never_a_number(self):
        for got in (billing(), billing(creditUsagePercent=5), billing(currentPeriod={"end": "soon"})):
            self.assertEqual(got, "error: grok reported no allowance")

    def test_signed_out_reply(self):
        got = b.parse_grok({"error": {"message": "Authentication required", "data": "Run `grok login`"}})
        self.assertTrue(got.startswith("logged out: "), got)


class Routing(unittest.TestCase):
    def test_target(self):
        self.assertTrue(b.content_ok("grok:personal", "personal"))
        self.assertFalse(b.content_ok("grok:personal", "internal"))
        self.assertEqual(models.tier_models("grok:personal")["cheap"], "grok-4.5")


class Stubbed(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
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

    def test_allowance_over_acp(self):
        self.login()
        self.assertIn("left=70.0", self.read())

    def test_run_is_boxed_and_uses_the_plan(self):
        self.login()
        rc, err, out = self.run_grok()
        self.assertEqual(rc, 0, err)
        self.assertIn("--no-auto-update", out)
        self.assertIn("--model grok-4.6", out)
        self.assertIn(f"ENV {self.home}/.grok-personal 1 None", out)
        self.assertIn("HOME read-only", out)

    def test_expired_login(self):
        self.login()
        open(f"{self.home}/.grok-personal/signed-out", "w").close()
        rc, err, _ = self.run_grok()
        self.assertEqual((rc, "signin failed: grok:personal" in err), (3, True), err)

    def test_unfenceable_runs_are_refused(self):
        self.login()
        for env in ({"DELEGATE_CONFINE": "1"}, {"DELEGATE_WEB": "off"}):
            rc, err, _ = self.run_grok(**env)
            self.assertEqual((rc, err.startswith("unsupported: grok:personal")), (2, True), err)


if __name__ == "__main__":
    unittest.main()
