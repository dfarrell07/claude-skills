"""delegate report: reads one Claude home's transcripts and delegate's run records, and summarizes them."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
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
