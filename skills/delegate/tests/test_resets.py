#!/usr/bin/env python3
"""Usage-limit resets: the declared file, the advice, and the lapse they cause on another person's account."""
import contextlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)
for k in [k for k in os.environ if k.startswith("DELEGATE_LIMIT")]:
    del os.environ[k]
os.environ["DELEGATE_LIMITS_FILE"] = os.devnull
import budget as b  # noqa: E402
b.HITS_FILE = os.path.join(tempfile.mkdtemp(), "limit-hits.json")  # never this machine's recorded limits
import resets as r  # noqa: E402

NOW = datetime(2026, 12, 13, 16, 40, tzinfo=timezone.utc)
EXP = datetime(2026, 12, 16, 7, 59, tzinfo=timezone.utc)
WEEK_RESET = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
T = "claude:personal2"
_LATER = datetime.now(timezone.utc) + timedelta(days=2)  # the CLI refuses a past expiry: never hard-code one
LATER = _LATER.strftime("%Y-%m-%dT07:59:00")


def pools(left5=8, week=65, reset5=timedelta(hours=4, minutes=50), week_reset=WEEK_RESET, fable=None):
    ps = [b.Pool("session 5h", left5, b.H5, NOW + reset5), b.Pool("week", week, b.WEEK, week_reset)]
    if fable is not None:
        ps.append(b.Pool("week fable", fable, b.WEEK, week_reset, "fable"))
    return ps


