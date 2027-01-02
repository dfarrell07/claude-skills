#!/usr/bin/env python3
"""Where delegated work should go now: live usage per target, judged by the timing rules.

Usage: budget.py [--json] [--fresh] [--legend] [personal|work|<tool>:<account> ...]   (default: personal and work)
Prints each group's targets best first (`ok` > `metered` > `hold` > `blocked`, then pace ratio R), each followed by
its pools: percent LEFT, reset time (UTC) and time until reset. Readings are cached for 5 minutes (`--fresh` rereads).
Asks each CLI for its own usage and reads no credential file; a Claude reading is a one-word haiku run. A shared
account is read only when a run is about to use it. Starts any unstarted agy weekly clock with one tiny prompt.
"""
import calendar
import fcntl
import json
import math
import re
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python3 -I does not add the script's directory
from limits import knob  # noqa: E402

HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.abspath(__file__))
H5, DAY, WEEK = timedelta(hours=5), timedelta(days=1), timedelta(days=7)
FLOOR_5H, FLOOR_5H_ORCH = 10, 25  # a short window (is_short) is blocked at or below this percent left; hold below twice it
HOLD_BELOW, HOLD_BELOW_ORCH = 0.9, 1.0  # R below this: behind pace
UNSTARTED_SLACK = timedelta(minutes=2)


@dataclass(frozen=True)
class Target:
    id: str
    group: str  # data boundary: content goes only to targets of the group the caller chose
    family: str  # model family, for independent errors
    shared: bool = False  # another person's own account: they come first (shared_assess)
    other: bool = False  # another person's account: personal machines only, never picked automatically unless shared

    @property
    def tool(self):
        """The CLI that runs it: `agy-claude` is agy running Claude models. Target ids hold no other "-" before the
        colon."""
        return self.id.split(":")[0].split("-")[0]

    @property
    def kind(self):
        """The id before the colon: `agy` and `agy-claude` are one CLI but take different models."""
        return self.id.split(":")[0]

    @property
    def account(self):
        return self.id.split(":")[1]


TARGETS = {t.id: t for t in [
    Target("agy:personal", "personal", "gemini"),
    Target("agy:personal2", "personal", "gemini", other=True),
    Target("agy-claude:personal", "personal", "claude"),  # agy's Claude models, on its own Claude/GPT pools
    Target("agy-claude:personal2", "personal", "claude", other=True),  # the same login as agy:personal2
    Target("codex:personal", "personal", "gpt"),
    Target("codex:personal2", "personal", "gpt", shared=True, other=True),
    Target("claude:personal", "personal", "claude"),
    Target("claude:personal2", "personal", "claude", shared=True, other=True),
    Target("grok:personal", "personal", "grok"),
    Target("codex:work", "work", "gpt"),
    Target("claude:work", "work", "claude"),
]}


def login_of(target):
    """The first target on the same CLI login (`agy:x` for `agy-claude:x`): one login takes one set of run slots."""
    t = TARGETS[target]
    return next(x.id for x in TARGETS.values() if (x.tool, x.account) == (t.tool, t.account))


def borrowed(target):
    """Another vendor's models through agy (Claude): for quota that would lapse, so ranked after the native accounts."""
    return target.startswith("agy-claude:")


GROUPS = {g: [t.id for t in TARGETS.values() if t.group == g] for g in ("personal", "work")}
HARNESS_ORDER = {"claude": 0, "agy": 1, "codex": 2, "grok": 3}  # the order of tools in the usage views
ACCOUNT_ORDER = {"personal": 0, "personal2": 1, "work": 2}


def harness_key(target):
    """Sort key for a stable listing: by harness (claude, agy, codex, grok), then by account (personal, personal2, work), then
    as TARGETS lists them (agy before agy-claude on one account). Take a target id."""
    t = TARGETS[target]
    return (HARNESS_ORDER.get(t.tool, len(HARNESS_ORDER)), ACCOUNT_ORDER.get(t.account, len(ACCOUNT_ORDER)),
            list(TARGETS).index(target))
# The `personal2` accounts belong to another person and exist only on personal machines. laptop-setup writes the
# machine's `profile` here; anything but a readable "personal" counts as a work machine.
MACHINE_FILE = ".local/share/laptop-setup/machine.json"


def machine_facts():
    """machine.json as a dict; {} when missing or unreadable."""
    try:
        with open(f"{HOME}/{MACHINE_FILE}") as f:
            facts = json.load(f)
    except (OSError, ValueError):
        return {}
    return facts if isinstance(facts, dict) else {}


def personal2_expected(tool):
    """Whether machine.json lists the tool's personal2 account (`personal2_accounts`, written by laptop-setup) as set up
    here, so a missing home is a fault to show and not an account this machine never had."""
    accounts = machine_facts().get("personal2_accounts")
    return machine_profile() == "personal" and isinstance(accounts, list) and tool in accounts


def work_expected(tool):
    """Whether this machine is meant to have the tool's work account logged in. machine.json `work_accounts` (a list
    of tools, written by laptop-setup) decides when present; without it only a work-profile machine expects them, so a
    personal machine never lists a work login it was never meant to have as missing. A logged-in work account is
    always shown."""
    accounts = machine_facts().get("work_accounts")
    if isinstance(accounts, list):
        return tool in accounts
    return machine_profile() == "work"


def machine_profile():
    return "personal" if machine_facts().get("profile") == "personal" else "work"


CONTENTS = ("open", "personal", "internal")  # what a run's content is (delegate run --content); open is the default


def content_ok(target, content):
    """Whether a run whose content is `content` may use the target. The one data rule: personal content (personal or
    health data) never runs on a work account; internal content (non-public work data) runs only on one; open content
    (nearly all work: public, open source) runs anywhere. An unknown class is refused, so a typo fails closed."""
    work = TARGETS[target].group == "work"
    return {"open": True, "personal": not work, "internal": work}.get(content, False)


def group_targets(content):
    """The targets a run of this content may be routed to: the data rule (content_ok), and for a work account the
    running phase of the shared work budget (work_routable). A named target skips the phase rule, not the data rule."""
    return [t for t in TARGETS if content_ok(t, content) and work_routable(t)]


def scheduled():
    """Whether a timer made this call: delegate-cron sets DELEGATE_SCHEDULED=1 on every call it makes."""
    return os.environ.get("DELEGATE_SCHEDULED") == "1"


def available(target):
    """Whether this call may use the target: any account whose home exists here (unmade() hides the rest), except
    that a scheduled call never uses another person's account (the owner's rule for timers): none is read, picked or
    started, whichever path asks."""
    return not (scheduled() and TARGETS[target].other)


def here(targets):
    return [t for t in targets if available(t)]
# Every window is paced evenly against its own reset: use is spread over the window from its start (total_line). A shared
# account is its owner's first: it may be used while its owner is idle and inside a share that follows that line.
SHARED_5H_MAX_USED = knob("SHARED_5H_MAX_USED", 20, 0, 95,
    "percent of a 5h window used above which the owner of a shared account is taken to be working")  # percent; above this the owner is probably working
SHARED_5H_SPARE_USED = knob("SHARED_5H_SPARE_USED", 60, 0, 95,
    "percent of a 5h window up to which a spare run on a shared account may start")  # behind the line: runs start up to this, so no 5h window is ever taken whole
SHARED_BASE, SHARED_TOP = 25, 90  # percent of the week: a personal share open from the start, and the line's end
SHARED_MARGIN = knob("SHARED_MARGIN", 10, 0, 50,
    "points above the pacing line that personal content may still run on a shared account")  # points above the line that personal content may still run, "ok" rather than "spare"
# Lapse: in the last SHARED_LAPSE_HOURS before a shared account's week resets, what is left lapses whoever it belongs to,
# so the caps above (the line, the owner-active test) stop: any content may use each 5h window down to
# SHARED_LAPSE_KEEP_5H percent left, and the account is picked first. delegate-cli then lets the run use the best model.
SHARED_LAPSE_HOURS = knob("SHARED_LAPSE_HOURS", 36, 0, 36,
    "hours before a shared account's week resets in which what is left lapses and may be used")
SHARED_LAPSE_KEEP_5H = knob("SHARED_LAPSE_KEEP_5H", 5, 5, 50,
    "percent of each 5h window kept for the owner of a shared account in a lapse (not below 5)")  # percent of each 5h window kept for the owner
SHARED_PROBE_MAX_AGE = knob("SHARED_PROBE_MAX_AGE", 120, 10, 3600,
    "seconds a shared account's reading is reused, and older ones read as stale")  # seconds: a shared account's reading is reused this long, and older ones read as stale
SHARED_RUN_REUSE = knob("SHARED_RUN_REUSE", 30, 0, 600,
    "seconds a reading is reused right before a run starts on a shared account")  # seconds: right before a run starts, a reading this fresh is not taken again
SHARED_MODEL = "sonnet"  # shared runs use Sonnet (delegate.sh), so its own weekly window counts too
METERED = ("no usage source", "no quota")  # billed per token to an org: no quota to read, but routable
KICK_CLAUDE = "claude-sonnet-5-5"  # starts agy-claude's own weekly clock
KICK_MODEL = "gemini-4-hydrogen"  # fastest to answer of the Gemini 4 models (11 s vs 19-57 s, 2026-12-02); once agy
# no longer lists it, the kick uses the best model it does list (kick_model)
KICK_COOLDOWN = knob("KICK_COOLDOWN", 15 * 60, 60, 7200,
    "seconds after starting an agy weekly clock before it is kicked again")  # seconds; a kicked pool still reads 100% and looks unstarted for a while
# Surge: a week that only hard use of its remaining 5h windows can still spend ("use it or lose it"). Then every window
# may be used down to SURGE_KEEP_5H percent, and the account is picked first. The user's own accounts only.
SURGE_KEEP_5H = knob("SURGE_KEEP_5H", 5, 0, 50,
    "percent of each 5h window kept back in a surge (your own accounts)")  # percent of each 5h window kept back in surge
SURGE_AT, SURGE_EXIT = 0.5, 0.25  # enter when the week left exceeds this share of what its remaining windows can spend
# at most; leave below the second (hysteresis: spending in a surge moves the week left toward the threshold)
RATIO_MIN_5H, RATIO_MIN_WEEK = 60, 5  # percent of 5h and week use seen before a learned ratio counts
RATIO_BOUNDS = (2, 60)  # a ratio outside these is noise; no surge on it
SURGE_RESET_MARGIN = timedelta(minutes=15)  # no surge this close to the week's reset
RATIO_HALVE_AT = knob("RATIO_HALVE_AT", 300, 20, 100000,
    "learned usage sums halve past this, so a plan change shows within a few windows")  # the learned sums halve past this, so a plan change shows within a few windows


@dataclass
class Pool:
    name: str
    left: float  # percent remaining
    window: timedelta
    reset: datetime | None
    model: str | None = None  # set when the limit covers one model only


# ---- policy (pure; tests call these with a fixed `now`) ----

def fresh(p, now):
    """The pool as it stands now: a reset already past means a full, unstarted pool."""
    if p.reset and p.reset <= now:
        return Pool(p.name, 100.0, p.window, now + p.window, p.model)
    return p


def unstarted(p, now):
    p = fresh(p, now)
    return p.left >= 100 and p.reset is not None and p.reset - now >= p.window - UNSTARTED_SLACK


def week_x(w, now):
    """How far into its own window a pool is, 0 to 1."""
    return min(max(1 - (w.reset - now) / w.window, 0), 1)


def another_persons(target):
    """An account that is another person's: owner first, and paced on their share line."""
    t = TARGETS.get(target)
    return bool(t and (t.shared or t.other))


def reset_opens(week, lapse, extra):
    """Whether a declared usage reset that expires at `lapse` opens the lapse for this account week now. Its `extra` room
    exists only once the owner clicks, so until then the week must keep some."""
    return bool(lapse) and week.left > 0 and week.left + min(extra, 100 - week.left) > RESET_KEEP_WEEK


def share_paced(target, pools, now):
    """Whether the share line and its caps pace this account now. While a declared reset opens the lapse the routing
    drops them, so then it is paced as your own."""
    if not another_persons(target):
        return False
    pools = [] if isinstance(pools, str) else [fresh(p, now) for p in pools]
    week = next((p for p in pools if p.model is None and p.window > H5 and not is_short(p, pools)), None)  # as shared_assess
    return not (week and reset_opens(week, reset_lapse(target, now), reset_extra(target, now)))


def total_line(x, top=100.0):
    """Percent of a window's quota to have used by fraction x of it: even, whatever the window."""
    return top * x


def aim_line(p, now, other=False):
    """Percent of a long window to have used by now. Your own account: an even spend. Another person's: the share line
    delegate routes by, then, from SHARED_LAPSE_HOURS before the reset (when its caps lift), straight on to all of it."""
    x = week_x(p, now)
    if not other:
        return total_line(x)
    lapse = min(timedelta(hours=SHARED_LAPSE_HOURS), p.window)
    left = max(p.reset - now, timedelta(0))
    if left >= lapse:  # also when there is no lapse (0 hours)
        return total_line(x, SHARED_TOP)
    start = total_line(1 - lapse / p.window, SHARED_TOP)
    return start + (100 - start) * (1 - left / lapse)


def pace(p, now):
    """R = the share of the quota left over the share the line has left: above 1, behind the line (spare that lapses
    unless used); below 1, ahead of it. Every window is spent evenly."""
    p = fresh(p, now)
    t = max((p.reset - now).total_seconds(), 60)
    return p.left * p.window.total_seconds() / (100 * t)


PLAN_BAND = knob("PLAN_BAND", 5, 0, 50,
    "points either side of the pacing line that still count as on it")  # points either side of the line still count as on it


def plan(p, now, other=False):
    """Where a weekly window stands against its target line (aim_line), or None for any other pool: {state, used, line,
    per_day}. State: "unstarted", "on" (within PLAN_BAND points of the line), "ahead" (spent more than the line) or
    "behind" (spare that lapses unless used); per_day is the percent of the week to use daily to finish it at the reset."""
    if p.window != WEEK or p.model or p.reset is None:
        return None
    p = fresh(p, now)
    used, line = 100 - p.left, aim_line(p, now, other)
    days = max((p.reset - now).total_seconds() / 86400, 1)  # in the last day: all that is left, today
    state = ("unstarted" if unstarted(p, now) else "ahead" if used > line + PLAN_BAND
             else "behind" if used < line - PLAN_BAND else "on")
    return {"state": state, "used": round(used), "line": round(line), "per_day": round(p.left / days)}


