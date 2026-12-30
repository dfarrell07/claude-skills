"""Delegate's limits: where a value comes from, what is refused, the CLI, and that every knob is documented."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
DOC = os.path.join(HERE, "..", "references", "limits.md")
sys.path.insert(0, SCRIPTS)
for _k in [k for k in os.environ if k.startswith("DELEGATE_LIMIT")]:
    del os.environ[_k]
os.environ["DELEGATE_LIMITS_FILE"] = os.devnull
import limits  # noqa: E402


class Sources(unittest.TestCase):
    def setUp(self):
        self.k = limits.Knob("DEMO", 3, 1, 8, "demo")
        limits.PROBLEMS.clear()

    def test_default_then_file_then_environment(self):
        self.assertEqual(limits.lookup(self.k, env={}, values={}), (3, "default"))
        self.assertEqual(limits.lookup(self.k, env={}, values={"DEMO": 5})[0], 5)
        self.assertEqual(limits.lookup(self.k, env={"DELEGATE_LIMIT_DEMO": "6"}, values={"DEMO": 5})[0], 6)

    def test_a_bad_value_is_ignored_and_the_next_source_stands(self):
        for bad in (0, 9, 2.5, "x", True, [1], None):
            self.assertEqual(limits.lookup(self.k, env={}, values={"DEMO": bad})[0], 3, bad)
        self.assertEqual(limits.lookup(self.k, env={"DELEGATE_LIMIT_DEMO": "99"}, values={"DEMO": 5})[0], 5)

    def test_a_value_no_number_holds_is_ignored_not_raised(self):
        # json reads Infinity, 1e999 and NaN; a crash here would fail every import that registers a knob
        ratio = limits.Knob("RATIO", 1.5, 0.0, 2.0, "")
        for k in (self.k, ratio):
            for bad in (float("inf"), float("-inf"), float("nan"), 10 ** 400, "inf", "nan", "1e999"):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(limits.lookup(k, env={}, values={k.name: bad})[0], k.default, (k.name, bad))

    def test_a_number_too_long_to_decode_does_not_drop_the_other_limits(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "limits.json")
            with open(p, "w") as f:  # past Python's 4300-digit limit for int()
                f.write('{"HUGE": %s, "DEMO": 5}' % ("9" * 5000))
            with unittest.mock.patch.dict(os.environ, {"DELEGATE_LIMITS_FILE": p}):
                values = limits.file_values()
                self.assertEqual(limits.lookup(self.k, env={}, values=values)[0], 5)
                with contextlib.redirect_stderr(io.StringIO()):
                    huge = limits.Knob("HUGE", 3, 1, 10, "")
                    self.assertEqual(limits.lookup(huge, env={}, values=values)[0], 3)

    def test_floats_stay_floats_and_ints_stay_whole(self):
        f = limits.Knob("F", 1.5, 0.5, 4.0, "f")
        self.assertEqual(limits.parse(f, "2"), 2.0)
        self.assertIsInstance(limits.parse(f, 2), float)
        with self.assertRaises(ValueError):
            limits.parse(self.k, "2.5")

    def test_the_owners_margin_cannot_go_below_five_percent(self):
        import budget
        self.assertEqual(limits.KNOBS["SHARED_LAPSE_KEEP_5H"].lo, 5)
        self.assertEqual(budget.SHARED_LAPSE_KEEP_5H, 5)
        limits.load_all()
        hi = {n: limits.KNOBS[n].hi for n in limits.KNOBS}
        self.assertEqual(hi["SHARED_LAPSE_HOURS"], 36)
        self.assertLessEqual(hi["SHARED_5H_MAX_USED"], 95)
        self.assertLessEqual(hi["SHARED_5H_SPARE_USED"], 95)
        for name, default in (("TIMEOUT_SHARED", 900), ("TIMEOUT_LAPSE", 1800), ("MAX_USD_SHARED", 1.0), ("MAX_USD_LAPSE", 5.0)):
            self.assertEqual(hi[name], default, f"{name} can only go down")
        self.assertGreaterEqual(limits.KNOBS["LAPSE_SLOT_STEP"].lo, 10)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp)
        self.file = f"{self.tmp}/limits.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DELEGATE_LIMIT")}
        self.env["DELEGATE_LIMITS_FILE"] = self.file

    def run_cli(self, *args, **kw):
        env = {**self.env, **kw.get("env", {})}
        return subprocess.run([sys.executable, "-I", f"{SCRIPTS}/limits.py", *args], capture_output=True, text=True, env=env)

    def test_set_get_reset_round_trip(self):
        self.assertEqual(self.run_cli("get", "LAPSE_SLOTS").stdout.strip(), "3")
        self.assertEqual(self.run_cli("set", "LAPSE_SLOTS", "5").returncode, 0)
        with open(self.file) as f:
            self.assertEqual(json.load(f), {"LAPSE_SLOTS": 5})
        self.assertEqual(self.run_cli("get", "LAPSE_SLOTS").stdout.strip(), "5")
        self.assertEqual(self.run_cli("get", "LAPSE_SLOTS", env={"DELEGATE_LIMIT_LAPSE_SLOTS": "2"}).stdout.strip(), "2")
        self.assertEqual(self.run_cli("reset", "LAPSE_SLOTS").returncode, 0)
        self.assertEqual(self.run_cli("get", "LAPSE_SLOTS").stdout.strip(), "3")

    def test_set_refuses_a_value_out_of_range_or_an_unknown_name(self):
        r = self.run_cli("set", "LAPSE_SLOTS", "99")
        self.assertEqual(r.returncode, 2)
        self.assertIn("outside 1..8", r.stderr)
        self.assertFalse(os.path.exists(self.file))
        self.assertEqual(self.run_cli("set", "SHARED_LAPSE_KEEP_5H", "1").returncode, 2)
        r = self.run_cli("get", "NOPE")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no limit named NOPE", r.stderr)

    def test_a_changed_value_reaches_the_modules_and_the_shell(self):
        self.run_cli("set", "LAPSE_SLOTS", "2")
        self.run_cli("set", "TIMEOUT_LAPSE", "1200")
        out = subprocess.run([sys.executable, "-I", "-c",
                              f"import sys; sys.path.insert(0, {SCRIPTS!r}); import budget; print(budget.SHARED_PROBE_MAX_AGE)"],
                             capture_output=True, text=True, env=self.env).stdout.strip()
        self.assertEqual(out, "120")
        self.run_cli("set", "SHARED_PROBE_MAX_AGE", "200")
        out = subprocess.run([sys.executable, "-I", "-c",
                              f"import sys; sys.path.insert(0, {SCRIPTS!r}); import budget; print(budget.SHARED_PROBE_MAX_AGE)"],
                             capture_output=True, text=True, env=self.env).stdout.strip()
        self.assertEqual(out, "200")
        self.assertIn("LIMIT_TIMEOUT_LAPSE=1200", self.run_cli("shell").stdout)
        r = self.run_cli("list", "--json")
        rows = {x["name"]: x for x in json.loads(r.stdout)}
        self.assertEqual((rows["LAPSE_SLOTS"]["value"], rows["LAPSE_SLOTS"]["default"]), (2, 3))
        self.assertTrue(rows["LAPSE_SLOTS"]["source"].startswith("file "))

    def test_set_and_reset_are_refused_inside_a_delegated_run(self):
        r = self.run_cli("set", "LAPSE_SLOTS", "2", env={"DELEGATE_DEPTH": "1"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("inside a delegated run", r.stderr)
        self.assertFalse(os.path.exists(self.file))
        self.assertEqual(self.run_cli("get", "LAPSE_SLOTS", env={"DELEGATE_DEPTH": "1"}).returncode, 0)

    def test_set_and_reset_do_not_replace_a_file_they_cannot_read(self):
        for text in ("{not json", "[1]"):
            for args in (("set", "LAPSE_SLOTS", "5"), ("reset", "LAPSE_SLOTS")):
                with open(self.file, "w") as f:
                    f.write(text)
                p = self.run_cli(*args)
                self.assertEqual(p.returncode, 2, (text, args))
                self.assertIn(f"{self.file} is left as it is", p.stderr)
                with open(self.file) as f:
                    self.assertEqual(f.read(), text)

    def test_devnull_silently_selects_the_defaults(self):
        p = self.run_cli("get", "LAPSE_SLOTS", env={"DELEGATE_LIMITS_FILE": os.devnull})
        self.assertEqual((p.stdout.strip(), p.stderr), ("3", ""))

    def test_a_corrupt_file_leaves_the_defaults(self):
        with open(self.file, "w") as f:
            f.write("{not json")
        p = self.run_cli("get", "LAPSE_SLOTS")
        self.assertEqual(p.stdout.strip(), "3")
        self.assertIn(f"ignoring {self.file}", p.stderr, "a lowered cap going back to its default is not silent")
        with open(self.file, "w") as f:
            f.write('{"LAPSE_SLOTS": 5}')
        self.assertEqual(self.run_cli("get", "LAPSE_SLOTS").stderr, "", "a good file says nothing")


class Documented(unittest.TestCase):
    def test_the_reference_table_is_what_limits_markdown_prints(self):
        limits.load_all()
        want = [f"| `{x['name']}` | {x['default']} | {x['min']}..{x['max']} | {x['doc']} |" for x in limits.rows()]
        with open(DOC) as f:
            got = [ln for ln in f.read().splitlines() if ln.startswith("| `")]
        self.assertEqual(got, want, "references/limits.md differs from `limits.py markdown`: paste its output over the table")


if __name__ == "__main__":
    unittest.main()
