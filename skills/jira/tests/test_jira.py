#!/usr/bin/env python3
"""Offline tests for jira.sh: a shim stands in for acli, and PATH decides whether jq exists."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "jira.sh")
JQ = shutil.which("jq")

# Records its arguments, then prints the canned reply and exits with the canned code.
ACLI = """#!{python}
import json, os, sys
with open(os.environ["JIRA_TEST_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
with open(os.environ["JIRA_TEST_REPLY"]) as f:
    sys.stdout.write(f.read())
sys.exit(int(os.environ.get("JIRA_TEST_EXIT", "0")))
"""


def issue(labels, resolution=None, security=None):
    return json.dumps({"key": "EXAMPLE-1", "fields": {"labels": labels, "resolution": resolution, "security": security}})


class JiraScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = os.path.join(self.tmp.name, "bin")
        os.mkdir(self.bin)
        acli = os.path.join(self.bin, "acli")
        with open(acli, "w") as f:
            f.write(ACLI.format(python=sys.executable))
        os.chmod(acli, 0o700)
        os.symlink(shutil.which("true"), os.path.join(self.bin, "sleep"))  # No wait before the retry.
        self.log = os.path.join(self.tmp.name, "calls.jsonl")
        self.reply = os.path.join(self.tmp.name, "reply.json")

    def run_script(self, *args, reply="", jq=True):
        if jq:
            if not JQ:
                self.skipTest("jq is not installed")
            link = os.path.join(self.bin, "jq")
            if not os.path.exists(link):
                os.symlink(JQ, link)
        with open(self.reply, "w") as f:
            f.write(reply)
        # Only the shim directory is on PATH, so a missing jq link means no jq at all.
        env = {"PATH": self.bin, "HOME": self.tmp.name, "JIRA_TEST_LOG": self.log, "JIRA_TEST_REPLY": self.reply}
        return subprocess.run(["/bin/bash", SCRIPT, *args], env=env, capture_output=True, text=True, timeout=30)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [json.loads(line) for line in f]

    def test_view_without_jq_fails_before_calling_acli(self):
        result = self.run_script("view", "EXAMPLE-1", reply=issue(["Security"]), jq=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("needs jq", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.calls(), [])

    def test_view_warns_for_unresolved_cve(self):
        result = self.run_script("view", "EXAMPLE-1", reply=issue(["CVE-2026-0001"]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING: Unresolved CVE", result.stderr)
        self.assertEqual(json.loads(result.stdout)["key"], "EXAMPLE-1")

    def test_view_warns_for_security_label(self):
        result = self.run_script("view", "EXAMPLE-1", reply=issue(["Security", "CVE-2026-0001"], {"name": "Done"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING: This issue has security labels", result.stderr)

    def test_view_warns_for_a_security_label_in_any_case(self):
        # labels = Security finds these too: JQL ignores the case of a label
        for labels in (["security"], ["SECURITY-review"], ["docs", "security-tracking"]):
            with self.subTest(labels=labels):
                result = self.run_script("view", "EXAMPLE-1", reply=issue(labels))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("WARNING: This issue has security labels", result.stderr)
        result = self.run_script("view", "EXAMPLE-1", reply=issue(["cve-2026-0001"]))
        self.assertIn("WARNING: Unresolved CVE", result.stderr)

    def test_view_warns_for_a_security_level_without_labels(self):
        result = self.run_script("view", "EXAMPLE-1", reply=issue([], security={"id": "1", "name": "Example Staff"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING: This issue has security labels or a security level", result.stderr)
        fields = self.calls()[0][self.calls()[0].index("--fields") + 1]
        self.assertIn("security", fields.split(","))

    def test_view_without_security_labels_is_quiet(self):
        for labels in (["docs"], []):
            with self.subTest(labels=labels):
                result = self.run_script("view", "EXAMPLE-1", reply=issue(labels))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("WARNING", result.stderr)

    def test_view_warns_when_labels_cannot_be_checked(self):
        for reply in ("not json", issue([42]), '{"key": "EXAMPLE-1"}', '{"fields": {"labels": null}}'):
            with self.subTest(reply=reply):
                result = self.run_script("view", "EXAMPLE-1", reply=reply)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("WARNING: Could not check this issue's security labels", result.stderr)
                self.assertEqual(result.stdout.strip(), reply)

    def test_blank_query_or_key_is_refused_without_calling_acli(self):
        cases = [("search", "", "search requires a JQL query argument"),
                 ("search", " \t\n", "search requires a JQL query argument"),
                 ("view", "", "view requires an issue key argument"),
                 ("view", "  ", "view requires an issue key argument")]
        for command, value, error in cases:
            with self.subTest(command=command, value=value):
                result = self.run_script(command, value, reply="[]")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("ERROR: " + error, result.stderr)
                self.assertNotIn("retrying", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_my_issues_excludes_every_finished_status_and_has_no_cap(self):
        result = self.run_script("my-issues", reply="[]")
        self.assertEqual(result.returncode, 0, result.stderr)
        jql = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"
        self.assertEqual(self.calls(), [["jira", "workitem", "search", "--jql", jql, "--json", "--paginate"]])

    def test_no_output_is_a_failed_read(self):
        for args in (("my-issues",), ("search", "project = EXAMPLE"), ("view", "EXAMPLE-1")):
            with self.subTest(args=args):
                result = self.run_script(*args, reply="\n")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("ERROR: Jira command failed after 2 attempts", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(len(self.calls()), 2)
                os.remove(self.log)

    def test_search_passes_the_query_to_acli(self):
        result = self.run_script("search", "project = EXAMPLE", reply="[]")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [["jira", "workitem", "search", "--jql", "project = EXAMPLE", "--json", "--limit", "25"]])


if __name__ == "__main__":
    unittest.main()