def is_short(p, pools):
    """A ceiling that refills rather than a budget to pace: the 5h window, and a 1-day one (Codex) beside a longer
    limit of the same scope. A day limit on its own is the budget."""
    return p.window <= H5 or p.window <= DAY and any(q.window > DAY and q.model in (None, p.model) for q in pools)


def window_week(pools):
    """(short pool or None, week pool) of an account's limits, the week with least left; None without a week and a
    short limit. Claude omits its 5h pool while no window is open: that account counts as having one."""
    short = [p for p in pools if p.model is None and is_short(p, pools)]
    long = [p for p in pools if p.model is None and not is_short(p, pools) and p.window <= WEEK]
    if len(short) > 1 or not long or not short and not any(p.name == "week" for p in long):
        return None
    return (short[0] if short else None), min(long, key=lambda p: p.left)


def learn_ratio(prev, cur, ratio, prev_at=None):
    """Running sums {"d5", "dw"} of short-window and week use between two readings of one account in the same week
    ("w": that window's length in seconds, when not 5h; sums of another length are dropped): within one
    window, or from no open window (Claude reports none) to one opened after the earlier reading. Both pools count
    every use, the owner's too, so their ratio is the plan's. Other keys of `ratio` are kept."""
    a, b = window_week(prev), window_week(cur)
    if not a or not b or not b[0] or b[0].reset is None or b[0].left <= 0:  # a spent window under-counts its use
        return ratio
    size = b[0].window
    def same(x, y):
        return x.reset is not None and y.reset is not None and abs((x.reset - y.reset).total_seconds()) < 120
    if not same(a[1], b[1]):
        return ratio
    if a[0] and same(a[0], b[0]):
        d5 = a[0].left - b[0].left
    elif not a[0] and prev_at is not None and 0 <= (b[0].reset - size).timestamp() - prev_at + 60 < size.total_seconds():
        # opened after the earlier reading, and too soon after it for a whole window to have come and gone between
        d5 = 100 - b[0].left
    else:
        return ratio
    dw = a[1].left - b[1].left
    if d5 < 0 or dw < 0:  # an unmoved window still counts the week's tick (whole percents)
        return ratio
    if not same_length(ratio, size):
        ratio = {k: v for k, v in ratio.items() if k not in ("d5", "dw", "w")}
    r = {**ratio, "d5": ratio.get("d5", 0) + d5, "dw": ratio.get("dw", 0) + dw}
    if size != H5:
        r["w"] = int(size.total_seconds())
    if r["d5"] > RATIO_HALVE_AT:
        r.update(d5=r["d5"] / 2, dw=r["dw"] / 2)
    return r


def same_length(learned, size):
    return learned.get("w", H5.total_seconds()) == size.total_seconds()


def ratio_of(learned, pools=()):
    """Week percent one full short window spends: learned once enough use was seen, else None."""
    pair = window_week(list(pools))
    if learned and pair and pair[0] and not same_length(learned, pair[0].window):
        learned = None  # sums of an earlier plan's window
    if learned and learned.get("d5", 0) >= RATIO_MIN_5H and learned.get("dw", 0) >= RATIO_MIN_WEEK:
        k = 100 * learned["dw"] / learned["d5"]
        return k if RATIO_BOUNDS[0] <= k <= RATIO_BOUNDS[1] else None
    return None


def capacity(short, pool, now, k):
    """Maximum spend with every started window, and comfortable spend as surge counts it."""
    t = (pool.reset - now).total_seconds()
    keep = (100 - SURGE_KEEP_5H) / 100
    each = (short.window if short else H5).total_seconds()
    room = 0
    if short and short.left is not None and short.reset is not None and not unstarted(short, now):
        room = short.left / 100
        t = max(t - (short.reset - now).total_seconds(), 0)
        windows = max(short.left - SURGE_KEEP_5H, 0) / 100 + keep * t / each
    else:
        windows = keep * t / each
    return k * (room + math.ceil(t / each)), k * windows


def same_scope(p, q):
    """An account limit applies to its models. agy's two families draw on separate limits."""
    def family(x):
        return x.name.split(" ")[0] if x.name.startswith(("Gemini ", "Claude/GPT ")) else ""
    return q.model in (None, p.model) and (p.model is not None or family(p) == family(q))


def spend_blocked(p, pools, now, certain=False):
    return spending_limit(p, pools, now, certain) is not None


def spending_limit(p, pools, now, certain=False):
    """Advice uses the lowest policy floor. Only a spent limit can guarantee a loss."""
    p = fresh(p, now)
    if p.reset is None:
        return None
    for q in pools:
        if q.left is None or not same_scope(p, q):
            continue
        q = fresh(q, now)
        if q.reset is not None and q.reset < p.reset:
            continue
        shorter = q.window < p.window and is_short(q, pools)
        if certain:
            if q.left < 1 and q.reset is not None and (q.window > p.window or shorter):
                return q
        elif (shorter and q.left <= min(FLOOR_5H, SURGE_KEEP_5H, SHARED_LAPSE_KEEP_5H)
              and (q.reset is not None or q.left <= 0)):
            return q
    return None


PACING_LEGEND = {
    "marker": "target pace",
    "levels": [["good", "on pace"], ["warn", "underused"], ["low", "overused"], ["bad", "will lapse"], ["blocked", "blocked"]],
}


def pacing(pool, pools, now, k, weekly_only=False, other=False):
    """Display pace for a long account limit. Only learned capacity or an exhausted limit can prove small losses."""
    if pool.model or pool.reset is None or pool.left is None or is_short(pool, pools):
        return None
    p = fresh(pool, now)
    used, even = 100 - p.left, aim_line(p, now, other)
    must = 2 * even - 100
    lost, estimated = 0, False
    short = next((fresh(q, now) for q in pools if not q.model and same_scope(p, q) and is_short(q, pools)), None)
    if p.window == WEEK and (short or (p.name == "week" and not weekly_only)):  # Claude omits the session window until it opens
        if k is None and (not short or short.window == H5):
            import resets
            k, estimated = resets.RESET_WINDOW_WEEK, True
        if k is not None:
            most, comfortable = capacity(short, p, now, k)
            lost = max(0, p.left - most)
            # another person's share line is the plan: only what could no longer be made up later raises it
            must = 100 - most if other else 100 - SURGE_AT * comfortable
    if spend_blocked(p, pools, now, certain=True):
        lost, estimated = p.left, False
    aim = min(max(even, must, 0), 100)
    margin = k if estimated else 1
    detail = ""
    if p.left < 1:
        state, level, word = "empty", "blocked", "blocked"
    elif unstarted(p, now):
        state, level, word = "unstarted", "good", "not started"
    elif lost >= margin or math.isclose(lost, margin, rel_tol=0, abs_tol=1e-12):
        state, level, word = "lapsing", "bad", "will lapse"
        detail = f"{lost:.0f}% can no longer be used before the reset"
    elif used < aim - PLAN_BAND or used < must:
        state, level, word = "behind", "warn", "underused"
        if used < must:
            detail = "catch up"
    elif used > even + PLAN_BAND:
        state, level, word = "ahead", "low", "overused"
    else:
        state, level, word = "on", "good", "on pace"
    return dict(state=state, level=level, word=word, detail=detail, used=used, target_used=aim,
                marker_left=100 - aim, lost=lost, estimated=estimated)


def account_pacing(paces):
    """Any spent account window stops use, including short windows with no pacing of their own. Such a short window
    refills, so it does not hide a longer limit's certain loss."""
    priority = ("blocked", "bad", "warn", "low", "good")
    available, spent = [], None
    for p, pace in paces:
        if not p.model and p.left is not None and p.left < 1 and pace is None:
            spent = dict(state="empty", level="blocked", word="blocked", detail="", used=100 - p.left,
                         target_used=None, marker_left=None, lost=0, estimated=False)
        if pace:
            available.append(pace)
    best = min(available, key=lambda pace: priority.index(pace["level"]), default=None)
    return spent if spent and (best is None or best["level"] not in ("blocked", "bad")) else best


def surge(pools, now, k, was=None):
    """-> a reason when the week left can't be spent at normal pace (more than SURGE_AT of every remaining short
    window would be needed; SURGE_EXIT while this same week already surged: `was` is the reset of the week that last
    surged), else None. k: week percent per full short window (5h; Codex's 1d)."""
    pair = k and window_week(pools)
    if not pair or pair[1].reset is None or pair[1].reset - now < SURGE_RESET_MARGIN:  # a read after the reset
        return None  # too close to the reset: a run would spend the next week
    p5, wk = pair[0] and fresh(pair[0], now), pair[1]
    was = bool(was) and abs(was - wk.reset.timestamp()) < 120
    if wk.left <= 0:
        return None
    size = p5.window if p5 else H5
    label = f"{size.days}d" if size.days else "5h"
    _, can = capacity(p5, wk, now, k)
    if wk.left <= (SURGE_EXIT if was else SURGE_AT) * can:
        return None
    return (f"surge: {wk.name} {wk.left:.0f}% left, resets in {until(wk.reset, now)}; its {label} windows can spend about "
            f"{can:.0f}% by then (1 window ~ {k:.0f}% of the week): use each down to {SURGE_KEEP_5H}%")


def assess(pools, now, orchestrator=False, floor=None, surging=False):
    """(verdict, R or None, reason) for one target from the pools it draws on."""
    floor = floor if floor is not None else FLOOR_5H_ORCH if orchestrator else FLOOR_5H
    blocked, near, worst = [], [], None
    for p in map(lambda p: fresh(p, now), pools):
        if p.reset is None:
            far = datetime.max.replace(tzinfo=timezone.utc)  # no time to wait for: it outlasts every pool that has one
            if p.left <= 0:
                blocked.append((far, f"{p.name} empty, no reset time reported"))
            elif is_short(p, pools):  # a nearly spent 5h window is as risky without a reset time as with one
                low = max(floor, FLOOR_5H) if p.window > H5 else floor
                if p.left <= low:
                    blocked.append((far, f"{p.name} {p.left:.0f}% <= {low}% floor, no reset time reported"))
                elif p.left <= 2 * low:
                    near.append(f"{p.name} {p.left:.0f}% near its {low}% floor, no reset time reported")
            continue
        if is_short(p, pools):
            low = max(floor, FLOOR_5H) if p.window > H5 else floor  # a surge lowers only 5h: one run is much of a day
            if p.left <= low:
                why = f"{p.name} {p.left:.0f}% <= {low}% floor, rolls over in {until(p.reset, now)}"
                blocked.append((p.reset, why))
            elif p.left <= 2 * low:  # room for a run or two; don't hand it a full share
                near.append(f"{p.name} {p.left:.0f}% near its {low}% floor, rolls over in {until(p.reset, now)}")
        elif p.left <= 0:
            blocked.append((p.reset, f"{p.name} empty, resets in {until(p.reset, now)}"))
        else:
            r = pace(p, now)
            if worst is None or r < worst[0]:
                worst = (r, p.name)
    if blocked:
        return "blocked", None, max(blocked)[1]  # the last pool to free up decides
    r, name = worst or (None, "no long pool reported")
    if near:
        return "hold", r, near[0]
    hold = HOLD_BELOW_ORCH if orchestrator else HOLD_BELOW
    return ("hold" if r is not None and r < hold and not surging else "ok"), r, name  # a surge: the week lapses


@dataclass(frozen=True)
class Lapse:
    """What a lapse reason rests on, so that nothing parses it back out of the sentence. `left_5h`: percent of the 5h window
    left (None: no figure, the reason only says the account may not be used); `via_reset`: the lapse is a declared usage reset's
    expiry, not the week's; `expiry`: when that reset expires, as judged."""
    left_5h: int | None = None
    via_reset: bool = False
    expiry: datetime | None = None


class Why(str):
    """A reason, carrying its `lapse` (a Lapse) when it is a shared account's lapse reason; other reasons are plain text.
    Any string operation on it (strip, slice, f-string) gives a plain str: ask lapse_of before changing the text."""
    lapse = None

    def __new__(cls, text, lapse=None):
        self = super().__new__(cls, text)
        self.lapse = lapse
        return self


STALE_AFTER = 7200  # seconds: an older reading is marked old


def summary(pools, paces, verdict, why, age, now):
    """What a widget draws for one account. left and target are the longest window's, level the account's; resets are
    the shortest window's, the longest's and the one that holds the account up (or will first), marked as binding.
    blocked: held while the week still has room; a spent week is only 0 left."""
    pairs = [(fresh(p, now), e) for p, e in zip([] if isinstance(pools, str) else pools, paces) if p.model is None]
    # fresh() returns the pool itself unless it rolled over
    rolled = {id(q) for q, _ in pairs} - {id(p) for p in ([] if isinstance(pools, str) else pools)}
    live = sorted(((p, e) for p, e in pairs if p.left is not None and p.reset and p.reset > now),
                  key=lambda pe: pe[0].window)
    widest = max((p.window for p, _ in pairs), default=None)  # an unread week must not let the 5h pose as it
    out = dict(state="unknown", left=None, target=None, level=None, blocked=False,
               stale=(age or 0) > STALE_AFTER, resets=[])
    if not live or live[-1][0].window != widest:
        return out
    long, pace = live[-1]
    empty = [p for p, _ in live if p.left <= 0]
    # every spent window holds it up until the last of them is back; else the one the reason names, or the lowest
    why = str(why) if verdict == "blocked" else ""
    found = [(m.start(), -len(p.name), i, p) for i, p in enumerate(pools) if p.name and p.reset and p.reset > now
             for m in [re.search(rf"(?<!\w){re.escape(p.name)}(?!\w)", why)] if m]
    binds = (max(empty, key=lambda p: p.reset) if empty else min(found)[3] if found
             else min((p for p, _ in live), key=lambda p: (id(p) in rolled, p.left)))
    account = account_pacing(pairs)
    level = (account or pace or {}).get("level")
    marker = (pace or {}).get("marker_left")
    out.update(state="ok", left=long.left / 100, target=None if marker is None else marker / 100, level=level,
               blocked=long.left > 0 and (level == "blocked" or bool(empty) or verdict == "blocked"),
               resets=[{"at": p.reset.timestamp(), "binds": p is binds}
                       for p in sorted({id(q): q for q in (live[0][0], long, binds)}.values(), key=lambda q: q.window) if id(p) not in rolled])
    return out