def entry(kind, count=1, exp=EXP):
    return {"target": T, "kind": kind, "expires": exp, "count": count}


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp)
        self.file = f"{self.tmp}/resets.json"
        os.environ["DELEGATE_RESETS_FILE"] = self.file
        self.addCleanup(os.environ.pop, "DELEGATE_RESETS_FILE")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), "resets", *args],
                              capture_output=True, text=True, env={**os.environ, "HOME": self.tmp})  # `used` clears recorded limits

    def test_add_list_used_remove(self):
        self.assertEqual(self.run_cli("add", T, "weekly", LATER + "Z", "3").returncode, 0)
        self.assertEqual(self.run_cli("add", T, "5h", LATER + "-08:00").returncode, 0)  # a zone, any form
        got = {(e["kind"], e["count"]) for e in r.load()}
        self.assertEqual(got, {("weekly", 3), ("5h", 1)})
        self.assertEqual(self.run_cli("used", T, "weekly").returncode, 0)
        self.assertEqual([e["count"] for e in r.load() if e["kind"] == "weekly"], [2])
        self.assertEqual(self.run_cli("used", T, "5h").returncode, 0)  # the last one: the entry goes
        self.assertEqual([e["kind"] for e in r.load()], ["weekly"])
        self.assertEqual(self.run_cli("remove", T).returncode, 0)
        self.assertEqual(r.load(), [])

    def test_a_banked_reset_that_is_used_lifts_the_limit_a_run_was_told_of(self):
        now = datetime.now(timezone.utc)
        for t in (T, "codex:personal"):
            b.record_limit_hit(t, "try again at %s" % (now + timedelta(hours=3)).astimezone().strftime("%b %d, %Y %I:%M %p"), now)
        self.assertIsNotNone(b.limit_hit(T, now))
        r.save([entry("weekly", 2, now + timedelta(days=2))])
        self.assertEqual(r.main(["used", T, "weekly"]), 0)
        self.assertIsNone(b.limit_hit(T, now), "the click lifted it")
        self.assertIsNotNone(b.limit_hit("codex:personal", now), "another target's limit stands")

    def test_set_replaces_the_count_and_zero_removes(self):
        self.assertEqual(self.run_cli("set", T, "full", "3", LATER + "Z").returncode, 0)
        self.assertEqual([(e["kind"], e["count"]) for e in r.load()], [("full", 3)])
        self.assertEqual(self.run_cli("set", T, "full", "2").returncode, 0)  # the count only: the expiry stays
        self.assertEqual([(e["count"], e["expires"].day) for e in r.load()], [(2, _LATER.day)])
        self.assertNotEqual(self.run_cli("set", T, "5h", "1").returncode, 0, "no expiry known")
        self.assertEqual(self.run_cli("set", T, "full", "0").returncode, 0)
        self.assertEqual(r.load(), [])
        soon = datetime.now(timezone.utc)
        r.save([entry("full", exp=soon + timedelta(days=1)), entry("full", exp=soon + timedelta(days=2))])
        self.assertNotEqual(self.run_cli("set", T, "full", "1").returncode, 0, "two expiry times: not merged unasked")
        self.assertEqual(len(r.load()), 2)

    def test_the_first_week_refilling_reset_is_worth_the_lesser_of_the_week_used_and_what_the_windows_can_spend(self):
        w = r.RESET_WINDOW_WEEK
        es = [entry("full", 3, exp=NOW + timedelta(hours=36))]  # 7 windows before the expiry
        self.assertEqual(r.extra_pct(T, NOW, es), 3 * w, "week used unknown: a window each")
        self.assertEqual(r.extra_pct(T, NOW, es, week_used=20), 20 + 2 * w)
        self.assertEqual(r.extra_pct(T, NOW, es, week_used=90), 7 * w + 2 * w, "windows can spend only 7 x the window share")
        self.assertEqual(r.extra_pct(T, NOW, [entry("5h", 2)], week_used=90), 2 * w, "a 5h reset never refills the week")

    def test_a_full_reset_takes_the_better_of_a_window_and_a_week_refill(self):
        a = r.one(entry("full"), pools(left5=8), NOW)  # the window is nearly spent with hours to go
        self.assertEqual((a["kind"], a["action"]), ("full", "click"))
        self.assertTrue(a["text"].startswith("full reset: "))
        a = r.one(entry("full"), pools(left5=80), NOW)
        self.assertEqual(a["action"], "wait")

    def test_expiry_urgency_is_high_near_on_another_persons_account_and_mild_far_on_ones_own(self):
        soon = [entry("full", exp=NOW + timedelta(hours=6))]
        self.assertGreaterEqual(r.expiry_urgency(T, NOW, True, soon), 0.8)
        far = [{**entry("fable", exp=NOW + timedelta(days=86)), "target": "claude:personal"}]
        self.assertEqual(r.expiry_urgency("claude:personal", NOW, False, far), 0.1)
        near = [{**far[0], "expires": NOW + timedelta(days=2)}]
        self.assertGreater(r.expiry_urgency("claude:personal", NOW, False, near), 0.8)
        self.assertEqual(r.extra_pct(T, NOW, soon), r.RESET_WINDOW_WEEK)

    def test_bad_input_is_refused_and_a_broken_file_is_no_resets(self):
        for args in (("add", T, "monthly", LATER + "Z"), ("add", T, "5h", LATER),
                     ("add", "claude:nobody", "5h", LATER + "Z"), ("add", T, "5h", "x"),
                     ("add", T, "5h", LATER + "Z", "0"), ("used", T, "5h"),
                     ("add", "codex:personal", "5h", LATER + "Z"), ("add", T, "5h", "2026-12-01T07:59:00Z"),
                     ("remove", T, "bogus"), ("advice", "--jsn")):
            p = self.run_cli(*args)
            self.assertNotEqual(p.returncode, 0, args)
            self.assertNotIn("Traceback", p.stderr, args)
        with open(self.file, "w") as f:
            f.write("{not json")
        self.assertEqual(r.load(), [])

    def test_a_write_does_not_replace_a_file_it_cannot_read_in_full(self):
        good = json.dumps({"target": T, "kind": "5h", "expires": LATER + "Z", "count": 1})
        texts = ("{not json", '{"a": 1}', f'[{good}, {{"target": "x"}}]', f"[{good.replace(': 1', ': Infinity')}]")
        for text in texts:
            for args in (("add", T, "weekly", LATER + "Z"), ("set", T, "weekly", "1", LATER + "Z"), ("used", T, "5h"),
                         ("remove", T)):
                with open(self.file, "w") as f:
                    f.write(text)
                p = self.run_cli(*args)
                self.assertNotEqual(p.returncode, 0, (text, args))
                self.assertIn(f"{self.file} is left as it is", p.stderr, (text, args))
                self.assertNotIn("Traceback", p.stderr)
                with open(self.file) as f:
                    self.assertEqual(f.read(), text)

    def test_a_rewrite_keeps_what_the_other_entries_held(self):
        kept = {"target": T, "kind": "5h", "expires": "2099-01-01T00:00:00.500000Z", "count": 1, "note": "keep"}
        with open(self.file, "w") as f:
            json.dump([kept], f)
        self.assertEqual(self.run_cli("add", T, "weekly", LATER + "Z").returncode, 0)
        with open(self.file) as f:
            self.assertIn(kept, json.load(f))

    def test_an_entry_json_cannot_write_back_leaves_the_file_alone(self):
        good = json.dumps({"target": T, "kind": "5h", "expires": LATER + "Z", "count": 1})
        # how deep is too deep differs between Pythons: refused and untouched, or written back, never a traceback
        for extra in ("1e400", "[" * 100000 + "]" * 100000):
            text = f'[{good[:-1]}, "extra": {extra}}}]'
            with open(self.file, "w") as f:
                f.write(text)
            p = self.run_cli("add", T, "weekly", LATER + "Z")
            self.assertNotIn("Traceback", p.stderr)
            if p.returncode or extra == "1e400":
                self.assertIn(f"{self.file} is left as it is", p.stderr)
                with open(self.file) as f:
                    self.assertEqual(f.read(), text)
            self.assertEqual([n for n in os.listdir(os.path.dirname(self.file)) if n.startswith(".resets.")], [])
            listed = self.run_cli("list", "--json")
            self.assertNotIn("Infinity", listed.stdout)
            self.assertNotIn("Traceback", listed.stderr)

    def test_the_cli_is_refused_inside_a_delegated_run(self):
        p = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "delegate-cli"), "resets", "list"],
                           capture_output=True, text=True, env={**os.environ, "DELEGATE_DEPTH": "1"})
        self.assertNotEqual(p.returncode, 0)

    def test_a_reset_in_its_last_minutes_opens_no_lapse_and_credits_nothing(self):
        near = [entry("weekly", exp=NOW + timedelta(minutes=10))]
        self.assertIsNone(r.lapse_until(T, NOW, near))  # a run could outlast it: the same cutoff reset_extra uses
        both = near + [entry("weekly", exp=NOW + timedelta(hours=5))]
        self.assertEqual(r.lapse_until(T, NOW, both), NOW + timedelta(hours=5))
        self.assertEqual(r.CREDIT_LAST, timedelta(minutes=30))
        for left, opens in ((r.CREDIT_LAST, False), (r.CREDIT_LAST + timedelta(seconds=1), True),
                            (timedelta(hours=r.RESET_LAPSE_HOURS), True),
                            (timedelta(hours=r.RESET_LAPSE_HOURS, seconds=1), False)):
            with self.subTest(left=left):
                self.assertEqual(r.lapse_until(T, NOW, [entry("weekly", exp=NOW + left)]) is not None, opens)

    def test_set_zero_removes_every_expiry_and_list_says_how_long_ago_one_expired(self):
        soon = datetime.now(timezone.utc)
        r.save([entry("full", exp=soon + timedelta(days=1)), entry("full", exp=soon + timedelta(days=2))])
        self.assertEqual(self.run_cli("set", T, "full", "0").returncode, 0, "removing needs no expiry to pick")
        self.assertEqual(r.load(), [])
        line = r.fmt_entry(entry("5h", exp=NOW - timedelta(hours=2)), NOW)
        self.assertIn("expired 0d02h ago", line)
        self.assertNotIn("-", line.split("expires ", 1)[1].split("(", 1)[1])
        self.assertIn("(in 1d00h)", r.fmt_entry(entry("5h", exp=NOW + timedelta(days=1)), NOW))

    def test_expired_entries_are_not_active_and_lapse_until_is_the_soonest(self):
        es = [entry("5h", exp=NOW - timedelta(hours=1)), entry("weekly", exp=NOW + timedelta(hours=30)),
              entry("5h", exp=NOW + timedelta(hours=100))]
        self.assertEqual(len(r.active(es, T, NOW)), 2)
        self.assertEqual(r.lapse_until(T, NOW, es), NOW + timedelta(hours=30))
        self.assertIsNone(r.lapse_until(T, NOW, [entry("5h", exp=NOW + timedelta(hours=100))]))  # beyond RESET_LAPSE_HOURS
        self.assertIsNone(r.lapse_until("claude:personal", NOW, es))


