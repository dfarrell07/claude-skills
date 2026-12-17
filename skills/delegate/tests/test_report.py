"""delegate report: reads one Claude home's transcripts and delegate's run records, and summarizes them."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import report  # noqa: E402

NOW = datetime.now(timezone.utc)


def ts(minutes):
    return (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def turn(minutes, model, ctx, out=100, content=None):
    return {"type": "assistant", "timestamp": ts(minutes),
            "message": {"model": model, "content": content or [{"type": "text", "text": "x" * 40}],
                        "usage": {"input_tokens": 0, "output_tokens": out, "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": ctx}}}


def hook(minutes, out):
    return {"type": "attachment", "timestamp": ts(minutes),
            "attachment": {"type": "hook_success", "hookName": "PreToolUse:Agent", "hookEvent": "PreToolUse",
                           "stdout": json.dumps({"hookSpecificOutput": out})}}


class Report(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        proj = os.path.join(self.home, "projects", "-src-app")
        os.makedirs(os.path.join(proj, "s1", "subagents"))
        main = [
            {"type": "user", "timestamp": ts(50), "message": {"role": "user", "content": "do the thing"}},
            turn(49, "claude-opus-5-5", 250_000, content=[{"type": "tool_use", "id": "t1", "name": "Bash",
                                                           "input": {"command": "ls"}}]),
            {"type": "user", "timestamp": ts(48), "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "y" * 4000}]}},
            hook(47, {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                      "additionalContext": "delegate: this Explore subagent runs on haiku",
                      "updatedInput": {"model": "haiku"}}),
            hook(46, {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                      "permissionDecisionReason": "Built-in subagents are off while your pool is spent"}),
            {"type": "system", "subtype": "compact_boundary", "timestamp": ts(45)},
            turn(44, "claude-opus-5-5", 60_000),
            turn(60 * 24 * 30, "claude-opus-5-5", 900_000),  # outside the window: ignored
        ]
        with open(os.path.join(proj, "s1.jsonl"), "w") as f:
            f.write("\n".join(json.dumps(e) for e in main) + "\nnot json\n")
        sub = os.path.join(proj, "s1", "subagents", "agent-a")
        with open(sub + ".jsonl", "w") as f:
            f.write(json.dumps(turn(47, "claude-haiku-5-5", 20_000)) + "\n")
        with open(sub + ".meta.json", "w") as f:
            json.dump({"agentType": "Explore", "model": "claude-haiku-5-5"}, f)

    def test_summarizes_main_subagents_context_and_the_hook(self):
        s = report.collect(self.home, NOW - timedelta(days=1))
        self.assertEqual((s["turns"]["main"], s["turns"]["subagent"]), (2, 1))
        self.assertGreater(s["spend"]["main"], s["spend"]["subagent"])
        self.assertEqual(sorted(s["ctx"]), [60_000, 250_000])
        self.assertEqual(s["at_message"], [250_000])
        self.assertEqual((s["compactions"], s["after_compact"]), (1, [60_000]))
        self.assertEqual((s["steered"], s["refused"]), (1, 1))
        self.assertEqual(s["sub_models"], {"haiku": 1})
        self.assertEqual(s["growth_tool"]["Bash"], 1000)
        text = report.render(s, report.Counter(), self.home, NOW)
        self.assertIn("main", text)
        self.assertIn("1 steered, 1 refused", text)
        self.assertIn("compactions: 1", text)

    def test_a_message_written_as_several_records_counts_once(self):
        def part(content):  # Claude Code writes a record per content block, each with the whole message's usage
            e = turn(30, "claude-opus-5-5", 90_000, content=[content])
            e["message"]["id"] = "msg_1"
            return e

        proj = os.path.join(self.home, "projects", "-src-app")
        whole = report.collect(self.home, NOW - timedelta(days=1))["spend"]["main"]
        one = report.cost("claude-opus-5-5", part({})["message"]["usage"])
        with open(os.path.join(proj, "s2.jsonl"), "w") as f:
            f.write("\n".join(json.dumps(e) for e in [
                part({"type": "text", "text": "x"}), part({"type": "tool_use", "id": "t2", "name": "Read", "input": {}}),
                {"type": "user", "timestamp": ts(29), "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t2", "content": "y" * 4000}]}}]) + "\n")
        with open(os.path.join(proj, "s3.jsonl"), "w") as f:  # a resumed session copies the record
            f.write(json.dumps(part({"type": "text", "text": "x"})) + "\n")
        s = report.collect(self.home, NOW - timedelta(days=1))
        self.assertEqual((s["turns"]["main"], s["ctx"].count(90_000)), (3, 1))
        self.assertAlmostEqual(s["spend"]["main"], whole + one)
        self.assertEqual(s["growth_tool"]["Read"], 1000)  # every record's blocks are still seen

    def test_a_resumed_session_keeps_the_copied_turn_as_its_last_and_peak(self):
        first = turn(400, "claude-opus-5-5", 250_000)
        first["message"]["id"] = "msg_old"
        later = turn(10, "claude-opus-5-5", 150_000)
        later["message"]["id"] = "msg_new"
        proj = os.path.join(self.home, "projects", "-src-app")
        was = report.collect(self.home, NOW - timedelta(days=1))
        boundary = {"type": "system", "subtype": "compact_boundary", "uuid": "u-compact",
                    "timestamp": first["timestamp"]}
        last = {**boundary, "uuid": "u-last"}  # the original stopped here: the copy's first turn uses it
        # the copy's name sorts before the original's, and it is written one nanosecond later, which a float cannot tell
        for name, entries, ns in (("z-original", [boundary, first, last], 0),
                                  ("a-resumed", [boundary, first, last, later], 1)):
            path = os.path.join(proj, f"{name}.jsonl")
            with open(path, "w") as f:
                f.write("\n".join(json.dumps(e) for e in entries) + "\n")
            stamp = int(NOW.timestamp()) * 10**9 + ns
            os.utime(path, ns=(stamp, stamp))
        s = report.collect(self.home, NOW - timedelta(days=1))
        got = {x["session"]: (x["turns"], x["peak"]) for x in s["sessions"]}
        self.assertEqual(got["z-original"], (1, 250_000))
        self.assertEqual(got["a-resumed"], (1, 250_000))  # one turn of its own, after the copied one
        self.assertEqual(s["idle"]["4h"], {"turns": 1, "tokens": 150_000})
        self.assertEqual(s["compactions"], was["compactions"] + 2)  # each once, not its copy
        self.assertEqual(s["compact_unused"], was["compact_unused"])
        self.assertCountEqual(s["after_compact"], was["after_compact"] + [250_000, 150_000])

    def test_a_copy_neither_revives_nor_drops_a_pending_compaction(self):
        proj = os.path.join(self.home, "projects", "-src-app")
        def mine(ago, ctx, mid):
            e = turn(ago, "claude-opus-5-5", ctx)
            e["message"]["id"] = mid
            return e
        mark = lambda uid: {"type": "system", "subtype": "compact_boundary", "uuid": uid,
                            "timestamp": mine(400, 0, "-")["timestamp"]}
        was = report.collect(self.home, NOW - timedelta(days=1))
        twice = [mark("u-1"), mark("u-2"), mine(400, 70_000, "msg_a")]  # u-1 was compacted over: never used
        errored = [mine(400, 1000, "msg_b"), mark("u-3"), mine(390, 0, "msg_error")]  # u-3: no turn has used it
        for i, (name, entries) in enumerate((("b1", twice), ("b2", twice + [mine(20, 150_000, "msg_c")]),
                                             ("c1", errored), ("c2", errored + [mine(10, 150_000, "msg_d")]))):
            path = os.path.join(proj, f"{name}.jsonl")
            with open(path, "w") as f:
                f.write("\n".join(json.dumps(e) for e in entries) + "\n")
            os.utime(path, ns=(int(NOW.timestamp()) * 10**9 + i,) * 2)
        s = report.collect(self.home, NOW - timedelta(days=1))
        self.assertEqual(s["compactions"], was["compactions"] + 3)
        self.assertEqual(s["compact_unused"], was["compact_unused"] + 1)
        self.assertCountEqual(s["after_compact"], was["after_compact"] + [70_000, 150_000])

    def test_a_transcript_written_as_the_window_opens_is_read(self):
        since = NOW.replace(microsecond=1)
        entry = turn(0, "claude-opus-5-5", 1000)
        entry["timestamp"], entry["message"]["id"] = since.isoformat(), "msg_edge"
        path = os.path.join(self.home, "projects", "-src-app", "edge.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps(entry) + "\n")
        ns = int(since.timestamp()) * 10**9 + 1000
        os.utime(path, ns=(ns, ns))
        self.assertIn("edge", [x["session"] for x in report.collect(self.home, since)["sessions"]])
    def test_the_project_name_survives_a_home_under_a_projects_directory(self):
        home = os.path.join(self.home, "projects", "claude-home")
        shutil.copytree(os.path.join(self.home, "projects", "-src-app"), os.path.join(home, "projects", "-src-app"))
        s = report.collect(home, NOW - timedelta(days=1))
        self.assertEqual(list(s["project"]), ["-src-app"])

    def test_a_bad_window_since_is_a_usage_error(self):
        for bad in ("yesterday", ""):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
                report.main(["--window-since", bad, "--days", "0"])
            self.assertEqual(stop.exception.code, 2, bad)
            self.assertIn("--window-since", err.getvalue())

    def test_a_scheduled_call_reads_no_transcripts(self):
        """A timer's call must not open this home's session transcripts, whatever CLAUDE_CONFIG_DIR names."""
        opened = []
        real = report.collect
        report.collect = lambda *a, **k: opened.append(a) or real(*a, **k)
        self.addCleanup(setattr, report, "collect", real)
        saved = report.RUNS
        report.RUNS = os.path.join(self.home, "no-runs")  # never the real delegate run cache
        self.addCleanup(setattr, report, "RUNS", saved)
        for args in ([], ["--json"], ["--days", "30", "--window-since", "2026-01-01T00:00:00Z"]):
            err = io.StringIO()
            with unittest.mock.patch.dict(os.environ, {"DELEGATE_SCHEDULED": "1", "CLAUDE_CONFIG_DIR": self.home}), \
                    contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaises(SystemExit) as stop:
                report.main(args)
            self.assertEqual(stop.exception.code, 2, args)
            self.assertIn("scheduled", err.getvalue())
            self.assertEqual(opened, [], args)
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.home}), \
                contextlib.redirect_stdout(io.StringIO()):
            os.environ.pop("DELEGATE_SCHEDULED", None)
            report.main(["--days", "1"])
        self.assertEqual(len(opened), 1, "an ordinary call still reads them")

    def test_sessions_idle_resumes_forks_and_unused_compactions(self):
        proj = os.path.join(self.home, "projects", "-src-app")
        with open(os.path.join(proj, "s2.jsonl"), "w") as f:  # forked large, idle 5h, compacted at the end
            f.write("\n".join(json.dumps(e) for e in [
                turn(400, "claude-opus-5-5", 150_000), turn(390, "claude-opus-5-5", 160_000),
                turn(90, "claude-opus-5-5", 170_000), turn(80, "claude-opus-5-5", 50_000, out=10),
                {"type": "system", "subtype": "compact_boundary", "timestamp": ts(70)}]) + "\n")
        s = report.collect(self.home, NOW - timedelta(days=1))
        peaks = {x["session"]: x["peak"] for x in s["sessions"]}
        self.assertEqual(peaks, {"s1": 250_000, "s2": 170_000})
        self.assertEqual(s["fork_large"], 2)  # s1 opens at 250k too
        self.assertEqual(s["idle"], {"1h": {"turns": 1, "tokens": 170_000}, "4h": {"turns": 1, "tokens": 170_000}})
        self.assertEqual(s["compact_unused"], 1)
        s["window"] = report.window_split(s["sessions"], NOW - timedelta(minutes=100))
        self.assertEqual((s["window"]["before"]["sessions"], s["window"]["after"]["sessions"]), (1, 1))
        self.assertEqual(s["window"]["before"]["peak_max"], 170_000)
        text = report.render(s, report.Counter(), self.home, NOW)
        self.assertIn("1 never used after", text)
        self.assertIn("started after the cutoff: 1 sessions", text)

    def test_a_session_older_than_the_window_keeps_its_start_and_last_turn(self):
        proj = os.path.join(self.home, "projects", "-src-app")
        day = 60 * 24
        synthetic = turn(2 * day - 1, "<synthetic>", 0)
        with open(os.path.join(proj, "s3.jsonl"), "w") as f:
            f.write("\n".join(json.dumps(e) for e in [
                turn(10 * day, "claude-opus-5-5", 20_000), turn(10 * day - 1, "claude-opus-5-5", 150_000),
                synthetic, turn(2 * day - 2, "claude-opus-5-5", 155_000),
                {"type": "system", "subtype": "compact_boundary", "timestamp": ts(2 * day - 3)},
                {"type": "system", "subtype": "compact_boundary", "timestamp": ts(2 * day - 4)},
                turn(2 * day - 5, "claude-opus-5-5", 30_000)]) + "\n")
        s = report.collect(self.home, NOW - timedelta(days=7))
        s3 = next(x for x in s["sessions"] if x["session"] == "s3")
        self.assertEqual(s3["start"], ts(10 * day))
        self.assertEqual(s["fork_large"], 1, "only s1: s3 was already running")
        self.assertEqual(s["idle"]["4h"]["turns"], 1, "the resume after 8 days, despite the synthetic turn")
        self.assertEqual(s["compact_unused"], 1, "the first of two compactions in a row")
        split = report.window_split(s["sessions"], (NOW - timedelta(days=3)).replace(tzinfo=None))
        self.assertEqual(split["before"]["sessions"], 1)

    def test_prices_follow_the_model_family(self):
        u = {"output_tokens": 1_000_000}
        self.assertEqual(report.cost("claude-opus-5-5", u), 20)
        self.assertEqual(report.cost("claude-sonnet-5-5", u), 10)
        self.assertEqual(report.cost("claude-haiku-5-5", u), 0.5)
        hour = {"cache_creation_input_tokens": 1_000_000, "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
        self.assertAlmostEqual(report.cost("claude-opus-5-5", hour), 8)  # 1-hour writes: 2x the $4 input rate
        self.assertAlmostEqual(report.cost("claude-opus-5-5", {"cache_creation_input_tokens": 1_000_000}), 5)

    def test_runs_counts_only_runs_in_the_window(self):
        root = os.path.join(self.home, "runs")
        for name, started, ok in (("new", time.time() - 60, True), ("old", time.time() - 30 * 86400, True)):
            os.makedirs(os.path.join(root, name))
            with open(os.path.join(root, name, "plan.json"), "w") as f:
                json.dump({"started": started, "write": True}, f)
            with open(os.path.join(root, name, "1.status"), "w") as f:
                json.dump({"target": "codex:work", "ok": ok, "model": "gpt-6.2-sol"}, f)
        saved = report.RUNS
        report.RUNS = root
        self.addCleanup(setattr, report, "RUNS", saved)
        got = report.runs(NOW - timedelta(days=1))
        self.assertEqual((got["runs"], got["write"], got["codex:work ok"]), (1, 1, 1))
        self.assertEqual(got["model codex:work gpt-6.2-sol"], 1)
        self.assertIn("answered by: codex:work gpt-6.2-sol 1", report.render(report.collect(self.home, NOW), got,
                                                                             self.home, NOW))


if __name__ == "__main__":
    unittest.main()