def total_of(pools_and_paces, now):
    """All subscriptions together: the mean of the longest windows that have a target, each counting the same, for their
    sizes are not known. A spent one still has its target: what its line would leave."""
    found = []
    for pools, paces in pools_and_paces:
        long = [(fresh(p, now), e) for p, e in zip([] if isinstance(pools, str) else pools, paces) if p.model is None and e]
        if long:
            p, e = max(long, key=lambda pe: pe[0].window)
            found.append((p.left / 100, (100 - e["target_used"]) / 100))
    if not found:
        return None
    left, target = (sum(part) / len(found) for part in zip(*found))
    return {"left": left, "target": target}


def lapse_of(why):
    """-> the Lapse a reason carries, or None (a plain string has none)."""
    return getattr(why, "lapse", None)


RESET_KEEP_WEEK = knob("RESET_KEEP_WEEK", 40, 20, 100,
    "another person's account: a declared reset opens a lapse only above this percent of week left")


def shared_assess(pools, now, reset_lapse=None, reset_extra=0.0):
    """(verdict, R, reason) for another person's account, from a reading that succeeded. Totals only: usage can't be
    attributed, so the caps hold whoever spent it. A missing 5h window means none is open (the owner is idle).
    "spare" while its use is behind the even line: tried first then. `reset_lapse`: when a declared usage reset of the
    account expires (resets.py): until then its 5h windows are used like a lapsing week's."""
    # The account-wide windows, plus the weekly window of the one model shared runs use (`seven_day_sonnet`).
    opus = [fresh(p, now) for p in pools if p.model == "opus" and p.window > H5]  # a lapsing run may use Opus
    pools = [fresh(p, now) for p in pools if p.model in (None, SHARED_MODEL)]
    weeks = [p for p in pools if not is_short(p, pools) and p.window > H5]
    if not any(p.model is None for p in weeks) or any(p.reset is None for p in weeks):
        return "blocked", None, "shared: no complete weekly reading"
    soon = next((w for w in weeks if w.reset - now < SURGE_RESET_MARGIN), None)
    if soon:  # a reading from before the reset: a run would spend the next week
        return "blocked", None, f"shared: {soon.name} is about to reset"
    acct = next(w for w in weeks if w.model is None)

    def cap(w):  # each window against its own point in its own week
        return min(max(total_line(week_x(w, now), SHARED_TOP) + SHARED_MARGIN, SHARED_BASE), SHARED_TOP)

    week_lapses = acct.reset - now <= timedelta(hours=SHARED_LAPSE_HOURS)
    reset_open = reset_opens(acct, reset_lapse, reset_extra)
    if (week_lapses or reset_open) and acct.left > 0:  # this week lapses (or a reset expires): use it, keep a margin
        for p in pools:
            if is_short(p, pools) and (p.reset is None or p.left < SHARED_LAPSE_KEEP_5H):
                return "blocked", None, Why(f"shared lapse: {p.name} {100 - p.left:.0f}% used, keeping {SHARED_LAPSE_KEEP_5H}% left", Lapse())
        for w in [*opus, *(w for w in weeks if w.model is not None)]:  # a model's own week that does not lapse keeps its caps
            if w.reset is None and w.left <= 0:
                return "blocked", None, Why(f"shared lapse: {w.name} empty, no reset time reported", Lapse())
            if w.reset is not None and w.reset - now > timedelta(hours=SHARED_LAPSE_HOURS) and (
                    (w.model == "opus" and week_lapses) or 100 - w.left > cap(w)):
                return "blocked", None, Why(f"shared lapse: {w.name} does not lapse and is {100 - w.left:.0f}% used", Lapse())
        left_5h = min((p.left for p in pools if is_short(p, pools)), default=100)  # no open window: all of it
        what = (f"resets in {until(acct.reset, now)}" if week_lapses else f"a usage reset expires in {until(reset_lapse, now)}")
        return "spare", pace(acct, now), Why(f"shared lapse: {acct.name} {100 - acct.left:.0f}% used, {what}: use each 5h window "
                                             f"down to {SHARED_LAPSE_KEEP_5H}% left", Lapse(round(left_5h), not week_lapses, reset_lapse))
    for w in weeks:
        if 100 - w.left > cap(w):
            return "blocked", None, f"shared: {w.name} {100 - w.left:.0f}% used > {cap(w):.0f}% share so far"
    on_plan = all(100 - x.left < total_line(week_x(x, now), SHARED_TOP) for x in weeks)  # the model's own week too
    limit = SHARED_5H_SPARE_USED if on_plan else SHARED_5H_MAX_USED
    for p in pools:
        if is_short(p, pools) and (p.reset is None or 100 - p.left > limit):
            when = f", rolls over in {until(p.reset, now)}" if p.reset else ""
            return "blocked", None, f"shared: owner active ({p.name} {100 - p.left:.0f}% used){when}"

    w = max(weeks, key=lambda w: (100 - w.left) / cap(w))  # the closest to its cap
    return ("spare" if on_plan else "ok"), pace(w, now), f"shared: {w.name} {100 - w.left:.0f}% used of a {cap(w):.0f}% share so far"


RANK = {"surge": -1, "spare": 0, "ok": 0, "metered": 1, "hold": 2, "stale": 2, "blocked": 3, "reserved": 3}

# The anchor is the account the sessions and the scheduler live on (claude:personal): it must be the LAST account to run
# out. delegate never spends its week below ANCHOR_FLOOR, spends every other account first, and never depends on it:
# an empty anchor changes nothing about what the other accounts can do.
ANCHOR = os.environ.get("DELEGATE_ANCHOR") or "claude:personal"
if ANCHOR not in TARGETS or TARGETS[ANCHOR].other or TARGETS[ANCHOR].group != "personal":
    # the anchor is one of the user's own quota-read accounts: not another person's, not org-billed (no week to keep a floor on)
    print(f"delegate: DELEGATE_ANCHOR={ANCHOR!r} is not one of your own personal accounts; using claude:personal", file=sys.stderr)
    ANCHOR = "claude:personal"
ANCHOR_FLOOR = knob("ANCHOR_FLOOR", 30, 0, 90,
    "percent of the anchor account's week that delegate never spends (every other account goes first)")


def anchor_week(pools, now):
    """-> the anchor's week pool as it stands now (the lowest if several), or None when none is reported."""
    wk = [fresh(p, now) for p in pools if p.window == WEEK and p.model is None and p.reset]
    return min(wk, key=lambda p: p.left) if wk else None


def reserved(target, pools, now):
    """-> why delegate may not spend this account, or None. Only the anchor: its week is at or below ANCHOR_FLOOR, or
    unreadable (fail closed: a run could not say what it leaves)."""
    if target != ANCHOR or isinstance(pools, str):
        return None
    w = anchor_week(pools, now)
    if w is None:
        return "anchor reserve: no week reading, so no run may take it"
    if w.left <= ANCHOR_FLOOR + 1e-6:  # 70% used reads as 30.000000000000004 left
        return (f"anchor reserve: week {w.left:.0f}% left <= the {ANCHOR_FLOOR}% floor kept for sessions and the scheduler, "
                f"resets in {until(w.reset, now)}")
    return None


def anchor_line(got, now):
    """-> one line on the anchor's floor for budget/advice, or None when it is not set up here."""
    x = got.get(ANCHOR)
    if not x:
        return None
    # rows() leaves no pools for a reading that failed (readings() itself gives the error string); the verdict says why
    if isinstance(x["pools"], str) or not x["pools"]:
        return f"anchor {ANCHOR}: floor {ANCHOR_FLOOR}% of its week kept; week not readable ({x.get('why') or x['verdict']})"
    w = anchor_week(x["pools"], now)
    if w is None:
        return f"anchor {ANCHOR}: floor {ANCHOR_FLOOR}% of its week kept; no week reading"
    above = w.left - ANCHOR_FLOOR
    return (f"anchor {ANCHOR}: floor {ANCHOR_FLOOR}% of its week kept; week {w.left:.0f}% left, "
            + (f"{above:.0f} points above the floor" if above > 0 else "AT the floor: delegate spends the other accounts only")
            + "; spent last, after every other allowed account")


def order(results):
    """results: [(target, verdict, R, reason)] -> best first; the user's own accounts before a shared one of the same
    verdict. Status-only targets (other verdicts) go last."""
    return sorted(results, key=lambda x: (RANK.get(x[1], 9), TARGETS[x[0]].shared if x[0] in TARGETS else False,
                                          -(x[2] or 0)))


def routed(tool, pool, family="gemini"):
    """Pools a target draws on: agy's Gemini pools for its Gemini models, its Claude/GPT pools for its Claude models
    (agy-claude); elsewhere the account-wide limits, not ones for a single model the default doesn't use."""
    if tool == "agy":
        return pool.name.startswith("Claude" if family == "claude" else "Gemini")
    return pool.model is None


def kicks(tool, pools, now, shared=False, family="gemini"):
    """agy weekly pools that delegate uses and whose first-use clock hasn't started. Never another person's: when
    their week starts is theirs."""
    mine = [fresh(p, now) for p in pools if routed(tool, p, family)]
    return (tool == "agy" and not shared and not any(p.left <= 0 for p in mine)  # spent: the request would fail
            and any(p.window > H5 and unstarted(p, now) for p in mine))


# ---- collectors (one per CLI; return [Pool] or a status string) ----

# What of the caller's environment never reaches a probe or a child (delegate.sh strips the same): Claude Code's
# messaging socket, token and session ids; Anthropic, Codex/OpenAI and agy credentials and session markers that would
# switch the account a CLI uses; the user's SSH agent, GitHub and package registry tokens (children never push or publish).
STRIP = re.compile(r"^(CLAUDE|ANTHROPIC_|ANTIGRAVITY_|AGY_|OPENAI_|CODEX_|GROK_|XAI_|CLOUD_ML_REGION$|GOOGLE_APPLICATION_CREDENTIALS$"
                   r"|GOOGLE_CLOUD_PROJECT$|GOOGLE_CLOUD_QUOTA_PROJECT$|GEMINI_API_KEY$|GOOGLE_API_KEY$|SSH_AUTH_SOCK$"
                   r"|GH_TOKEN$|GITHUB_TOKEN$|GH_ENTERPRISE_TOKEN$|GITHUB_ENTERPRISE_TOKEN$|GITHUB_PERSONAL_ACCESS_TOKEN$"
                   r"|GITLAB_TOKEN$|GL_TOKEN$|NPM_TOKEN$|NODE_AUTH_TOKEN$|YARN_NPM_AUTH_TOKEN$|CARGO_REGISTRY_TOKEN$"
                   r"|GEM_HOST_API_KEY$|TWINE_|PYPI_TOKEN$|HF_TOKEN$|HUGGING_FACE_HUB_TOKEN$"
                   r"|[Nn][Pp][Mm]_[Cc][Oo][Nn][Ff][Ii][Gg]_.*[Aa][Uu][Tt][Hh]|CARGO_REGISTRIES_.*_TOKEN$|POETRY_PYPI_TOKEN_"
                   r"|UV_PUBLISH_TOKEN$|REGISTRY_AUTH_FILE$)")


def child_env(extra=None):
    """The environment for a CLI this runs, without STRIP's variables. An `extra` value of None removes that one."""
    env = {**{k: v for k, v in os.environ.items() if not STRIP.match(k)}, **(extra or {})}
    return {k: v for k, v in env.items() if v is not None}


NOBROWSER = f"{HERE}/nobrowser"