class Advice(unittest.TestCase):
    def go(self, kind, ps, count=1, exp=EXP, now=NOW):
        return r.advice(T, ps, now, [entry(kind, count, exp)])

    def test_a_weekly_or_full_reset_waits_for_the_week_that_is_about_to_reset_anyway(self):
        ps = pools(week=0, week_reset=NOW + timedelta(hours=1))
        for kind in ("weekly", "full"):
            with self.subTest(kind):
                self.assertEqual(self.go(kind, ps, exp=NOW + timedelta(days=20))[0]["action"], "wait")

    def test_a_fable_reset_is_not_spent_on_a_share_the_week_reset_returns(self):
        ps = pools(week=50, week_reset=NOW + timedelta(minutes=10), fable=0)
        self.assertEqual(self.go("fable", ps, exp=NOW + timedelta(days=20))[0]["action"], "wait")

    def test_waiting_never_lets_a_reset_go_unused(self):
        ps = pools(week=50, week_reset=NOW + timedelta(hours=10), fable=0)  # too little time after it to run Fable down
        self.assertEqual(self.go("fable", ps, exp=NOW + timedelta(hours=12))[0]["action"], "click")
        ps = pools(week=0, week_reset=NOW + timedelta(days=1))  # two later refills, three resets: one is for now
        for count, first in ((3, "click"), (1, "wait")):
            with self.subTest(count=count):
                self.assertEqual(self.go("weekly", ps, count=count, exp=NOW + timedelta(days=10))[0]["action"], first)

    def test_using_a_reset_forgets_the_reading_from_before_the_click(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp)
        with unittest.mock.patch.object(b, "HOME", tmp), unittest.mock.patch.dict(os.environ, DELEGATE_RESETS_FILE=f"{tmp}/r.json"):
            os.makedirs(os.path.dirname(b.cache_path()))
            r.save([entry("weekly", 2, datetime.now(timezone.utc) + timedelta(days=9))])
            b.save_cache({T: {"at": 1, "pools": b.to_json(pools(week=0))}, "codex:work": {"at": 1, "pools": "logged out"}})
            with contextlib.redirect_stdout(io.StringIO()):
                r.main(["used", T, "weekly"])
            self.assertEqual(list(b.load_cache()), ["codex:work"])

    def test_a_5h_reset_is_clicked_when_the_window_is_nearly_spent_with_hours_to_go(self):
        a = self.go("5h", pools())[0]
        self.assertEqual(a["action"], "click")
        self.assertAlmostEqual(a["gain"], r.RESET_WINDOW_WEEK * 0.92, places=1)

    def test_a_5h_reset_waits_while_the_window_has_room_and_when_its_reset_is_near(self):
        self.assertEqual(self.go("5h", pools(left5=60))[0]["action"], "wait")
        self.assertEqual(self.go("5h", pools(left5=5, reset5=timedelta(minutes=40)))[0]["action"], "wait")

    def test_a_5h_reset_expiring_is_used_in_its_last_hours(self):
        a = self.go("5h", pools(left5=50, reset5=timedelta(hours=1)), exp=NOW + timedelta(hours=1))[0]
        self.assertEqual(a["action"], "click")
        self.assertIn("last chance", a["text"])

    def test_a_5h_reset_is_skipped_while_the_weekly_limit_would_stop_the_window(self):
        a = self.go("5h", pools(week=6))[0]
        self.assertEqual(a["action"], "skip")

    def test_weekly_resets_the_windows_cannot_spend_are_skipped(self):
        # 65% left, the weekly reset in 11h20m, expiry in 63h: windows spend about 8 * 12.7 = 101% in all, far under 65 + 100
        out = self.go("weekly", pools(), count=3)
        self.assertEqual([a["action"] for a in out], ["skip"] * 3)
        self.assertEqual(out[0]["gain"], 0.0)

    def test_later_weeks_refill_on_their_own_each_with_its_own_room(self):
        # the weekly reset is in a day; a banked weekly reset is good for 15 days: the 14 days after the refill are two weeks
        # of 100 each, the windows can spend 268.8 in a week, so each week needs 2 resets and 9 declared leave 5 surplus
        ps = pools(week_reset=NOW + timedelta(days=1))
        with unittest.mock.patch.object(r, "RESET_WINDOW_WEEK", 8.0):
            first, after = r.week_deficits(ps[1], NOW + timedelta(days=15), NOW)
            self.assertEqual((first, [round(d, 1) for d in after]), (0.0, [168.8, 168.8]))
            acts = [a["action"] for a in self.go("weekly", ps, count=9, exp=NOW + timedelta(days=15))]
        self.assertEqual(acts.count("skip"), 5)

    def test_weekly_resets_with_different_expiries_share_the_same_capacity(self):
        ps = pools(week=100, week_reset=NOW + b.WEEK)
        es = [entry("weekly", 3, NOW + timedelta(days=d)) for d in (14.5, 14)]
        acts = [a["action"] for a in r.advice(T, ps, NOW, es)]
        self.assertEqual(acts, ["wait"] * 4 + ["skip"] * 2)

    def test_an_early_click_only_refills_the_missing_part_of_the_week(self):
        ps = pools(week=90, week_reset=NOW + b.WEEK)
        es = [entry("weekly", exp=NOW + timedelta(hours=1)), entry("weekly", 2, NOW + timedelta(days=6))]
        acts = [a["action"] for a in r.advice(T, ps, NOW, es)]
        self.assertEqual(acts, ["click", "wait", "wait"])

    def test_a_week_without_a_reset_time_is_bounded_by_its_window(self):
        exp = NOW + 2 * b.WEEK
        ps = pools(week=100, week_reset=None)
        out = self.go("weekly", ps, count=5, exp=exp)
        self.assertEqual([a["action"] for a in out], ["wait"] * 4 + ["skip"])
        partial = self.go("weekly", pools(week=40, week_reset=None), exp=exp)
        self.assertIn("reset time unknown", partial[0]["text"])

    def test_a_short_last_week_does_not_pay_for_the_shortfall_of_the_full_ones(self):
        # Two full weeks short by 168.8 each and 70h of the next short by 12 need 2 + 2 + 1 resets.
        # Pooling the deficits would give only 4 for the combined 349.6.
        ps = pools(week_reset=NOW + timedelta(hours=10))
        with unittest.mock.patch.object(r, "RESET_WINDOW_WEEK", 8.0):
            _, after = r.week_deficits(ps[1], NOW + timedelta(hours=10 + 406), NOW)
            self.assertEqual([round(d, 1) for d in after], [168.8, 168.8, 12.0])
            self.assertEqual(sum(math.ceil(d / 100) for d in after), 5)
            _, after = r.week_deficits(ps[1], NOW + timedelta(hours=10 + 173), NOW)
            self.assertEqual([round(d, 1) for d in after], [168.8, 0.0])  # 5h into the next week: it holds them

    def test_a_weekly_reset_expiring_is_used_in_its_last_hours_unless_the_week_resets_by_then(self):
        far = NOW + timedelta(days=5)
        soon = NOW + timedelta(hours=1)
        a = self.go("weekly", pools(week=5, week_reset=far), exp=soon)[0]  # the windows could not spend it: still last chance
        self.assertEqual(a["action"], "click")
        self.assertIn("last chance", a["text"])
        self.assertAlmostEqual(a["gain"], 95.0)
        self.assertEqual(self.go("weekly", pools(week=5, week_reset=NOW + timedelta(minutes=30)), exp=soon)[0]["action"], "skip")
        # the week resets soon after the expiry: only what the windows can spend until then is gained, not the whole week
        # (and not what the week already holds: 5% left covers the 3/5 of a window's worth the windows can spend)
        a = self.go("weekly", pools(week=5, week_reset=NOW + timedelta(hours=3)), exp=soon)[0]
        self.assertEqual(a["action"], "skip")
        self.assertIn("not worth a click", a["text"])
        a = self.go("weekly", pools(week=1, week_reset=NOW + timedelta(hours=3)), exp=soon)[0]
        self.assertEqual(a["action"], "click")
        self.assertAlmostEqual(a["gain"], 3 / 5 * r.RESET_WINDOW_WEEK - 1)
        # whatever the 5h knob says: the week resetting at the expiry, or before it, is "resets anyway"
        self.assertEqual(self.go("weekly", pools(week=5, week_reset=soon), exp=soon)[0]["action"], "skip")
        self.assertEqual(self.go("weekly", pools(week=100, week_reset=far), exp=soon)[0]["action"], "skip")  # nothing to refill
        self.assertEqual(self.go("weekly", pools(week=50, week_reset=far), exp=NOW + timedelta(hours=3))[0]["action"], "skip")

    def test_a_weekly_reset_is_worth_a_click_only_when_the_week_runs_out_before_the_windows_do(self):
        # no weekly reset before expiry (it is 6 days away), 4% left, 40h to go: 8 windows * 8% = 64% > 4%
        far = NOW + timedelta(days=6)
        out = r.advice(T, pools(week=4, week_reset=far), NOW, [entry("weekly", 3, NOW + timedelta(hours=40))])
        self.assertEqual([a["action"] for a in out], ["click", "skip", "skip"])  # one refill covers it; the rest are surplus
        self.assertGreater(out[0]["gain"], 50)
        wait = r.advice(T, pools(week=40, week_reset=far), NOW, [entry("weekly", 1, NOW + timedelta(hours=40))])
        self.assertEqual(wait[0]["action"], "wait")  # 40% left: wait until it is at RESET_WEEKLY_BELOW

    def test_a_fable_reset_needs_the_fable_meter_and_gives_back_what_was_spent(self):
        far = NOW + timedelta(days=6)  # the week outlives the reset credit
        self.assertEqual(self.go("fable", pools())[0]["action"], "wait")  # no Fable meter in the reading
        a = self.go("fable", pools(fable=5, left5=30, week_reset=far))[0]
        self.assertEqual(a["action"], "click")
        self.assertGreater(a["gain"], 35)  # the refund, bounded by the 35% of the week spent, plus part of a window
        self.assertEqual(self.go("fable", pools(fable=70, week_reset=far))[0]["action"], "wait")

    def test_a_fable_reset_is_worth_its_refund_with_no_5h_window_open(self):
        far = NOW + timedelta(days=6)
        idle = [p for p in pools(fable=5, week_reset=far) if p.window > b.H5]  # Claude reports no 5h pool while none is open
        a = self.go("fable", idle)[0]
        self.assertEqual(a["action"], "click", a["text"])
        self.assertGreater(a["gain"], 30)
        self.assertEqual(self.go("5h", idle)[0]["action"], "wait")  # a 5h reset has nothing to refill
        unread = [p for p in idle if p.model]  # no weekly reading: the Fable meter still shows what comes back
        self.assertGreater(self.go("fable", unread)[0]["gain"], 30)

    def test_a_reading_from_before_its_reset_counts_as_a_full_pool(self):
        old = pools(left5=2, reset5=-timedelta(minutes=5))  # the 5h window already reset: 100% left again
        self.assertEqual(self.go("5h", old)[0]["action"], "wait")


