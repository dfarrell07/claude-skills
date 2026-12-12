"""ghbroker.py: which gh calls a delegated reviewer may make (reads only), and the spool round trip with the shim."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)
import ghbroker  # noqa: E402


class Check(unittest.TestCase):
    def test_reads_are_allowed(self):
        for argv in (["pr", "view", "12", "-R", "o/r"], ["pr", "diff", "12"], ["pr", "list"], ["pr", "checks", "3"],
                     ["issue", "view", "4"], ["run", "view", "9", "--log"], ["repo", "view", "o/r"],
                     ["search", "prs", "x"], ["release", "list"], ["api", "repos/o/r/pulls/1"],
                     ["api", "repos/o/r", "--jq", ".name"], ["api", "x", "--method=GET"], ["api", "-X", "GET", "x"]):
            self.assertIsNone(ghbroker.check(argv), argv)

    def test_writes_are_refused(self):
        for argv in (["pr", "merge", "1"], ["pr", "comment", "1", "-b", "x"], ["pr", "create"], ["pr", "close", "1"],
                     ["issue", "comment", "1"], ["issue", "create"], ["run", "rerun", "1"], ["repo", "delete", "x"],
                     ["repo", "edit"], ["release", "create"], ["auth", "token"], ["auth", "status"], ["secret", "list"],
                     ["ssh-key", "add"], ["workflow", "run", "x"], ["gist", "create"], ["alias", "set", "a", "b"],
                     ["extension", "install", "x"], ["codespace", "ssh"]):
            self.assertIsNotNone(ghbroker.check(argv), argv)

    def test_api_is_get_only(self):
        for argv in (["api", "-X", "POST", "x"], ["api", "--method", "DELETE", "x"], ["api", "--method=PATCH", "x"],
                     ["api", "x", "-f", "a=b"], ["api", "x", "-F", "a=b"], ["api", "x", "-fa=b"], ["api", "x", "--field", "a=b"],
                     ["api", "x", "--raw-field", "a=b"], ["api", "x", "--input", "f"], ["api", "graphql"],
                     ["api", "/graphql"], ["api", "graphql", "-f", "query=x"]):
            self.assertIsNotNone(ghbroker.check(argv), argv)

    def test_nothing_that_opens_a_browser_or_edits(self):
        for argv in (["pr", "view", "1", "--web"], ["pr", "view", "1", "-w"], ["pr", "view", "1", "--comments", "--edit"]):
            self.assertIsNotNone(ghbroker.check(argv), argv)

    def test_malformed_requests(self):
        for argv in ([], [""], ["-R", "o/r", "pr", "view"], [1], None):
            self.assertIsNotNone(ghbroker.check(argv), argv)


class RoundTrip(unittest.TestCase):
    """The shim and the broker over a spool dir, with a stub gh that records what it ran and a login it never shows."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        os.makedirs(f"{self.tmp}/bin")
        os.makedirs(f"{self.tmp}/spool")
        with open(f"{self.tmp}/bin/gh", "w") as f:
            f.write('#!/bin/sh\necho "gh-ran:$*"\necho "token-seen:${GH_TOKEN:-none}" >&2\n[ "$2" = fail ] && exit 7\nexit 0\n')
        os.chmod(f"{self.tmp}/bin/gh", 0o755)
        env = {**os.environ, "PATH": f"{self.tmp}/bin:{os.environ['PATH']}", "GH_TOKEN": "sekrit"}
        self.broker = subprocess.Popen([sys.executable, "-I", f"{SCRIPTS}/ghbroker.py", f"{self.tmp}/spool"], env=env)
        self.addCleanup(self.broker.wait)
        self.addCleanup(self.broker.terminate)

    def shim(self, *args):
        # the child's environment has no token and only the spool path
        env = {"PATH": os.environ["PATH"], "DELEGATE_GH_SPOOL": f"{self.tmp}/spool"}
        return subprocess.run([sys.executable, "-I", f"{SCRIPTS}/ghshim/gh", *args], env=env, capture_output=True,
                              text=True, timeout=30)

    def test_a_read_runs_with_the_brokers_login_and_a_write_does_not_run(self):
        p = self.shim("pr", "view", "5")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "gh-ran:pr view 5"))
        self.assertIn("token-seen:sekrit", p.stderr)  # the broker's own login reached gh, not the child
        p = self.shim("pr", "merge", "5")
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("gh-ran", p.stdout)
        self.assertIn("not available here", p.stderr)

    def test_the_exit_status_comes_back(self):
        self.assertEqual(self.shim("api", "fail").returncode, 7)

    def test_the_shim_without_a_spool_says_so(self):
        p = subprocess.run([sys.executable, "-I", f"{SCRIPTS}/ghshim/gh", "pr", "list"], env={"PATH": os.environ["PATH"]},
                           capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("not available", p.stderr)

    def test_a_forged_request_name_is_ignored(self):
        with open(f"{self.tmp}/spool/req.zz.json", "w") as f:
            json.dump(["pr", "list"], f)
        time.sleep(0.6)
        self.assertTrue(os.path.exists(f"{self.tmp}/spool/req.zz.json"), "only req.<hex id>.json files are served")


if __name__ == "__main__":
    unittest.main()
