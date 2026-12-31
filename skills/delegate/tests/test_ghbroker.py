"""ghbroker.py: which gh calls a delegated reviewer may make (reads only), and the spool round trip with the shim."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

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

    def test_api_flags_glued_or_grouped_are_not_a_way_round(self):
        for argv in (["api", "-XPOST", "repos/o/r/issues/1/comments"], ["api", "-iX", "POST", "x"], ["api", "x", "-iF", "a=b"],
                     ["api", "-iXDELETE", "repos/o/r/git/refs/heads/x"], ["api", "--method", "GET", "-XPUT", "x"],
                     ["api", "x", "-Fk=@/etc/passwd"], ["api", "x", "--input=-"], ["api", "x", "--hostname", "evil.example"],
                     ["api", "https://evil.example/x"], ["api", "x", "--unknown"], ["api", "x", "-fa=b"]):
            self.assertIsNotNone(ghbroker.check(argv), argv)

    def test_jq_words_inside_a_string_are_text_but_an_interpolation_is_code(self):
        view = ["pr", "view", "1", "--json", "title", "--jq"]
        for program in ('.title | contains("user-input")', '.title == "env"', '{"inputs": .title}', '."env"',
                        r'"\"env\" \\(env) \(.title)"', 'split("$ENV")'):
            self.assertIsNone(ghbroker.check([*view, program]), program)
        for program in (r'"\(env)"', r'"a\("b\(env.X)")"', r'"\((env))"', r'@sh "\(env)"', r'"\(")")\(env)"',
                        r'"\\\(env)"', '"x" + env.X', '.a#"\nenv', '.a # "\n, env # "', '"open env', r'"\(env',
                        '.["a"]|env', 'env"x"', '"x"env'):
            self.assertIsNotNone(ghbroker.check([*view, program]), program)

    def test_jq_cannot_print_the_environment_or_read_files(self):
        for argv in (["api", "-q", "$ENV.GH_TOKEN", "rate_limit"], ["pr", "view", "1", "--json", "title", "--jq", "$ENV"],
                     ["api", "x", "--jq", "env"], ["api", "x", "--jq=inputs"], ["issue", "view", "1", "-q", "input_filename"]):
            self.assertIsNotNone(ghbroker.check(argv), argv)
        self.assertIsNone(ghbroker.check(["api", "x", "--jq", ".environment.name"]))
        self.assertIsNone(ghbroker.check(["search", "prs", "env"]))  # only a jq flag makes the word matter
        view = ["pr", "view", "1", "--json", "number"]
        # pflag takes the program glued to -q, alone or in a cluster; a minus before `env` is jq's, not part of a name
        for flags in (["-qenv"], ["-qinputs"], ["-qinput"], ["-qinput_filename"], ["-q=env"], ["-cqenv"], ["-cq", "env"],
                      ["--jq", "-env"], ["--jq=0-env"], ["-q", "env-1"], ["-q-env"]):
            self.assertIsNotNone(ghbroker.check(view + flags), flags)
        self.assertIsNotNone(ghbroker.check(["api", "x", "--jq", "-env"]))
        for flags in (["-q.number"], ["-q", ".title"], ["--jq=.number"]):  # a name with env in it is not a program
            self.assertIsNone(ghbroker.check(view + ["-R", "owner/dev-env"] + flags), flags)

    def test_a_flag_before_the_subcommand_cannot_hide_it(self):
        for argv in (["pr", "-b", "view", "comment", "5"], ["pr", "-t", "view", "merge", "1", "--squash"],
                     ["issue", "-r", "view", "close", "3"], ["repo", "--x", "view", "delete", "o/r"],
                     ["pr", "view", "1", "-w=true"]):
            self.assertIsNotNone(ghbroker.check(argv), argv)
        self.assertIsNone(ghbroker.check(["pr", "--repo=o/r", "view", "1"]))

    def test_a_repository_on_another_host_is_refused(self):
        for argv in (["pr", "view", "1", "-R", "x.ghe.com/o/r"], ["pr", "view", "1", "--repo=x.ghe.com/o/r"],
                     ["pr", "view", "1", "-Rx.ghe.com/o/r"], ["pr", "view", "1", "-R"]):
            self.assertIsNotNone(ghbroker.check(argv), argv)
        self.assertIsNone(ghbroker.check(["pr", "view", "1", "-R", "o/r"]))

    # gh takes the host from a URL, a git address or HOST/OWNER/REPO as well. It sends GH_TOKEN to any *.ghe.com host,
    # and a request to any other host carries whatever the child put in it.
    def test_no_spelling_of_another_host_gets_through(self):
        # the dotless i matches "i" when case is ignored outside ASCII, and names another domain
        for host in ("x.ghe.com", "evil.example", "g\u0131thub.com", "www.g\u0131thub.com"):
            repo, pull = f"{host}/o/r", f"https://{host}/o/r/pull/1"
            for argv in (["repo", "view", repo], ["repo", "view", f"{repo}.git"], ["repo", "view", "--", repo],
                         ["repo", "view", "-t", "-b", "--json", "name", repo], ["repo", "view", f"https://{repo}"],
                         ["repo", "view", f" https://{repo}"], ["repo", "view", f"git@{host}:o/r"],
                         ["repo", "view", f"ssh://git@{repo}"], ["repo", "view", f"git://{repo}"],
                         ["repo", "view", f"git+ssh://{repo}"], ["repo", "view", f"git+https://{repo}"],
                         ["repo", "view", f"https://github.com@{repo}"], ["repo", "view", f"https://github.com:x@{repo}"],
                         ["repo", "view", f"https://github.com.{repo}"], ["pr", "view", pull],
                         ["pr", "view", f"HTTPS://{host}/o/r/pull/1"], ["pr", "diff", "--", f"http://{host}/o/r/pull/1"],
                         ["pr", "checks", pull], ["issue", "view", f"https://{host}/o/r/issues/1"],
                         ["pr", "view", "1", "-cR", repo], ["pr", "view", "1", f"-cR{repo}"],
                         ["pr", "view", "1", f"-cR={repo}"], ["release", "view", "v1", "-R", f"https://{repo}"],
                         ["repo", "view", "--", f"--a={repo}"]):
                self.assertIsNotNone(ghbroker.check(argv), argv)

    def test_github_com_urls_and_slashes_that_name_no_host_still_work(self):
        for argv in (["repo", "view", "https://github.com/o/r"], ["pr", "view", "https://github.com/o/r/pull/1"],
                     ["issue", "view", "https://github.com/o/r/issues/1"], ["gist", "view", "https://gist.github.com/abc"],
                     ["pr", "view", "feature/a/b"], ["release", "view", "v1/a/b"], ["api", "repos/o/r/contents/a/b"],
                     ["search", "code", "a/b/c"], ["repo", "view", "o/r", "--branch=feature/a/b"],
                     ["pr", "view", "1", "-cR", "o/r"], ["repo", "view", "github.com/o/r"],
                     ["pr", "view", "1", "-Rowner/r"], ["label", "list", "-Snew"],
                     ["pr", "view", "1", "--json", "title", "-qwalk(.)"],
                     ["pr", "list", "-lwork-in-progress"], ["pr", "list", "-SREADME"], ["pr", "list", "-Awes"],
                     ["repo", "view", "o/r", "--json", "description", "-q", '.description // "none"']):
            self.assertIsNone(ghbroker.check(argv), argv)

    def test_a_flag_value_is_not_taken_for_the_subcommand(self):
        self.assertIsNone(ghbroker.check(["pr", "-R", "o/r", "view", "1"]))
        self.assertIsNotNone(ghbroker.check(["pr", "-R", "o/r", "merge", "1"]))
        self.assertIsNotNone(ghbroker.check(["pr", "-cw", "view"]))

    def test_nothing_that_opens_a_browser_or_edits(self):
        # pflag takes `-w` before it reads the value glued to the flag after it
        for argv in (["pr", "view", "1", "--web"], ["pr", "view", "1", "-w"], ["pr", "view", "1", "--comments", "--edit"],
                     ["pr", "list", "-wRo/r"], ["pr", "list", "-wL5"], ["pr", "list", "-wSx y"], ["pr", "view", "1", "-cwq.url"]):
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
            f.write('#!/bin/sh\necho "gh-ran:$*"\necho "token-seen:${GH_TOKEN:-none}" >&2\necho "other-seen:${OTHER_SECRET:-none}" >&2\n[ "$2" = fail ] && exit 7\nexit 0\n')
        os.chmod(f"{self.tmp}/bin/gh", 0o755)
        env = {**os.environ, "PATH": f"{self.tmp}/bin:{os.environ['PATH']}", "GH_TOKEN": "sekrit", "OTHER_SECRET": "x"}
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
        self.assertIn("other-seen:none", p.stderr)  # and nothing else of the caller's environment did
        p = self.shim("pr", "merge", "5")
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("gh-ran", p.stdout)
        self.assertIn("not available here", p.stderr)

    def test_a_swapped_spool_directory_is_not_followed(self):
        self.assertEqual(self.shim("pr", "list").returncode, 0)  # the broker is up, with its directory open
        os.rename(f"{self.tmp}/spool", f"{self.tmp}/spool.real")
        os.makedirs(f"{self.tmp}/elsewhere")
        os.symlink(f"{self.tmp}/elsewhere", f"{self.tmp}/spool")
        with open(f"{self.tmp}/spool/req.dddddddd.json", "w") as f:
            json.dump(["pr", "list"], f)
        time.sleep(0.8)
        self.assertEqual(os.listdir(f"{self.tmp}/elsewhere"), ["req.dddddddd.json"], "nothing is done through the link")

    def test_output_that_is_cut_says_so_and_does_not_exit_0(self):
        with open(f"{self.tmp}/bin/gh", "w") as f:
            f.write(f"#!/bin/sh\nhead -c {ghbroker.MAX_OUT + 5} /dev/zero | tr '\\0' a\n")
        p = self.shim("pr", "diff", "1")
        self.assertEqual((p.returncode, len(p.stdout)), (1, ghbroker.MAX_OUT))
        self.assertIn("output cut", p.stderr)

    def test_a_continuous_writer_is_cut_off_before_timeout(self):
        with open(f"{self.tmp}/bin/gh", "w") as f:
            f.write("#!/bin/sh\necho started\nwhile :; do echo error >&2; sleep 0.01; done\n")
        with patch.object(ghbroker, "MAX_OUT", 32), patch.object(ghbroker, "TIMEOUT", 2):
            reply = ghbroker.handle(["run", "view", "--log"], {"PATH": f"{self.tmp}/bin:/bin"}, self.tmp)
        self.assertEqual((reply["rc"], reply["out"]), (1, "started\n"))
        self.assertTrue(reply["err"].startswith("error\n" * 5))
        self.assertIn("output cut", reply["err"])

    def test_the_broker_ends_once_its_spool_is_removed(self):
        self.assertEqual(self.shim("pr", "list").returncode, 0)  # the broker is up
        shutil.rmtree(f"{self.tmp}/spool")
        self.assertEqual(self.broker.wait(timeout=10), 0)

    def test_the_exit_status_comes_back(self):
        self.assertEqual(self.shim("api", "fail").returncode, 7)

    def test_the_shim_without_a_spool_says_so(self):
        p = subprocess.run([sys.executable, "-I", f"{SCRIPTS}/ghshim/gh", "pr", "list"], env={"PATH": os.environ["PATH"]},
                           capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("not available", p.stderr)

    def test_a_paginated_call_counts_once_against_the_command_limit(self):
        for i in range(401):
            with open(f"{self.tmp}/spool/.t", "w") as f:
                json.dump(["api", "repos/o/r/issues", "--paginate"] if i == 0 else ["pr", "list"], f)
            os.rename(f"{self.tmp}/spool/.t", f"{self.tmp}/spool/req.{i:08x}.json")
        last = self.served(f"{400:08x}", tries=600)
        self.assertIsNotNone(last)
        self.assertEqual(last["rc"], 2)
        self.assertIn("commands in one run", last["err"])
        self.assertIn("--paginate", self.served("00000000")["out"])
        self.assertEqual(self.served(f"{399:08x}")["rc"], 0)

    def test_a_forged_request_name_is_ignored(self):
        with open(f"{self.tmp}/spool/req.zz.json", "w") as f:
            json.dump(["pr", "list"], f)
        time.sleep(0.6)
        self.assertTrue(os.path.exists(f"{self.tmp}/spool/req.zz.json"), "only req.<hex id>.json files are served")


    # What a child can plant in the spool directory it writes to: nothing outside it is written, the broker lives on.
    def served(self, rid="deadbeef", tries=150):
        rsp = f"{self.tmp}/spool/rsp.{rid}.json"
        for _ in range(tries):
            if os.path.exists(rsp):
                with open(rsp) as f:
                    return json.load(f)
            time.sleep(0.1)
        return None

    def test_a_link_in_place_of_the_reply_file_is_not_written_through(self):
        target = f"{self.tmp}/victim"
        with open(target, "w") as f:
            f.write("keep")
        os.symlink(target, f"{self.tmp}/spool/.rsp.deadbeef")
        with open(f"{self.tmp}/spool/req.deadbeef.json", "w") as f:
            json.dump(["pr", "view", "5"], f)
        self.assertEqual(self.served()["rc"], 0)
        with open(target) as f:
            self.assertEqual(f.read(), "keep")

    def test_a_reply_name_that_is_a_directory_or_a_pipe_request_does_not_stop_the_broker(self):
        os.makedirs(f"{self.tmp}/spool/rsp.aaaaaaaa.json")
        os.mkfifo(f"{self.tmp}/spool/req.bbbbbbbb.json")
        with open(f"{self.tmp}/spool/req.aaaaaaaa.json", "w") as f:
            json.dump(["pr", "list"], f)
        time.sleep(0.8)
        with open(f"{self.tmp}/spool/req.cccccccc.json", "w") as f:
            json.dump(["pr", "view", "5"], f)
        self.assertEqual(self.served("cccccccc")["rc"], 0)
        self.assertIsNone(self.broker.poll())



if __name__ == "__main__":
    unittest.main()