def agy_env(account):
    """agy never opens a browser here: a logged-out agy opens a sign-in page on every call, so each probe or kick
    left another tab. No display, BROWSER and xdg-open/open that refuse; personal2 also gets no keyring.
    WAYLAND_DISPLAY is empty, not unset: unset, libwayland falls back to wayland-0 (GNOME's live display)."""
    if not all(os.access(f"{NOBROWSER}/{s}", os.X_OK) for s in ("xdg-open", "open")):
        raise RuntimeError(f"{NOBROWSER} shims missing or not executable; not running agy")
    env = {"DISPLAY": None, "WAYLAND_DISPLAY": "", "BROWSER": f"{NOBROWSER}/xdg-open",
           "PATH": f"{NOBROWSER}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    if account == "personal2":
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/dev/null"
        if sys.platform == "darwin":  # the macOS login is one Keychain item for every dir: a file store keeps it apart from gper's
            env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    return env


def kill_group(proc):
    """The whole process group: the npm `codex` is a node wrapper whose child would keep the pipe open. A group that
    has already exited is gone: Linux says ESRCH, macOS says EPERM."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


PROBE_TIMEOUT = knob("PROBE_TIMEOUT", 45, 5, 300,
    "seconds a Claude usage probe may take before the account reads as not answering")  # seconds: a Claude usage probe takes about one; past this the account reads as not answering


def run(cmd, env=None, timeout=90, stop=None, cwd=None):
    """stdout and stderr together, up to the first line containing `stop` or until `timeout` seconds. A command that
    said nothing by then raises TimeoutExpired; one that said something gives that."""
    proc = subprocess.Popen(cmd, env=child_env(env), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, start_new_session=True)
    expired = threading.Event()
    watchdog = threading.Timer(timeout, lambda: (expired.set(), kill_group(proc)))
    watchdog.start()
    out = []
    try:
        for line in proc.stdout:
            out.append(line)
            if stop and stop in line:
                break
    finally:
        watchdog.cancel()
        kill_group(proc)
        proc.wait()
    if expired.is_set() and not out:
        raise subprocess.TimeoutExpired(cmd, timeout)
    return "".join(out)


def no_figures(out):
    return f"error: no usage figures ({' '.join(out.split())[:80] or 'empty reply'})"


CLAUDE_WINDOWS = {"five_hour": ("session 5h", H5), "seven_day": ("week", WEEK)}


def parse_claude_probe(out, stats=None):
    """stream-json from a one-word headless run: its rate_limit_event carries every unified window
    (utilization 0-1, resetsAt epoch). Windows other than five_hour/seven_day limit one model. `stats`, when given,
    gets the result's total_cost_usd and duration_ms (numbers only)."""
    windows, error = {}, ""
    for line in out.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("type") == "rate_limit_event":
            windows.update((msg.get("rate_limit_info") or {}).get("unifiedWindows") or {})
        elif msg.get("type") == "result":
            if stats is not None:
                for key in ("total_cost_usd", "duration_ms"):
                    v = msg.get(key)
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                        stats[key] = v
            if msg.get("is_error"):
                error = str(msg.get("result") or msg.get("terminal_reason") or "is_error with no message")
    if "not logged in" in error.lower():
        return "logged out: start a session in that profile and run /login"
    # At its limit the reply may be an error too: a rejected window is the reading then (0% left), not an error.
    rejected = any(isinstance(w, dict) and w.get("status") == "rejected" for w in windows.values())
    if error and not rejected:  # undocumented output: anything odd is an error, never a reading
        return f"error: {error[:80]}"
    pools = []
    for key, w in windows.items():
        u = w.get("utilization")
        if isinstance(u, bool) or not isinstance(u, (int, float)) or not math.isfinite(u) or not 0 <= u <= 1.5:
            return f"error: no valid utilization for {key}"
        name, window = CLAUDE_WINDOWS.get(key, (key.replace("seven_day_", "week "), WEEK))
        model = None if key in CLAUDE_WINDOWS else key.replace("seven_day_", "")
        reset = datetime.fromtimestamp(w["resetsAt"], timezone.utc) if w.get("resetsAt") else None  # 0 or null: no reset time
        left = 0.0 if w.get("status") == "rejected" else 100.0 * max(1 - float(u), 0)
        pools.append(Pool(name, left, window, reset, model))
    return pools or "error: no rate limits in claude reply"


CLAUDE_PROBE = ["claude", "-p", ".", "--model", "haiku", "--output-format", "stream-json", "--verbose", "--tools", "",
                "--system-prompt", "Reply ok", "--strict-mcp-config", "--disable-slash-commands",
                "--no-session-persistence"]
# --safe-mode (claude --help: auth and model work normally) loads no hooks, plugins or CLAUDE.md, which a one-word probe
# has no use for; --bare would also skip the OAuth login. A claude that does not know the flag gets the plain probe.
LEAN_PROBE = CLAUDE_PROBE + ["--safe-mode"]
PROBE_STATS = {}  # {("claude", account): {total_cost_usd, duration_ms, secs}} of the last probe; readings() caches it
SAFE_MODE = [True]  # cleared when this claude rejects --safe-mode


def claude(account, now):
    if account == "work":  # as delegate.sh launches it: the work launchers' settings, else the caller's Vertex project
        if not (os.path.isfile(f"{HOME}/.config/claude/work-env") or os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID")):
            return "not set up (no ~/.config/claude/work-env and no Vertex project in this session)"
        return "no quota reading: billed per token to the org, whose monthly quota allows Sonnet and Opus until it is used up, then Haiku only"
    env = {"CLAUDE_CODE_USE_VERTEX": "0", "DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
           "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    # Always name the config dir: on macOS an unset CLAUDE_CONFIG_DIR is a separate Keychain login from an explicit
    # ~/.claude (the one cper uses), and it may be logged out.
    env["CLAUDE_CONFIG_DIR"] = f"{HOME}/.claude-per2" if account == "personal2" else f"{HOME}/.claude"
    if account == "personal2" and not os.path.isdir(env["CLAUDE_CONFIG_DIR"]):  # not enabled on this machine
        return "not set up (~/.claude-per2 missing)"
    # `/usage` in -p mode stopped printing limits in late 2026; a one-word haiku run returns them all. It runs in an
    # empty dir so no project instructions load; its cost and time are kept in the cache (PROBE_STATS) to check.
    d = f"{HOME}/.cache/delegate/probe"
    os.makedirs(d, mode=0o700, exist_ok=True)
    key, stats, start = ("claude", account), {}, time.monotonic()
    PROBE_STATS.pop(key, None)
    lean = SAFE_MODE[0]
    out = run(LEAN_PROBE if lean else CLAUDE_PROBE, env, timeout=PROBE_TIMEOUT, cwd=d)
    if lean and "unknown option" in out.lower() and "--safe-mode" in out:  # an older claude: no request was made
        SAFE_MODE[0], lean = False, False
        out = run(CLAUDE_PROBE, env, timeout=PROBE_TIMEOUT, cwd=d)
    got = parse_claude_probe(out, stats)
    if lean and isinstance(got, str) and got.startswith(LOGIN_PROBLEMS):
        # --safe-mode may hide the login this claude reads (never cached or held on its word): ask the plain probe
        stats.clear()
        out = run(CLAUDE_PROBE, env, timeout=PROBE_TIMEOUT, cwd=d)
        got = parse_claude_probe(out, stats)
        if not isinstance(got, str):
            SAFE_MODE[0] = False  # it was the flag: no more --safe-mode in this process
    if stats:
        PROBE_STATS[key] = {**stats, "secs": round(time.monotonic() - start, 1)}
    return got


def codex_expired(reply):
    return "token_expired" in str((reply.get("error") or {}).get("message", ""))


def short_error(err):
    """An error with an HTTP status: the server's first words, the status and the error code, never the rest, which may
    hold a response body with anything in it. Else the message cut short."""
    status = re.search(r"\b[45]\d\d\b(?: [A-Z][a-z]+)*", err)
    prefix = re.split(r"\bcode\s*[=:]", err, maxsplit=1)[0]
    if not status:
        return prefix[:80]
    prefix = prefix[:status.start()].split(":")[0][:60]
    code = None
    body = err[status.end():].partition("; body=")[2]
    if body:
        try:
            data = json.loads(body)
            error = data.get("error", data)
            code = error.get("code")
        except (ValueError, AttributeError, RecursionError):
            pass
    label = f" ({code})" if isinstance(code, str) and re.fullmatch("[a-z][a-z0-9_]{2,40}", code) else ""
    return f"{prefix}: {status[0]}{label}"


def parse_codex(reply):
    err = str((reply.get("error") or {}).get("message") or "")
    if "authentication required" in err.lower():  # no ChatGPT login: an API key, or no login at all (codex_login)
        return "no usage source: API-key auth, billed to the org budget"
    if codex_expired(reply):  # still so after codex() asked Codex to renew it
        return "error: codex 401 token_expired, not renewed"
    result = reply.get("result") or {}
    limits = result.get("rateLimitsByLimitId") or {"codex": result.get("rateLimits")}
    pools = []
    for lid, lim in limits.items():  # one entry per limit; model-specific ones are named
        model = None if lid == "codex" else (lim or {}).get("limitName") or lid
        prefix = f"{model} " if model else ""
        for key in ("primary", "secondary"):
            w = (lim or {}).get(key)
            if w:
                mins = w["windowDurationMins"]
                label = f"{mins // 1440}d" if mins >= 1440 else f"{mins // 60}h"
                reset = datetime.fromtimestamp(w["resetsAt"], timezone.utc) if w.get("resetsAt") else None  # 0 or null: no reset time
                pools.append(Pool(f"{prefix}{label}", 100.0 - w["usedPercent"], timedelta(minutes=mins), reset, model))
    if not any(p.model is None for p in pools):  # a model's own limit alone says nothing of the account's room
        pools = []
    return pools or f"error: {short_error(err) or 'no rate limits in codex reply'}"


def codex(account, now):
    home = {"work": ".codex", "personal": ".codex-personal", "personal2": ".codex-personal2"}[account]
    if not os.path.isdir(f"{HOME}/{home}"):
        return f"not set up (~/{home} missing)"
    proc = subprocess.Popen(["codex", "app-server"], env=child_env({"CODEX_HOME": f"{HOME}/{home}"}),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                            start_new_session=True)
    reply = {}
    expired = threading.Event()
    watchdog = threading.Timer(PROBE_TIMEOUT, lambda: (expired.set(), kill_group(proc)))  # a wedged server must not stall every other target
    watchdog.start()
    def send(*msgs):
        for msg in msgs:
            proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def answer(i):
        for line in proc.stdout:  # skip notifications until our reply
            msg = json.loads(line)
            if msg.get("id") == i:
                return msg
        return {}

    try:
        hello = {"clientInfo": {"name": "delegate-budget", "version": "1"}}
        send({"id": 1, "method": "initialize", "params": hello}, {"method": "initialized"},
             {"id": 2, "method": "account/rateLimits/read"})
        reply = answer(2)
        if codex_expired(reply):
            # Only a run renews the token by itself, and an unread account gets none: have Codex renew it (its own
            # refresh flow; delegate never sees the credentials, and the account/read reply is discarded).
            send({"id": 3, "method": "account/read", "params": {"refreshToken": True}})
            answer(3)
            send({"id": 4, "method": "account/rateLimits/read"})
            reply = answer(4) or reply
    except BrokenPipeError:
        if not reply:
            raise
    finally:
        watchdog.cancel()
        kill_group(proc)
        proc.wait()
    if expired.is_set() and (not reply or codex_expired(reply)):  # killed by the watchdog (a busy machine): not a reply without limits
        raise subprocess.TimeoutExpired("codex app-server", PROBE_TIMEOUT)
    got = parse_codex(reply)
    if codex_expired(reply):
        got += f": run `CODEX_HOME=~/{home} codex login`"
    return codex_login(home) if isinstance(got, str) and got.startswith(METERED) else got


def codex_login(home):
    """No ChatGPT login: an API key bills the org (metered), no key means nothing can run. `codex login status` reads
    the local login only (it sends no request), so a revoked key still reads as metered until a run fails."""
    try:
        p = subprocess.run(["codex", "login", "status"], env=child_env({"CODEX_HOME": f"{HOME}/{home}"}),
                           capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"error: codex login status: {type(e).__name__}"
    if p.returncode == 0 and "api key" in (p.stdout + p.stderr).lower():  # codex prints the status on stderr
        return "no usage source: API-key auth, billed to the org budget"
    return f"logged out: run `CODEX_HOME=~/{home} codex login` (no ChatGPT login or API key)"


GROK_LOGIN = "run `GROK_HOME=~/.grok-personal grok login`"
GROK_WAIT = 10  # seconds for the billing reading


def grok_env():
    """Grok's own home, never ~/.grok; never an API key, which would bill the API and not the plan; no browser."""
    return {"GROK_HOME": f"{HOME}/.grok-personal", "GROK_DISABLE_API_KEY_AUTH": "1", "BROWSER": f"{NOBROWSER}/xdg-open",
            "DISPLAY": None, "WAYLAND_DISPLAY": "", "PATH": f"{NOBROWSER}:{os.environ.get('PATH', '/usr/bin:/bin')}"}


def parse_grok(reply):
    """The reply to Grok's billing method -> [Pool] or a status. The shape is from Grok Build's own source
    (extensions/billing.rs); its /usage reads a missing percentage as 0, which is how a fresh period arrives."""
    err = reply.get("error")
    if err:
        text = f"{err.get('message', '')} {err.get('data', '')}".strip()
        if "grok login" in text or "Authentication required" in text:
            return f"logged out: {GROK_LOGIN}"
        return f"error: {short_error(text) or 'grok billing failed'}"
    result = reply.get("result") or {}
    config = result.get("config") or (result.get("result") or {}).get("config") or {}
    period = config.get("currentPeriod") or {}
    used = config.get("creditUsagePercent")
    limit = (config.get("monthlyLimit") or {}).get("val") or 0
    if used is None and limit > 0:
        spent = (config.get("used") or {}).get("val")
        used = None if spent is None else 100.0 * spent / limit
    elif used is None and period:
        used = 0.0
    try:
        start, end = (datetime.fromisoformat((period.get(k) or config[f"billingPeriod{k.title()}"]).replace("Z", "+00:00"))
                      for k in ("start", "end"))
        window = end - start
    except (KeyError, ValueError, TypeError, AttributeError):
        window = None
    if used is None or not window or window <= timedelta(0):  # never a guess: an unknown allowance reads as unknown
        return "error: grok reported no allowance"
    return [Pool(f"{window.days or 1}d", 100.0 - min(max(float(used), 0.0), 100.0), window, end)]


def grok(account, now):
    """Grok's allowance, asked of `grok agent stdio` (it holds and renews the login; delegate never reads it). With no
    login file nothing is started, so a signed-out Grok costs no time and no request."""
    home = f"{HOME}/.grok-personal"
    if not os.path.isfile(f"{home}/auth.json"):
        return f"logged out: {GROK_LOGIN}"
    proc = subprocess.Popen(["grok", "--no-auto-update", "agent", "stdio"], env=child_env(grok_env()), cwd=home,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                            start_new_session=True)
    expired = threading.Event()
    limit = min(PROBE_TIMEOUT, GROK_WAIT)  # a pick waits for every reading: a stuck Grok must not hold the others up
    watchdog = threading.Timer(limit, lambda: (expired.set(), kill_group(proc)))
    watchdog.start()

    def ask(i, method, params):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:  # skip notifications and log lines until our reply
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == i and "method" not in msg:
                return msg
        return {}

    reply = {}
    try:
        reply = ask(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        if reply and "error" not in reply:
            reply = {}  # only the billing reply counts: none before the timeout is a timeout
            reply = ask(2, "_x.ai/billing", {})  # ACP sends an extension method with a leading "_"
    except BrokenPipeError:
        pass
    finally:
        watchdog.cancel()
        kill_group(proc)
        proc.wait()
        for pipe in (proc.stdin, proc.stdout):
            try:
                pipe.close()
            except BrokenPipeError:  # unsent bytes for a process that is gone
                pass
    if expired.is_set() and not reply:
        raise subprocess.TimeoutExpired("grok agent stdio", limit)
    return parse_grok(reply)


AGY_DIRS = {"personal": ".gemini", "personal2": ".gemini-per2"}


def parse_agy(out, account="personal", now=None):
    if "Authentication required" in out:
        # personal2's login must stay in its own dir, off the shared keyring
        env = "DBUS_SESSION_BUS_ADDRESS=unix:path=/dev/null " if account == "personal2" else ""
        if account == "personal2" and sys.platform == "darwin":
            env += "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 "
        return f"logged out: run `{env}agy --gemini_dir=$HOME/{AGY_DIRS.get(account, '.gemini')}` once to log in"
    pools = []
    for line in out.splitlines():  # "<pool>\t<limit name>\t<N>%\t<ISO time>" with percent remaining
        f = line.split("\t")
        group = {"Gemini Models": "Gemini", "Claude and GPT models": "Claude/GPT"}.get(f[0])
        if len(f) == 4 and f[2] == "disabled":  # agy's word for a limit that does not apply
            continue
        if group or "Limit Remaining" in line:  # a pool line: in a shape we do not know, a dropped pool could read as room
            five = len(f) == 4 and "Five Hour" in f[1]
            left = re.fullmatch(r"(\d+(?:\.\d+)?)%", f[2]) if len(f) == 4 else None
            if not left or float(left[1]) > 100 or not (five or "Weekly" in f[1]):
                return no_figures(out)
            group, label = group or f[0], "5h" if five else "week"
            left, window = float(left[1]), H5 if five else WEEK
            if f[3].strip():
                reset = datetime.fromisoformat(f[3].strip().replace("Z", "+00:00"))
                reset = (reset if reset.tzinfo else reset.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
            elif left >= 100:  # agy leaves the time blank until the window's first use: a full, unstarted pool
                reset = (now or datetime.now(timezone.utc)) + window
            else:
                reset = None  # no time to pace on, but assess() still checks the remaining balance
            pools.append(Pool(f"{group} {label}", left, window, reset))
    return pools or no_figures(out)


def agy(account, now):
    if account not in AGY_DIRS or not os.path.isdir(f"{HOME}/{AGY_DIRS[account]}"):
        return "not set up (no agy login for this account)"
    # A logged-out agy prints a login URL and waits 60 s for it, so stop reading there; a good reply takes ~2 s.
    out = run(["agy", "--prompt=/usage", f"--gemini_dir={HOME}/{AGY_DIRS[account]}", "--mode=plan"], agy_env(account),
              timeout=PROBE_TIMEOUT, stop="Authentication required")
    return parse_agy(out, account, now)


def kick_model(family="gemini"):
    """For agy-claude, its cheaper Claude model. For Gemini: KICK_MODEL while agy lists it, else the best Gemini model it does list (models.py), so a retired model never
    leaves the weekly clocks unstarted again."""
    try:
        sys.path.insert(0, HERE)
        import models
        if family == "claude":
            ids = models.candidates("agy-claude:personal", [KICK_CLAUDE])
            return next((m for m in ids if "sonnet" in m), KICK_CLAUDE)
        listed = models.listed("agy", "personal", datetime.now().timestamp()) or []
        if listed and KICK_MODEL not in listed:  # the raw list: candidates() always keeps the pinned fallback
            return models.candidates("agy:personal")[0]
    except Exception:  # noqa: BLE001 - the pinned model is the fallback
        pass
    return KICK_CLAUDE if family == "claude" else KICK_MODEL


def kick(account, family="gemini"):
    """Start an agy first-use clock: one tiny prompt, detached, in its own dir so it reads nothing of yours.
    False if this account was kicked within KICK_COOLDOWN (the prompt file's mtime is the stamp)."""
    kind = "agy-claude" if family == "claude" else "agy"
    d = f"{HOME}/.cache/delegate/kick-{account}" + ("-claude" if family == "claude" else "")
    os.makedirs(d, mode=0o700, exist_ok=True)
    prompt = f"{d}/prompt.md"
    if os.path.exists(prompt) and datetime.now().timestamp() - os.path.getmtime(prompt) < KICK_COOLDOWN:
        return False
    with open(prompt, "w") as f:
        f.write("Reply with exactly: ok\n")
    env = child_env({"DELEGATE_MODEL": kick_model(family), "DELEGATE_EFFORT": "low", "DELEGATE_TIMEOUT": "300"})
    subprocess.Popen(["bash", f"{HERE}/delegate.sh", f"{kind}:{account}", prompt, f"{d}/out.md"], cwd=d,
                     env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return True


# ---- report ----

def until(t, now):
    s = int((t - now).total_seconds())
    if s <= 0:
        return "now"
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d{h:02d}h" if d else f"{h}h{m:02d}m"


def orchestrator_account():
    """The claude account this session runs on, which built-in subagents spend; None if not a known one."""
    if os.environ.get("CLAUDE_CODE_USE_VERTEX", "").lower() in ("1", "true", "yes"):
        return None  # Vertex (work): no subagent budget here
    cfg = os.path.realpath(os.environ.get("CLAUDE_CONFIG_DIR") or f"{HOME}/.claude")
    known = {f"{HOME}/.claude": "personal", f"{HOME}/.claude-per2": "personal2"}
    return {os.path.realpath(d): a for d, a in known.items()}.get(cfg)


def caller():
    """(CLI running this, the claude target it spends or None). Each CLI marks the shells it runs (measured
    2026-12-02). A CLI started from another one's shell inherits the outer marker too, and the order can't be told
    from the environment, so the CLI is a best guess (agy, then codex, then claude), but any Claude Code session in
    the chain keeps its own account: that one is never a target."""
    own = None
    if os.environ.get("CLAUDECODE") == "1":
        acct = orchestrator_account()
        own = acct and f"claude:{acct}"
    if os.environ.get("ANTIGRAVITY_AGENT"):
        return "agy", own
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex", own
    return ("claude" if os.environ.get("CLAUDECODE") == "1" else "other"), own


# Readings are cached so `budget` is cheap to run often; a shared account is read only when a run is about to use it.
CACHE_TTL = knob("CACHE_TTL", 300, 10, 86400,
    "seconds a usage reading is reused")
ERROR_TTL = knob("ERROR_TTL", 60, 5, 3600,
    "seconds a failed usage reading is reused before it is retried")  # a failed read ("error: ..."), often one timeout, is read again sooner than a good one


def expired(c, stamp):
    """Whether a cached reading is due for a new read (a hold on it aside)."""
    ttl = ERROR_TTL if isinstance(c.get("pools"), str) and c["pools"].startswith("error") else CACHE_TTL
    return bool(c.get("invalid")) or stamp - c["at"] > ttl


def cache_path():
    return f"{HOME}/.cache/delegate/readings.json"


def forget_reading(target):
    """Drop a reading that no longer holds; a kept failure (and its sign-in hold) stays."""
    with cache_locked():
        cache = load_cache()
        c = cache.get(target)
        if c:
            if isinstance(c["pools"], list):
                del cache[target]
            else:
                c.pop("last", None)
            save_cache(cache)


def to_json(pools):
    if isinstance(pools, str):
        return pools
    return [{"name": p.name, "left": p.left, "window": p.window.total_seconds(),
             "reset": p.reset and p.reset.timestamp(), "model": p.model} for p in pools]


def from_json(v):
    if isinstance(v, str):
        return v
    return [Pool(p["name"], p["left"], timedelta(seconds=p["window"]),
                 None if not p.get("reset") else datetime.fromtimestamp(p["reset"], timezone.utc), p["model"])
            for p in v]


def sound(c):
    """Whether a cached reading has the shape save_cache writes. Any other is dropped, and the account read again."""
    def number(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    def pools(v):
        return isinstance(v, str) or all(
            isinstance(p.name, str) and number(p.left) and p.window > timedelta(0) and (p.model is None or isinstance(p.model, str))
            for p in from_json(v))
    try:
        return (number(c["at"]) and number(c.get("hold_until", 0)) and pools(c["pools"]) and pools(c.get("last", []))
                and all(number(v) or k == "on" and v is None for k, v in c.get("ratio", {}).items()))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
        return False


def load_cache():
    try:
        with open(cache_path()) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return {t: c for t, c in got.items() if sound(c)} if isinstance(got, dict) else {}


def save_cache(cache):
    path = cache_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}"  # threads of one run save at once
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, path)


@contextmanager
def file_locked(path):
    """Hold `path`'s lock around a read-modify-write of it: parallel writers never overwrite each other."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(f"{path}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def cache_locked():
    """Hold the cache's lock: parallel runs marking accounts never overwrite each other."""
    return file_locked(cache_path())


UNUSABLE_HOLD = knob("UNUSABLE_HOLD", 6 * 3600, 60, 172800,
    "seconds a run-found sign-in failure keeps an account out")  # seconds a run-found sign-in failure outlasts readings: local checks can't see a revoked key
SHORT_HOLD = knob("SHORT_HOLD", 30 * 60, 60, 86400,
    "seconds a bare 401 or 403 keeps an account out")  # a bare 401 or 403: a transient token or a policy answer (Vertex), not a logged-out account
LOCAL = {"claude:work"}  # read from this session's own settings each time, never from another session's reading


def mark_unusable(target, why, now, hold=UNUSABLE_HOLD):
    """A run found the target unable to sign in: record that as its reading and keep it for `hold` seconds
    (UNUSABLE_HOLD), past normal refreshes (whose local checks, like `codex login status`, would call a revoked key
    fine again); `budget --fresh` clears it."""
    with cache_locked():
        cache = load_cache()
        ratio = (cache.get(target) or {}).get("ratio")
        cache[target] = {"at": now.timestamp(), "pools": why, "hold_until": now.timestamp() + hold,
                         **({"ratio": ratio} if ratio else {})}
        save_cache(cache)


def invalidate(target):
    """A run hit the target's quota: its cached reading is stale, so the next read takes a new one at once (a sign-in
    hold stays)."""
    with cache_locked():
        cache = load_cache()
        c = cache.get(target)
        if isinstance(c, dict) and c.get("hold_until", 0) <= time.time():
            c["invalid"] = True
            save_cache(cache)


LIMIT_HIT_MIN, LIMIT_HIT_MAX = 60, 35 * 86400  # seconds: a shorter wait is a retry hint, a longer one is no reset time


HITS_FILE = ".cache/delegate/limit-hits.json"


def hits_path():
    return os.path.join(HOME, HITS_FILE)


def load_hits():
    try:
        with open(hits_path()) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return {t: h for t, h in got.items() if isinstance(h, dict) and isinstance(h.get("until"), (int, float))} if isinstance(got, dict) else {}


def limit_hit(target, now):
    """The sentence for a target whose run said it had reached its limit, until that limit's reset; else None. It stands
    over any reading: the CLI's own refusal is firmer than a usage feed that may lag."""
    h = load_hits().get(target)
    if h and h["until"] > now.timestamp():
        return f"hit its limit in a run, resets in {until(datetime.fromtimestamp(h['until'], timezone.utc), now)}"
    return None


def record_limit_hit(target, text, now):
    """A run on `target` failed with a limit message `text` that names when it resets: keep the target out until then.
    Returns whether one was recorded (no time named, or a wait too short or too long to be a reset, records nothing)."""
    end = parse_reset(text, now)
    if end is None or not LIMIT_HIT_MIN <= (end - now).total_seconds() <= LIMIT_HIT_MAX:
        return False
    with file_locked(hits_path()):
        hits = {t: h for t, h in load_hits().items() if h["until"] > now.timestamp()}
        hits[target] = {"until": end.timestamp(), "at": now.timestamp()}
        tmp = f"{hits_path()}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(hits, f)
        os.replace(tmp, hits_path())
    return True


def clear_limit_hits(targets):
    """The owner asked for a new look (fresh_rows: `tk --fresh`, `budget --fresh`): a recorded limit no longer stands."""
    with file_locked(hits_path()):
        hits = load_hits()
        if not any(t in hits for t in targets):
            return
        tmp = f"{hits_path()}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump({t: h for t, h in hits.items() if t not in targets}, f)
        os.replace(tmp, hits_path())


MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
RESET_AT = re.compile(r"try again at (?:(\w{3})\w* (\d{1,2})(?:st|nd|rd|th)?, (\d{4}) )?(\d{1,2}):(\d\d) ?([AP]M)", re.I)  # codex
RESET_IN = re.compile(r"resets? in (?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?(?![\w])", re.I)  # agy
RESET_CLOCK = re.compile(r"resets? (?:at )?(?:([a-z]{3})[a-z]* (\d{1,2}), )?(\d{1,2})(?::(\d\d))? ?([ap]m)(?: \(([\w/+-]+)\))?",
                         re.I)  # claude: "resets 3pm", "resets Jan 2, 3pm (America/New_York)"
RESET_EPOCH = re.compile(r"limit reached\|(\d{9,11})")  # claude, older


def next_clock(now, hour, minute, zone=None, month=None, day=None, year=None):
    """The next time the wall clock in `zone` (default: the machine's own) shows hour:minute, as aware UTC. Wall-clock
    arithmetic: a DST change before then moves the UTC time, which a fixed-offset astimezone() would not."""
    here = now.astimezone(zone) if zone else now.astimezone().replace(tzinfo=None)
    end = here.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if month:
        end = end.replace(year=here.year if year is None else year, month=month, day=day)
    while True:
        for fold in (0, 1):  # try both passes through a repeated hour
            out = end.replace(fold=fold).astimezone(timezone.utc)
            back = out.astimezone(zone) if zone else out.astimezone()
            if out > now and back.replace(tzinfo=None) == end.replace(tzinfo=None):
                return out
        if year or (month and end.year > here.year):
            return None  # no valid future occurrence on the given date
        end = end.replace(year=end.year + 1) if month else end + timedelta(days=1)


def parse_reset(text, now):
    """When a CLI's limit message says the limit resets, as an aware datetime; None when it names no time. The clock
    times are the machine's local time, as the CLIs print them; a bare clock time is its next occurrence."""
    if m := RESET_EPOCH.search(text):
        return datetime.fromtimestamp(int(m.group(1)), timezone.utc)
    if m := RESET_AT.search(text):  # codex: "Dec 30th, 2026 4:46 AM" in local time, or the bare "4:46 AM" (next occurrence)
        if not 1 <= int(m.group(4)) <= 12 or int(m.group(5)) > 59:
            return None
        hour = int(m.group(4)) % 12 + (12 if m.group(6).upper() == "PM" else 0)
        try:
            if m.group(1):
                mon = MONTHS.get(m.group(1).lower())
                return next_clock(now, hour, int(m.group(5)), month=mon, day=int(m.group(2)), year=int(m.group(3))) if mon else None
            return next_clock(now, hour, int(m.group(5)))
        except ValueError:
            return None
    if (m := RESET_IN.search(text)) and any(m.groups()):
        d, h, mi, s = (int(x or 0) for x in m.groups())
        return now + timedelta(days=d, hours=h, minutes=mi, seconds=s)
    if m := RESET_CLOCK.search(text):
        if not 1 <= int(m.group(3)) <= 12 or int(m.group(4) or 0) > 59:
            return None
        hour = int(m.group(3)) % 12 + (12 if m.group(5).lower() == "pm" else 0)
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(m.group(6)) if m.group(6) else None
        except Exception:
            zone = None
        if m.group(1):  # a dated form: that day's clock time, this year or the next
            mon = MONTHS.get(m.group(1).lower())
            if not mon:
                return None
            try:
                return next_clock(now, hour, int(m.group(4) or 0), zone, mon, int(m.group(2)))
            except ValueError:
                return None
        return next_clock(now, hour, int(m.group(4) or 0), zone)
    return None


def collect(target, now):
    """-> [Pool] or a status string."""
    t = TARGETS[target]
    if not shutil.which(t.tool):  # a login problem, not an error: kept for the cache's 5 minutes, and the way out is named
        return f"not set up ({t.tool} not found on PATH)"
    try:
        return {"claude": claude, "codex": codex, "agy": agy, "grok": grok}[t.tool](t.account, now)
    except subprocess.TimeoutExpired:  # run() killed a probe that said nothing; the next run reads it again
        return f"error: {t.tool} did not answer in time"
    except Exception as e:  # one broken CLI must not hide the others
        return f"error: {type(e).__name__}: {str(e)[:80]}"


# Org-billed accounts report no usage, so the owner records it (`delegate used`): percent of the month's budget (or the
# week's allowance) used.
RECORDED_FRESH_H = knob("RECORDED_FRESH_H", 36, 1, 168,
    "a recorded figure this young that shows the week or month under-used makes the account ok to spend")
RUN_COST_USD = knob("RUN_COST_USD", 0.75, 0.01, 50.0,
    "dollars a delegated work run counts against the shared budget until a new figure includes it")
USED_FILE = ".local/state/delegate/used.json"
RUNS_DIR = ".cache/delegate/runs"  # delegate-cli's RUNS: one folder per run, named by its UTC start, holding a plan.json


_RUN_PLANS = {}  # (runs folder, run name) -> (folder mtime, [(target, start) of each attempt]): looked at again when the folder changes


def work_run_starts(since, targets=None):
    """Start times (epoch seconds, sorted) after `since` for the given targets (default: work), from each run's
    plan and its `attempt-*.json` retries. The work accounts bill one budget that is read only now and then, so these
    runs are the spending a recorded figure cannot show yet. Never fails: what cannot be read counts nothing."""
    root = os.path.join(HOME, RUNS_DIR)
    try:
        floor = (datetime.fromtimestamp(since, timezone.utc) - timedelta(days=1)).strftime("%Y%m%dT%H%M%S")
        names = [n for n in os.listdir(root) if n >= floor]  # the name is the start in UTC; a day of slack covers a late attempt
    except (OSError, ValueError, OverflowError):
        return []
    found = []
    for name in names:
        try:
            folder = os.path.join(root, name)
            mtime = os.stat(folder).st_mtime_ns
            if _RUN_PLANS.get((root, name), (None,))[0] != mtime:
                starts = []
                with open(os.path.join(folder, "plan.json")) as f:
                    plan = json.load(f)
                started = float(plan["started"])
                if not math.isfinite(started):
                    raise ValueError("started")
                starts += [(t, started) for t in plan["targets"]]
                for extra in sorted(x for x in os.listdir(folder) if x.startswith("attempt-") and x.endswith(".json")):
                    try:
                        with open(os.path.join(folder, extra)) as f:
                            got = json.load(f)
                        when = float(got["started"])
                        if math.isfinite(when):
                            starts.append((got["target"], when))
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
                _RUN_PLANS[(root, name)] = (mtime, starts)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # not written yet, or not a run folder: looked at again next time
        found += [at for t, at in _RUN_PLANS[(root, name)][1] if at > since and t in (targets or WORK_TARGETS)]
    return sorted(found)


def month_before(d):
    """The same day a month earlier, or that month's last day."""
    y, m = (d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12)
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def next_month(now):
    """Local midnight on the 1st of next month."""
    local = now.astimezone()
    y, m = (local.year, local.month + 1) if local.month < 12 else (local.year + 1, 1)
    return datetime(y, m, 1).astimezone()


class UsedUnreadable(ValueError):
    """The usage-figures file exists and cannot be read as a JSON object: a writer must not replace it."""


def load_used(strict=False):
    """The recorded figures; a missing or broken file is none. With `strict`, for a caller about to rewrite the file,
    a broken one raises UsedUnreadable instead: writing back "none plus this one" would lose every other figure."""
    path = os.path.join(HOME, USED_FILE)

    def once(pairs):  # a key given twice: the later one would silently replace the earlier figure
        if len({k for k, _ in pairs}) != len(pairs):
            raise ValueError("a key is given twice")
        return dict(pairs)

    try:
        with open(path) as f:
            data = json.load(f, object_pairs_hook=once if strict else None)
    except FileNotFoundError:
        if strict and os.path.islink(path):  # a link to somewhere that is not there now: not "no figures yet"
            raise UsedUnreadable(f"{path} is a link to a file that is not there") from None
        return {}
    except (OSError, ValueError, RecursionError) as e:
        if strict:
            raise UsedUnreadable(f"{path} is unreadable: {e}") from None
        return {}
    if not isinstance(data, dict):
        if strict:
            raise UsedUnreadable(f"{path} is unreadable: it is not a JSON object")
        return {}
    return data


def save_used(target, entry):
    """Record one account's figure ({used, at, reset}); None removes it."""
    save_used_many({target: entry})


def save_used_many(changes):
    """Apply {key: entry or None} in one file replacement: a reader never sees a half-made change."""
    def change(data):
        for key, entry in changes.items():
            data.pop(key, None)
            if entry:
                data[key] = entry
    edit_used(change)


def save_week(target, entry):
    """Record one account's weekly allowance. A monthly figure filed under that account, from before the two shared one
    budget, is the pool's: it moves there, not out."""
    def change(data):
        month = pool_entry(datetime.fromtimestamp(entry["at"], timezone.utc), data)
        if month:
            data["work"] = month
        data[target] = entry
    edit_used(change)


def save_month(entry, unless_newer=False):
    """Record the shared monthly figure. An older per-account one must not outlive it; a weekly allowance is another limit
    and stays. -> False when `unless_newer` and the figure there was taken no earlier: nothing is written."""
    def change(data):
        old = unless_newer and pool_entry(datetime.fromtimestamp(entry["at"], timezone.utc), data)
        if old and old["at"] >= entry["at"]:
            return False
        for t in WORK_TARGETS:
            if not (isinstance(data.get(t), dict) and data[t].get("period") == "week"):
                data.pop(t, None)
        data["work"] = entry
    return edit_used(change)


def edit_used(change):
    """Run `change(figures)` and write the result, all under the file's lock, so sessions recording at once keep each
    other's figures. A `change` returning False writes nothing."""
    path = os.path.join(HOME, USED_FILE)
    with file_locked(path):
        data = load_used(strict=True)
        if change(data) is False:
            return False
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    return True


WORK_POOL_FILE = ".config/delegate/work-pool.json"
WORK_TARGETS = ("codex:work", "claude:work")  # one dollar budget between them
WORK_DEFAULT = {
    "budget_usd": 2000,  # the shared monthly budget; a dollar figure that names its own budget overrides it
    "switch_at_pct": 100,  # phase 2 starts when this percent of the budget is spent
    "phases": {  # accounts: what automatic routing may use; tiers: the model tiers allowed there (none listed: all)
        "1": {"accounts": ["codex:work"], "tiers": {}},
        "2": {"accounts": ["codex:work", "claude:work"], "tiers": {"codex:work": ["cheap"], "claude:work": ["cheap"]}},
    },
}
TIER_NAMES = ("cheap", "balanced", "top")


WARNED = set()


def warn_once(text):
    """One line per process, however often the rule behind it is asked."""
    if text not in WARNED:
        WARNED.add(text)
        print(f"delegate: {text}", file=sys.stderr)


def work_config():
    """The work-pool rule: WORK_DEFAULT with any valid keys of ~/.config/delegate/work-pool.json laid over it. A bad key
    is ignored with one stderr line and the default stands."""
    cfg = json.loads(json.dumps(WORK_DEFAULT))
    try:
        with open(os.path.join(HOME, WORK_POOL_FILE)) as f:
            got = json.load(f)
        assert isinstance(got, dict)
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError, AssertionError):
        warn_once(f"{WORK_POOL_FILE} is not a JSON object; using the defaults")
        return cfg

    def bad(what):
        warn_once(f"{WORK_POOL_FILE}: {what} ignored")

    if "budget_usd" in got:
        if isinstance(got["budget_usd"], (int, float)) and not isinstance(got["budget_usd"], bool) and 0 < got["budget_usd"] < 1e9:
            cfg["budget_usd"] = got["budget_usd"]
        else:
            bad("budget_usd")
    if "switch_at_pct" in got:
        v = got["switch_at_pct"]
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 1 <= v <= 100:
            cfg["switch_at_pct"] = v
        else:
            bad("switch_at_pct")
    if "phases" in got and not isinstance(got["phases"], dict):
        bad("phases")
    for n, ph in got["phases"].items() if isinstance(got.get("phases"), dict) else []:
        if n not in cfg["phases"] or not isinstance(ph, dict):
            bad(f"phase {n!r}")
            continue
        accts = ph.get("accounts", cfg["phases"][n]["accounts"])
        if isinstance(accts, list) and accts and all(a in WORK_TARGETS for a in accts):
            cfg["phases"][n]["accounts"] = list(dict.fromkeys(accts))
        else:
            bad(f"phase {n} accounts")
        tiers = ph.get("tiers", cfg["phases"][n]["tiers"])
        if isinstance(tiers, dict) and all(a in WORK_TARGETS and isinstance(v, list) and v and all(x in TIER_NAMES for x in v)
                                           for a, v in tiers.items()):
            cfg["phases"][n]["tiers"] = {a: list(dict.fromkeys(v)) for a, v in tiers.items()}
        else:
            bad(f"phase {n} tiers")
    return cfg


def pool_entry(now=None, data=None):
    """The shared work budget's monthly figure ({used, at, reset, ...}): the newest unexpired of the "work" entry and the
    per-account figures recorded before the pool existed. None without one. A weekly allowance is not the budget: it
    stays under its own account and never stands in for, or replaces, the monthly figure."""
    now = (now or datetime.now(timezone.utc)).timestamp()
    data = load_used() if data is None else data
    live = [x for k in ("work", *WORK_TARGETS) if isinstance(x := data.get(k), dict) and x.get("period") != "week"
            and isinstance(x.get("at"), (int, float)) and isinstance(x.get("reset"), (int, float)) and x["reset"] > now]
    return max(live, key=lambda x: x["at"]) if live else None


def work_phase(now=None, entry=None):
    """1 until the shared work budget is spent (`switch_at_pct`), then 2. No figure, or one past its reset, is phase 1:
    the budget is not known to be spent. `entry`: the monthly figure a caller has already read."""
    now = now or datetime.now(timezone.utc)
    try:
        e = entry or pool_entry(now)
        if not e:
            return 1
        if isinstance(e.get("spent"), (int, float)) and isinstance(e.get("budget"), (int, float)) and e["budget"] > 0:
            pct = 100.0 * e["spent"] / e["budget"]
        else:
            pct = float(e["used"])
        return 2 if pct >= work_config()["switch_at_pct"] - 1e-6 else 1  # exact spend must not miss on float rounding
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return 1


def work_routable(target, now=None):
    """Whether automatic routing may use this account: any non-work account, a work account the running phase lists."""
    return target not in WORK_TARGETS or target in work_config()["phases"][str(work_phase(now))]["accounts"]


def work_tier_cap(target, now=None):
    """The highest model tier a work account may run in the running phase, or None for no limit."""
    if target not in WORK_TARGETS:
        return None
    allowed = work_config()["phases"][str(work_phase(now))]["tiers"].get(target)
    return max(allowed, key=TIER_NAMES.index) if allowed else None


def money(x):
    return f"${x:,.0f}" if abs(x - round(x)) < 0.005 else f"${x:,.2f}"


def recorded_entry(target, now):
    """The stored figure recorded() judges, or None. A work account can have two, the shared monthly budget and its own
    weekly allowance: the week's when it holds the account back harder (blocked, else the slower pace), or says to spend
    and the month neither holds nor lapses sooner; else the month's."""
    data = load_used()  # once: another session may record between two reads
    month = pool_entry(now, data) if target in WORK_TARGETS else None
    own = data.get(target)
    if not month:
        return own
    if not (isinstance(own, dict) and own.get("period") == "week"):
        return month
    weekly, monthly = (recorded(target, now, e) or ("metered", None) for e in (own, month))  # past its reset: none

    def held(got):  # the smaller holds harder
        return (0, 0) if got[0] == "blocked" else (1, got[1]) if got[0] == "hold" else (2, 0)

    spend = weekly[0] == "ok" and (monthly[0] == "metered" or monthly[0] == "ok" and own["reset"] < month["reset"])
    return own if spend or held(weekly) < held(monthly) else month


def pool_budget(e):
    """The dollars a monthly figure is a share of: its own, else the work-pool rule's."""
    got = e.get("budget")
    return float(got) if isinstance(got, (int, float)) and math.isfinite(got) and got > 0 else float(work_config()["budget_usd"])


RUN_COST_PCT = knob("RUN_COST_PCT", 2.0, 0.1, 50.0,
    "percent of a week one delegated run counts when spacing runs of an own account that is ahead of pace")


def own_long_pool(target, now):
    """The long window that holds an own account behind pace (ahead of its even spend), else None."""
    t = TARGETS.get(target)
    if not t or t.shared or t.other or target in WORK_TARGETS:
        return None
    c = load_cache().get(target)
    if not c or isinstance(c.get("pools"), str):  # an error reading holds nothing
        return None
    try:
        pools = [fresh(p, now) for p in from_json(c["pools"]) if routed(t.tool, p, t.family)]
    except (KeyError, TypeError, ValueError):
        return None
    held = [p for p in pools if p.reset and p.left > 0 and not is_short(p, pools) and pace(p, now) < HOLD_BELOW]
    return min(held, key=lambda p: pace(p, now), default=None)


def own_gap(target, now):
    """hold_gap() for an own account: what is left of the week, at RUN_COST_PCT a run, spread over the time to its reset."""
    p = own_long_pool(target, now)
    if not p:
        return 0
    gap = (p.reset - now).total_seconds() * RUN_COST_PCT / p.left
    runs = work_run_starts(now.timestamp() - gap, (target,))
    return max(0, int(min(runs[-1] + gap, p.reset.timestamp()) - now.timestamp())) if runs else 0


def hold_gap(target, now):
    """Seconds before an account on hold may take another run, 0 when it may now (or is not on hold). A hold sends one
    run per call, which over many calls spends the budget as fast as ever; this spaces them so what is left lasts to the
    reset: the room still left (dollars) over the time to the reset, at RUN_COST_USD a run. Only the shared monthly
    budget is spaced (even when a weekly allowance is what holds the account back), and only from the runs delegate itself
    started."""
    if target not in WORK_TARGETS:
        return own_gap(target, now)
    try:
        e = pool_entry(now)
        got = e and recorded(target, now, e)
        if not got or got[0] != "hold":
            return 0
        runs = work_run_starts(e["at"])
        left = pool_used(e, len(runs))[1]
        span = e["reset"] - now.timestamp()
        if not runs or left <= 0 or span <= 0:
            return 0  # none counted since the figure (the figure already has them), or blocked/expired: not a spacing matter
        return max(0, int(runs[-1] + span * RUN_COST_USD / left - now.timestamp()))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return 0


def pool_used(e, runs):
    """(percent of the monthly budget spent, dollars left) from a figure and the number of runs delegate has started since
    it: from the exact spend when the figure has it (its `used` is rounded down), else from `used`; each run at RUN_COST_USD."""
    budget = pool_budget(e)
    spent = e.get("spent")
    if isinstance(spent, (int, float)) and math.isfinite(spent) and e.get("budget") == budget:
        base = float(spent)
    else:
        base = budget * float(e["used"]) / 100
    base += runs * RUN_COST_USD
    return 100.0 * base / budget, budget - base


def recorded(target, now, entry=None):
    """(verdict, R or None, reason) from the owner's figure, or None without one for the running month. Judged as of
    when it was taken: time passing must not clear an account other sessions may still be spending. A figure only
    holds an account back: on pace, it ranks like no figure at all, so an old one can't promote the account. A fresh
    weekly or monthly figure showing the period well under-used promotes it ("ok", RECORDED_FRESH_H). `entry`: a
    caller's own recorded_entry(), so that what it says about the figure is about the one judged."""
    try:
        e = entry or recorded_entry(target, now)
        used = int(e["used"])
        at = datetime.fromtimestamp(e["at"], timezone.utc)
        reset = datetime.fromtimestamp(e["reset"], timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    if now >= reset:
        return None
    week = e.get("period") == "week"
    what = "week's allowance" if week else "budget"
    age = now - at
    old = age > timedelta(hours=RECORDED_FRESH_H)
    src = e.get("source") if isinstance(e.get("source"), str) else None  # a scheduled reader, not the owner's hand
    how = f"read by {src}" if src else "recorded figure"
    fix = "no newer reading has been recorded since" if src else "refresh it with `delegate used`"
    dollars = ""
    finite = lambda k: isinstance(e.get(k), (int, float)) and math.isfinite(e[k])  # noqa: E731 - a hand-edited file
    if target in WORK_TARGETS and finite("spent") and finite("budget"):
        split = ", ".join(f"{k} {money(e[k])}" for k in ("claude", "codex") if finite(k))
        dollars = f" ({money(e['spent'])} of {money(e['budget'])}{f'; {split}' if split else ''})"
    since = ""
    if target in WORK_TARGETS and not week:  # the figure is daily: the runs delegate has started since are not in it yet
        runs = len(work_run_starts(e["at"]))
        used = pool_used(e, runs)[0]  # from the exact spend, not its rounded-down percent
        if runs:
            since = f", plus {runs} delegated runs since (about {money(runs * RUN_COST_USD)} counted)"
    why = (f"{what} {used:.0f}% used{dollars}{since} as of {at.astimezone():%m-%d}, resets in {until(reset, now)} ({how}"
           f"{f', {age.days}d old: {fix}' if old else ''})")
    if target in WORK_TARGETS and not week and work_phase(now, e) == 2:
        return "metered", None, f"{why}: past the budget, lowest models only"  # both accounts run freely, lowest tier only
    if used >= 100:
        return "blocked", None, why
    if week:  # a weekly allowance follows the same even line as a read week
        r = pace(Pool("week", 100 - used, WEEK, reset), at)
    else:
        # In local time, as next_month set it (UTC dates differ east of it), and a clock change in between must not move it.
        start = month_before(reset.astimezone().replace(tzinfo=None)).astimezone()
        r = pace(Pool("month", 100 - used, reset - start, reset), at)
    if r < HOLD_BELOW:
        return "hold", r, f"{why}: behind pace"
    if r > (1.1 if week else 1.3) and not old:  # a week (a month: by more) under-used on a fresh figure: the spare lapses unless used, so it is spent
        return "ok", r, f"{why}: under-used, use it"
    return "metered", None, why


FEED_MAX_BYTES = 64 * 1024
FEED_MAX_AGE = timedelta(hours=24)  # a reader runs daily: an older answer is a missed run, not today's figure
FEED_SKEW = timedelta(minutes=5)
FEED_OVER = 1.1  # spend can pass the budget a little before the tools cut off; past this the numbers are not believed


def read_feed(path, now):
    """{spent, budget, split, at, reset} from a usage reader's result file, one JSON object (references/usage-feed.md).
    ValueError, saying why, for anything else: the caller then keeps the figure it had."""
    try:
        with open(path, "rb") as f:
            raw = f.read(FEED_MAX_BYTES + 1)
    except OSError as e:
        raise ValueError(f"cannot read it ({e.strerror})") from None
    if len(raw) > FEED_MAX_BYTES:
        raise ValueError("too large for a usage result")
    twice = []

    def once(pairs):
        if len(dict(pairs)) != len(pairs):
            twice.append(True)
        return dict(pairs)

    try:
        d = json.loads(raw, object_pairs_hook=once)
    except (ValueError, RecursionError):
        d = None
    if twice:
        raise ValueError("a key is given twice")
    if not isinstance(d, dict):
        raise ValueError("not one JSON object")
    if "error" in d:
        said = "".join(c for c in str(d["error"])[:200] if c.isprintable())
        raise ValueError(f"the reader reported: {said}")

    def dollars(key):
        v = d.get(key)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v < 1e9:  # also refuses NaN and Infinity
            raise ValueError(f"{key} is not a dollar number")
        return float(v)

    spent, budget = (round(dollars(k), 2) for k in ("spent_usd", "budget_usd"))  # cents, as recorded, then checked
    if budget <= 0:
        raise ValueError("budget_usd must be more than 0")
    if spent > round(budget * FEED_OVER, 2):
        raise ValueError("spent_usd is far above budget_usd")
    split = {k: dollars(f"{k}_usd") for k in ("claude", "codex") if d.get(f"{k}_usd") is not None}
    split = {k: round(v, 2) for k, v in split.items()}
    if round(sum(split.values()), 2) > spent:
        raise ValueError("claude_usd and codex_usd add up to more than spent_usd")
    try:
        at = datetime.fromisoformat(re.sub(r"Z$", "+00:00", d["as_of"]))
        assert at.tzinfo is not None
        age = now - at
    except (KeyError, TypeError, ValueError, OverflowError, AssertionError):
        raise ValueError("as_of is not an ISO time with its zone") from None
    if age < -FEED_SKEW:
        raise ValueError("as_of is in the future")
    if age > FEED_MAX_AGE:
        raise ValueError(f"as_of is {age.days}d {age.seconds // 3600}h old")
    try:
        if d.get("resets") is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d["resets"]):
            raise ValueError
        reset = (datetime.strptime(d["resets"], "%Y-%m-%d").astimezone() if d.get("resets") is not None
                 else next_month(at))
        start = month_before(reset.astimezone().replace(tzinfo=None)).astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError("resets is not a YYYY-MM-DD date") from None
    if not (start <= at < reset and start <= now < reset):  # a reading just ahead of the clock opens no new month early
        raise ValueError("the reading and resets are not of the running month")
    return {"spent": spent, "budget": budget, "split": split, "at": at, "reset": reset}


def reset_lapse(target, now):
    """When a declared usage reset of another person's account expires soon (resets.py), else None; never fails."""
    try:
        import resets
        return resets.lapse_until(target, now)
    except Exception:  # noqa: BLE001 - resets are optional
        return None


def reset_extra(target, now):
    """Percent of a week the declared resets of another person's account that expire inside the lapse term (and not in
    its last minutes) refill, 0 with none or on a failure. Resets beyond the term are not the owner's agreed lapse."""
    try:
        import resets
        near = [e for e in resets.active(resets.load(), target, now)
                if resets.CREDIT_LAST < e["expires"] - now <= timedelta(hours=resets.RESET_LAPSE_HOURS)
                and e["kind"] != "5h"]  # it refills the 5h window only: nothing for the week that must stay open
        return resets.extra_pct(target, now, near) if near else 0.0
    except Exception:  # noqa: BLE001 - resets are optional
        return 0.0


def judge(target, pools, now, own=None, learned=None):
    """-> (verdict, R, reason). `own`: the claude target the caller itself spends (its subagents too). `learned`: the
    target's window/week sums (learn_ratio) and whether its last reading surged ("on"), for the surge test. "surge" is
    "ok" with a week that lapses unless used hard: picked first, each 5h window down to SURGE_KEEP_5H. "spare": shared_assess."""
    if hit := limit_hit(target, now):  # a run was told its limit is reached: no reading lifts that before the reset
        return "blocked", None, hit
    if target in WORK_TARGETS and not isinstance(pools, str):  # one budget: a read quota does not lift the pool's hold
        got = recorded(target, now)
        if got and got[0] in ("hold", "blocked"):
            if got[0] == "hold" and (live := judge_reading(target, pools, now, own, learned))[0] == "blocked":
                return live  # a limit already reached is worse than a hold
            return got
    return judge_reading(target, pools, now, own, learned)


def judge_reading(target, pools, now, own=None, learned=None):
    """judge() without a work account's recorded figure holding it."""
    t = TARGETS[target]
    if isinstance(pools, str):
        if not pools.startswith(METERED):
            return pools, None, ""
        return recorded(target, now) or ("metered", None, pools)
    mine = [p for p in pools if routed(t.tool, p, t.family)]
    if not mine and t.tool == "agy":  # judged only by those pools: none read, no run
        return f"no {'Claude/GPT' if t.family == 'claude' else 'Gemini'} pool reported", None, ""
    if t.shared or t.other:  # another person's account: owner first, whatever the tool; it never surges
        verdict, r, why = shared_assess(pools if t.tool == "claude" else mine, now, reset_lapse(target, now), reset_extra(target, now))
        if verdict != "blocked" and target == own:  # the caller runs on the shared account: stricter rule wins
            verdict, r, why2 = assess(mine, now, orchestrator=True)
            why = why2 if verdict != "ok" else why
        if verdict != "blocked" and target != own and (why2 := reserved(target, pools if t.tool == "claude" else mine, now)):
            return "reserved", r, why2  # an anchor on a shared account: the reserve comes before its lapse rule
        return ("ok" if verdict == "spare" and not t.shared else verdict), r, why
    anchor = target == ANCHOR
    hot = None if target == own or anchor else surge(mine, now, ratio_of(learned, mine),
                                                     (learned or {}).get("on"))  # own: the Agent tool's; the anchor never surges
    verdict, r, why = assess(mine, now, orchestrator=target == own or anchor, floor=SURGE_KEEP_5H if hot else None,
                             surging=bool(hot))
    if verdict != "blocked" and target != own and (why2 := reserved(target, mine, now)):
        return "reserved", r, why2
    return ("surge", r, hot) if hot and verdict == "ok" else (verdict, r, why)


LOGIN_PROBLEMS = ("logged out", "not set up")  # a read can't fix these: only a login can


def running_week(pools, now):
    """A lapsed Claude reading as the week now running: the weekly reset keeps its day and hour, so that week ends
    whole weeks later. Counted as full, its use unknown: only ever a reason to try it, and a read then decides."""
    wk = next((p for p in pools if p.model is None and p.window == WEEK and p.reset), None)
    if not wk or wk.reset > now:
        return pools
    return [Pool(wk.name, 100.0, WEEK, wk.reset + ((now - wk.reset) // WEEK + 1) * WEEK)]


def spare_possible(target, c, now):
    """Whether a run should try a shared account first, judged from its cached reading `c` without a request, its 5h
    window aside: shared_assess says "spare". With no good reading it is not: its reset day is unknown."""
    if not available(target) or not TARGETS[target].shared or target == caller()[1] or unmade(target):
        return False
    if not c or c.get("hold_until", 0) > now.timestamp():
        return False
    got = c.get("pools")
    if isinstance(got, str):
        if got.startswith(LOGIN_PROBLEMS):
            return False
        got = c.get("last")  # after a failed read, its last good pools
        if not isinstance(got, list):
            return False
    pools = running_week(from_json(got), now)
    return shared_assess([p for p in pools if not is_short(p, pools)], now)[0] == "spare"


def spare_hint(target, c, now):
    """spare_possible for the session-start hint, which no fresh read follows: only from a delegated run's own good
    reading, judged now with its 5h window, so it never names an account a run would refuse on that reading."""
    if not (spare_possible(target, c, now) and c.get("by_run") and isinstance(c.get("pools"), list)):
        return False
    pools = from_json(c["pools"])
    if any(p.window > H5 and p.reset and p.reset <= now for p in pools):  # that week is over; this one is unread
        return False
    return shared_assess(pools, now)[0] == "spare"


# Accounts a machine need not have: the shared ones, and Grok.
OPTIONAL_HOMES = {"claude:personal2": ".claude-per2", "codex:personal2": ".codex-personal2",
                  "grok:personal": ".grok-personal"}


def unmade(t):
    """An optional account with no home here is not enabled on this machine, and is never read."""
    return t in OPTIONAL_HOMES and not os.path.isdir(f"{HOME}/{OPTIONAL_HOMES[t]}")


def reusable(c, stamp, reuse):
    """Whether `c`, a cached reading a run took, is under `reuse` seconds old and worth no new request: a good one, or
    a login problem (only a login changes it). A voided or failed reading is never reused."""
    if not (reuse and c and c.get("by_run") and not c.get("invalid") and 0 <= stamp - c.get("at", 0) <= reuse):
        return False
    return isinstance(c.get("pools"), list) or str(c.get("pools")).startswith(LOGIN_PROBLEMS)


def needs_read(t, c, stamp, refresh=False, probe=False, reuse=0):
    """Whether readings() would read target t (cached as c) again now: the one rule for it, which the decision view uses to say
    which answers a run may change by reading first."""
    if unmade(t):  # a local check, no request
        return False
    if TARGETS[t].shared:
        return probe and (c or {}).get("hold_until", 0) <= stamp and not reusable(c, stamp, reuse)  # not under a sign-in hold
    if refresh is True or not c:
        return True
    return c.get("hold_until", 0) <= stamp and (refresh == "run" or t in LOCAL or expired(c, stamp))


NO_COLLECT = False  # set by delegate-cli's read_only(): readings() returns the cache and never collects, writes or kicks


def readings(targets, now, refresh=False, probe_shared=(), reuse=0):
    """{target: (pools or status, age in seconds)}. Cached readings younger than CACHE_TTL are reused unless
    `refresh` ("run" respects sign-in holds, True clears them). A shared account is never read here unless named in
    `probe_shared` (each read is a real request on the owner's account) and its last run reading is older than `reuse` seconds; otherwise its last reading is
    returned with its age, or a status saying it is unread. Targets on one tool and account share one read."""
    cache, stamp = load_cache(), now.timestamp()
    g = "grok:personal"  # its login file is looked at every time: a cached reading must not outlive a logout
    gone = g in targets and not unmade(g) and not os.path.isfile(f"{HOME}/.grok-personal/auth.json")
    if gone:
        cache = {**cache, g: {"at": stamp, "pools": f"logged out: {GROK_LOGIN}"}}
    want = [t for t in targets if needs_read(t, cache.get(t), stamp, refresh, t in probe_shared, reuse)]
    if NO_COLLECT:
        # LOCAL: this session's own settings, no request: evaluated, only not written down
        cache = {**cache, **{t: {"at": stamp, "pools": to_json(collect(t, now))} for t in want if t in LOCAL}}
        want = []
    if want:
        holds = {t: (cache.get(t) or {}).get("hold_until") for t in want}
        same = {}  # one read per tool and account: agy:personal and agy-claude:personal run the same /usage
        for t in want:
            same.setdefault((TARGETS[t].tool, TARGETS[t].account), t)
        with ThreadPoolExecutor(len(same)) as ex:
            reads = dict(zip(same, ex.map(lambda t: collect(t, now), same.values())))
        for t in want:
            key = (TARGETS[t].tool, TARGETS[t].account)
            got = reads[key]
            old, learned = cache.get(t) or {}, dict((cache.get(t) or {}).get("ratio") or {})
            if not isinstance(got, str):
                def mine(ps, x=TARGETS[t]):
                    return [p for p in ps if routed(x.tool, p, x.family)]
                if isinstance(old.get("pools"), list):
                    learned = learn_ratio(mine(from_json(old["pools"])), mine(got), learned, old.get("at"))
                pair = window_week(mine(got))
                hot = not TARGETS[t].shared and surge(mine(got), now, ratio_of(learned, mine(got)), learned.get("on"))
                learned["on"] = pair[1].reset.timestamp() if hot else None
            # A failed read (a 5h limit, say) keeps the last good pools, so spare_possible still knows the week
            last = old.get("pools") if isinstance(old.get("pools"), list) else old.get("last")
            keep = isinstance(got, str) and not got.startswith(LOGIN_PROBLEMS) and last
            cache[t] = {"at": stamp, "pools": to_json(got), **({"ratio": learned} if learned else {}),
                        **({"last": last} if keep else {}),
                        **({"by_run": True} if TARGETS[t].shared else {}),  # only a run probes a shared one
                        **({"probe": PROBE_STATS[key]} if key in PROBE_STATS else {})}  # cost and time of the request
        with cache_locked():
            latest = load_cache()  # another process may have written while these were being read
            for t in want:
                hold = (latest.get(t) or {}).get("hold_until")
                if not hold or hold == holds[t]:  # a new hold means a run failed to sign in meanwhile: keep that
                    latest[t] = cache[t]
            cache = latest
            save_cache(cache)
        for t in want:
            got = from_json(cache[t]["pools"])
            family = TARGETS[t].family
            if not isinstance(got, str) and kicks(TARGETS[t].tool, got, now, TARGETS[t].other, family):
                kick(TARGETS[t].account, family)
    out = {}
    for t in targets:
        c = cache.get(t)
        if unmade(t):
            out[t] = (f"not set up (~/{OPTIONAL_HOMES[t]} missing)", None)
        elif t == g and gone:  # a save above takes the cache from disk again
            out[t] = (f"logged out: {GROK_LOGIN}", 0)
        elif c is None:
            out[t] = ("unread: a shared account is read only when a run is about to use it" if TARGETS[t].shared
                      else "unread: not read on this machine yet; a run reads it first", None)
        else:
            out[t] = (from_json(c["pools"]), stamp - c["at"])
    return out


def fresh_rows(targets, now, probe_shared=()):
    """rows() for the owner's new look (`tk --fresh`, `delegate budget --fresh`): a limit a run was told of no longer
    stands. Only the owner asking clears it: a run's own refresh (an owner check before a named start) keeps it."""
    clear_limit_hits(targets)
    return rows(targets, now, True, probe_shared)


def rows(targets, now, refresh=False, probe_shared=(), reuse=0):
    """[{target, verdict, r, why, pools, age}] best first; `pools`: those the target draws on, plus single-model limits
    (agy and agy-claude share one reading, not pools). `reuse`: see readings()."""
    _, own = caller()
    got = readings(targets, now, refresh, probe_shared, reuse)
    learned = load_cache()
    res = []
    for t in targets:
        pools, age = got[t]
        verdict, r, why = judge(t, pools, now, own, (learned.get(t) or {}).get("ratio"))
        if TARGETS[t].shared and age is not None and age > SHARED_PROBE_MAX_AGE and verdict in ("ok", "spare"):
            verdict = "stale"  # display only; a run re-reads it first
        res.append({"target": t, "verdict": verdict, "r": r, "why": why, "age": age,
                    "pools": [] if isinstance(pools, str) else
                    [p for p in pools if routed(TARGETS[t].tool, p, TARGETS[t].family) or p.model], "own": t == own})
    ordered = order([(x["target"], x["verdict"], x["r"], x["why"]) for x in res])
    by = {x["target"]: x for x in res}
    return [by[t] for t, *_ in ordered]



ROUTE_WORDS = {"ok": "can take a run now", "busy": "BUSY, cannot take a run now", "no": "will not be used now",
               "left out": "not used by this kind of run"}  # what the decision says of an account, in `budget` and `tokens`


LEGEND = f"""\
Each row: verdict, account, pace, then the pool that decides it (or why it can't be read), [model family,
first-choice model, notes]. The verdict judges the reading alone. A `delegate:` line under a row says why a default
review run does not start there now all the same (another run holds it, its next run is not due, or it is never picked).
  surge    its week lapses unless used hard (more than half of each remaining short window, 5h or Codex's 1d):
           picked first, each window used down to {SURGE_KEEP_5H}% left. Your own accounts only.
  spare    another person's shared account with quota that would lapse (or under its share line),
           owner idle: picked first.
  ok       has room: delegate picks it, unless a `delegate:` line says otherwise.
  hold     behind pace (pace below {HOLD_BELOW}; {HOLD_BELOW_ORCH} for this session's own account), or a short window
           near its floor: at most one run per call.
  blocked  a pool is empty, or a short window is at its floor ({FLOOR_5H}% left; {FLOOR_5H_ORCH}% for this session's own
           account): not used until the reset shown. "Near" the floor is within twice it.
  metered  billed per token, no quota to read; work accounts take at most 2 runs per call. `delegate used` records
           such an account's month so far: used faster than the month passes it is on hold, used up blocked.
  reserved the anchor account (claude:personal), whose week is at or below its floor ({ANCHOR_FLOOR}%): delegate never
           spends it below that, and spends every other account first, so sessions and the scheduler never run dry.
  stale    another person's shared account, read too long ago: read afresh right before a run would use it.
  -        not usable here, or not read yet; the reason follows (not set up, logged out, unread, an error).
  pace     how fast the account may spend: 1.00 is on its line (every window is spent evenly), above 1 there is spare that lapses unused at the reset, below 1 spending now would run
           out early. "-": no quota to pace.
  Indented lines: each pool, the percent of it still left, and when it resets (and how long until then);
  "unstarted": its window starts with the next use; "(model only)": a limit on one model, not the account."""


def print_rows(title, rs, now, routes=None):
    print(f"{title}:")
    for x in rs:
        t = TARGETS[x["target"]]
        tags = ([t.family] + ([x["model"]] if x.get("model") else []) + (["another person's"] if t.other else [])
                + (["shared"] if t.shared else []) + (["this session"] if x["own"] else []))
        if x["age"] is not None and x["age"] > 60:
            tags.append(f"read {int(x['age'] // 60)}m ago")
        label = f"{x['target']:<17}"
        if x["verdict"] not in RANK:
            print(f"  {'-':<7} {label} {x['verdict']}")
            continue
        r = "-" if x["r"] is None else f"{x['r']:.2f}"
        print(f"  {x['verdict']:<7} {label} pace={r:<5} {x['why']}  [{', '.join(tags)}]")
        route = (routes or {}).get(x["target"])
        if route and route["state"] != "ok":
            print(f"            delegate: {ROUTE_WORDS[route['state']]}: {route['why']}")
        for p in sorted(x["pools"], key=lambda p: p.reset or now + timedelta(days=999)):
            when = f"{p.reset:%Y-%m-%dT%H:%MZ}  {until(p.reset, now)}" if p.reset else "unknown"
            tag = " (model only)" if p.model else " unstarted" if unstarted(p, now) else ""
            print(f"            {p.name:<22} {p.left:>3.0f}% left  resets {when}{tag}")


def rows_json(rs):
    return [{**{k: v for k, v in x.items() if k != "pools"}, "family": TARGETS[x["target"]].family,
             "shared": TARGETS[x["target"]].shared, "owner": "other" if TARGETS[x["target"]].other else "user",
             "pools": to_json(x["pools"])} for x in rs]


def with_models(rs):
    """Each row's model for a review run (models.py: cached lists, refreshed when older than its TTL); never fails."""
    sys.path.insert(0, HERE)
    try:
        import models
    except Exception:  # noqa: BLE001 - models are optional in the report
        return rs
    for x in rs:
        if x["verdict"] not in RANK:  # not set up, logged out: no model to name
            continue
        try:
            c = models.tier_chain(x["target"], "balanced")  # what a review runs on (the commonest kind)
        except Exception:  # noqa: BLE001
            c = []
        x["model"] = c[0] if c else None
    return rs


def new_models():
    """Models an account first listed this week (models.py); never fails `budget`."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import models
        return models.fresh_news()
    except Exception:  # noqa: BLE001 - news is optional
        return {}


def main(argv=None, decide=None):
    """`delegate budget`. decide(now) -> delegate-cli's decision (explain): what a run would do with each account, printed
    under its row, so that a reading with room is never taken for an account a run can start on."""
    args = list(sys.argv[1:] if argv is None else argv)
    as_json, refresh, legend = "--json" in args, "--fresh" in args, "--legend" in args
    probe = "--probe-shared" in args  # also read the shared accounts: a real request on each
    args = [a for a in args if a not in ("--json", "--fresh", "--legend", "--probe-shared")] or ["personal", "work"]
    groups = []  # (title, targets)
    for a in args:
        if a in GROUPS:
            groups.append((f"{a} group", GROUPS[a]))
        elif a in TARGETS:
            groups.append((a, [a]))
        else:
            sys.exit(f"bad argument {a}: use --json, --fresh, --probe-shared, personal, work or one of {', '.join(TARGETS)}")
    groups = [(title, [t for t in here(ts) if t in args or not (t == "grok:personal" and unmade(t))])
              for title, ts in groups]  # Grok is optional: no home, no row unless named
    now = datetime.now(timezone.utc)
    targets = list(dict.fromkeys(t for _, ts in groups for t in ts))
    shared = [t for t in targets if TARGETS[t].shared] if probe else ()
    got = {x["target"]: x for x in with_models(fresh_rows(targets, now, shared) if refresh
                                                else rows(targets, now, probe_shared=shared))}
    news = new_models()  # after with_models, which refreshes lists past their TTL
    seen = {title: got for title, _ in groups}
    decision = {}
    if decide:
        try:
            decision = decide(now)
        except (Exception, SystemExit) as e:  # a bad DELEGATE_CONTENT, say: the readings stand on their own
            print(f"delegate: what a run would do is not shown: {type(e).__name__}", file=sys.stderr)
    routes = decision.get("accounts", {})
    if as_json:
        print(json.dumps({"now": now.isoformat(), "groups": {title: rows_json([seen[title][t] for t in order_of(ts, seen[title])])
                                                             for title, ts in groups}, "new_models": news,
                          "anchor": {"target": ANCHOR, "floor_pct": ANCHOR_FLOOR, "line": anchor_line(got, now)},
                          **({"delegate": decision} if decision else {})}, indent=1))
    else:
        # The legend is the same every time and stays in the caller's context: one line points to it.
        print(f"now {now:%Y-%m-%dT%H:%MZ}" + ("" if legend else "  (what the columns mean: delegate budget --legend)"))
        if legend:
            print(LEGEND)
        for title, ts in groups:
            print_rows(title, [seen[title][t] for t in order_of(ts, seen[title])], now, routes)
        for t in targets:
            for line in reset_lines(t, got[t], now):
                print(line)
        if (line := anchor_line(got, now)):
            print(line)
        if decision:
            print(decision["summary"])
        hot = [t for t in targets if got[t]["verdict"] == "surge" and routes.get(t, {"state": "ok"})["state"] == "ok"]
        if hot:
            print(f"SURGE on {', '.join(hot)}: its week lapses unless used hard. Send real work there now (reviews, "
                  "audits, research, side tasks you would do anyway): delegate picks it first.")
        for t, ms in news.items():
            print(f"new on {t} this week: {' '.join(ms)} (delegate tries the newest first; compare before relying on it)")
    sys.exit(1 if any(x["verdict"].startswith("error") for x in got.values()) else 0)


def reset_lines(target, row, now):
    """Lines saying what each declared usage reset of the account is worth now (resets.py); none when none declared."""
    try:
        import resets
        gone = [f"reset  {target} {n}" for n in resets.expired_notes(target, now)]
        if not resets.active(resets.load(), target, now) or not row["pools"]:
            return gone
        return gone + [f"reset  {target} {a['kind']} x{a['count']} (expires in {until(a['expires'], now)}): {a['action']}: {a['text']}"
                       for a in resets.advice(target, row["pools"], now)]
    except Exception:  # noqa: BLE001 - resets are optional in the report
        return []


def order_of(ts, got):
    return [t for t, *_ in order([(t, got[t]["verdict"], got[t]["r"], "") for t in ts])]


if __name__ == "__main__":
    main()