class Lapse(unittest.TestCase):
    def setUp(self):  # a test that saves declarations must never touch the owner's file
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp)
        self.addCleanup(os.environ.pop, "DELEGATE_RESETS_FILE", None)
        os.environ["DELEGATE_RESETS_FILE"] = f"{tmp}/resets.json"

    def test_a_reset_opens_the_lapse_only_while_the_week_keeps_room_and_a_model_week_does_not_block_it(self):
        week = datetime(2026, 12, 19, tzinfo=timezone.utc)
        exp = NOW + timedelta(hours=30)
        low = [b.Pool("session 5h", 60, b.H5, NOW + timedelta(hours=3)), b.Pool("week", 30, b.WEEK, week)]
        self.assertFalse(b.shared_assess(low, NOW, reset_lapse=exp)[2].startswith("shared lapse"))  # under RESET_KEEP_WEEK
        opus = [*[b.Pool("session 5h", 60, b.H5, NOW + timedelta(hours=3)), b.Pool("week", 70, b.WEEK, week)],
                b.Pool("week opus", 90, b.WEEK, week, "opus")]
        self.assertEqual(b.shared_assess(opus, NOW, reset_lapse=exp)[0], "spare")

    def test_live_banked_resets_lift_the_share_cap_that_otherwise_blocks_the_week(self):
        week = NOW + timedelta(days=5)  # the real reading: 5h window empty of use, week 44% used > a 33% share
        ps = [b.Pool("session 5h", 100, b.H5, NOW + timedelta(hours=5)), b.Pool("week", 56, b.WEEK, week)]
        verdict, _, why = b.shared_assess(ps, NOW)
        self.assertEqual(verdict, "blocked")
        self.assertIn("share so far", why)
        verdict, _, why = b.shared_assess(ps, NOW, reset_lapse=NOW + timedelta(hours=6), reset_extra=24)
        self.assertEqual(verdict, "spare")
        self.assertTrue(why.startswith("shared lapse"), why)

    def test_what_banked_resets_refill_counts_toward_the_week_that_must_stay_open_and_the_5h_margin_still_holds(self):
        week = NOW + timedelta(days=5)
        exp = NOW + timedelta(hours=6)
        low = [b.Pool("session 5h", 100, b.H5, NOW + timedelta(hours=5)), b.Pool("week", 25, b.WEEK, week)]
        self.assertNotEqual(b.shared_assess(low, NOW, reset_lapse=exp)[0], "spare")  # alone, 25% left is under the keep
        self.assertEqual(b.shared_assess(low, NOW, reset_lapse=exp, reset_extra=24)[0], "spare")  # 25 + 24 > 40
        empty = [b.Pool("session 5h", 100, b.H5, NOW + timedelta(hours=5)), b.Pool("week", 0, b.WEEK, week)]
        self.assertEqual(b.shared_assess(empty, NOW, reset_lapse=exp, reset_extra=24)[0], "blocked")  # an empty week
        busy = [b.Pool("session 5h", 4, b.H5, NOW + timedelta(hours=3)), b.Pool("week", 56, b.WEEK, week)]
        self.assertEqual(b.shared_assess(busy, NOW, reset_lapse=exp, reset_extra=24)[0], "blocked")  # the owner's margin

    def test_a_target_with_live_declared_resets_is_credited_by_judge(self):
        self.addCleanup(os.environ.pop, "DELEGATE_RESETS_FILE", None)
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp)
        os.environ["DELEGATE_RESETS_FILE"] = f"{tmp}/resets.json"
        r.save([entry("full", 3, NOW + timedelta(hours=6))])
        ps = [b.Pool("session 5h", 100, b.H5, NOW + timedelta(hours=5)), b.Pool("week", 30, b.WEEK, NOW + timedelta(days=5))]
        self.assertEqual(b.judge(T, ps, NOW)[0], "spare")  # 30% left alone is under the keep: the credit opens it
        self.assertEqual(b.reset_extra(T, NOW), 3 * r.RESET_WINDOW_WEEK)
        r.save([entry("full", 3, NOW + timedelta(hours=6)), entry("full", 5, NOW + timedelta(hours=72))])
        self.assertEqual(b.reset_extra(T, NOW), 3 * r.RESET_WINDOW_WEEK)  # one beyond the lapse term adds nothing
        r.save([entry("full", 3, NOW + timedelta(minutes=20))])
        self.assertEqual(b.reset_extra(T, NOW), 0.0)  # in its last minutes a run could outlast it
        self.assertEqual(b.judge(T, ps, NOW)[0], "blocked")
        r.save([entry("full", 5, NOW + timedelta(hours=72))])
        self.assertEqual(b.judge(T, ps, NOW)[0], "blocked")
        r.save([])
        self.assertEqual(b.judge(T, ps, NOW)[0], "blocked")

    def test_a_5h_reset_adds_nothing_to_the_week_that_must_stay_open(self):
        r.save([entry("5h", 5, NOW + timedelta(hours=6))])
        ps = [b.Pool("session 5h", 100, b.H5, NOW + timedelta(hours=5)), b.Pool("week", 30, b.WEEK, NOW + timedelta(days=5))]
        self.assertEqual(b.reset_extra(T, NOW), 0.0)
        self.assertEqual(b.judge(T, ps, NOW)[0], "blocked")

    def test_the_window_about_to_reset_is_named(self):
        ps = [b.Pool("week", 80, b.WEEK, NOW + timedelta(days=4)),
              b.Pool("week sonnet", 100, b.WEEK, NOW + timedelta(minutes=6), b.SHARED_MODEL)]
        self.assertIn("week sonnet is about to reset", b.shared_assess(ps, NOW)[2])

    def test_the_credit_never_exceeds_what_the_week_lacks(self):
        week = NOW + timedelta(days=5)
        ps = [b.Pool("session 5h", 100, b.H5, NOW + timedelta(hours=5)), b.Pool("week", 90, b.WEEK, week)]
        self.assertTrue(b.shared_assess(ps, NOW, reset_lapse=NOW + timedelta(hours=6), reset_extra=500)[2].startswith("shared lapse"))
        keep = b.RESET_KEEP_WEEK
        try:
            b.RESET_KEEP_WEEK = 100  # (an owner's strictest setting: nothing a reset adds can open it)
            why = b.shared_assess(ps, NOW, reset_lapse=NOW + timedelta(hours=6), reset_extra=500)[2]
            self.assertFalse(why.startswith("shared lapse"), why)
        finally:
            b.RESET_KEEP_WEEK = keep

    def test_an_expired_declaration_is_named_not_dropped_in_silence(self):
        gone = [entry("full", 3, NOW - timedelta(hours=18))]
        self.assertEqual(r.active(gone, T, NOW), [])
        text = r.expired_notes(T, NOW, gone)
        self.assertEqual(len(text), 1)
        self.assertIn("full x3", text[0])
        self.assertIn("expired 18h ago", text[0])
        self.assertIn(f"delegate resets set {T} full 3 EXPIRES", text[0])  # the way to re-declare it if the app still shows them
        self.assertEqual(r.expired_notes(T, NOW, [entry("full", 3, NOW - timedelta(days=30))]), [])  # long gone: no clutter
        self.assertEqual(r.expired_notes(T, NOW, [entry("full", 3, NOW + timedelta(hours=1))]), [])  # live: not expired
        self.assertEqual(r.expired_notes("claude:personal", NOW, gone), [])  # another account's

    def test_an_entry_at_its_exact_expiry_is_expired_and_named_beside_a_live_one(self):
        at = entry("full", 2, NOW)
        live = entry("full", 3, NOW + timedelta(hours=6))
        self.assertEqual(r.active([at, live], T, NOW), [live])
        self.assertEqual(len(r.expired_notes(T, NOW, [at])), 1)
        r.save([at, live])
        ps = [b.Pool("session 5h", 100, b.H5, NOW + timedelta(hours=5)), b.Pool("week", 30, b.WEEK, NOW + timedelta(days=5))]
        lines = b.reset_lines(T, {"pools": ps}, NOW)
        self.assertTrue(any("expired" in x and "full x2" in x for x in lines), lines)
        self.assertTrue(any("full x3" in x and "expires in" in x for x in lines), lines)

    def test_a_declared_reset_puts_the_account_in_lapse_mode_with_the_5h_margin(self):
        week = datetime(2026, 12, 19, tzinfo=timezone.utc)  # the week itself does not lapse for days
        ps = [b.Pool("session 5h", 60, b.H5, NOW + timedelta(hours=3)), b.Pool("week", 70, b.WEEK, week)]
        self.assertFalse(b.shared_assess(ps, NOW)[2].startswith("shared lapse"))
        verdict, _, why = b.shared_assess(ps, NOW, reset_lapse=NOW + timedelta(hours=30))
        self.assertEqual(verdict, "spare")
        self.assertTrue(why.startswith("shared lapse"), why)
        self.assertIn("usage reset expires in", why)
        self.assertEqual(b.lapse_of(why), b.Lapse(60, True, NOW + timedelta(hours=30)))
        low = [b.Pool("session 5h", 4, b.H5, NOW + timedelta(hours=3)), b.Pool("week", 70, b.WEEK, week)]
        self.assertEqual(b.shared_assess(low, NOW, reset_lapse=NOW + timedelta(hours=30))[0], "blocked")  # the margin holds


if __name__ == "__main__":
    unittest.main()
