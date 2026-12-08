#!/usr/bin/env python3
"""Where delegated work should go now: live usage per target, judged by the timing rules.

Usage: budget.py [--json] [--fresh] [--legend] [personal|work|<tool>:<account> ...]   (default: personal and work)
Prints each group's targets best first (`ok` > `metered` > `hold` > `blocked`, then pace ratio R), each followed by
its pools: percent LEFT, reset time (UTC) and time until reset. Readings are cached for 5 minutes (`--fresh` rereads).
Asks each CLI for its own usage and reads no credential file; a Claude reading is a one-word haiku run. A shared
account is read only when a run is about to use it. Starts any unstarted agy weekly clock with one tiny prompt.
"""
import json
import math
import re
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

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
    Target("codex:personal", "personal", "gpt"),
    Target("claude:personal", "personal", "claude"),
    Target("claude:personal2", "personal", "claude", shared=True, other=True),
    Target("codex:work", "work", "gpt"),
    Target("claude:work", "work", "claude"),
]}
GROUPS = {g: [t.id for t in TARGETS.values() if t.group == g] for g in ("personal", "work")}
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


def machine_profile():
    return "personal" if machine_facts().get("profile") == "personal" else "work"


def group_tiers(group):
    """The targets that may take a group's content, in tiers tried in order. Work content goes to the work accounts
    first and then to the user's own personal accounts (a personal machine has no work accounts), never another
    person's. machine.json's old work_delegation key is ignored."""
    if group == "work":
        return [GROUPS["work"], [t for t in GROUPS["personal"] if not TARGETS[t].other]]
    return [GROUPS[group]]


def group_targets(group):
    """Every target that may take a group's content here, preferred tier first."""
    return [t for tier in group_tiers(group) for t in tier]


def available(target):
    """Whether this machine may use the target: another person's accounts only on a personal machine."""
    return not TARGETS[target].other or machine_profile() == "personal"


def here(targets):
    return [t for t in targets if available(t)]
# A shared account may take a run only while its owner is idle and well inside a share of the week that grows as the
# week passes, so capacity they will not use is spent before it lapses and they always keep most of what is left.
SHARED_5H_MAX_USED = 20  # percent; above this the owner is probably working
SHARED_WEEK_BASE, SHARED_WEEK_SLOPE = 25, 50  # weekly cap = base + slope * elapsed fraction (25% -> 75%)
SHARED_PROBE_MAX_AGE = 120  # seconds: a shared run starts only on a reading this fresh
SHARED_MODEL = "sonnet"  # shared runs use Sonnet (delegate.sh), so its own weekly window counts too
METERED = ("no usage source", "no quota")  # billed per token to an org: no quota to read, but routable
KICK_MODEL = "gemini-4-hydrogen"  # fastest to answer of the Gemini 4 models (11 s vs 19-57 s, 2026-12-02); once agy
# no longer lists it, the kick uses the best model it does list (kick_model)
KICK_COOLDOWN = 15 * 60  # seconds; a kicked pool still reads 100% and looks unstarted for a while
# Surge: a week that only hard use of its remaining 5h windows can still spend ("use it or lose it"). Then every window
# may be used down to SURGE_KEEP_5H percent (left for the owner), and the account is picked first.
SURGE_KEEP_5H = 5  # percent of each 5h window kept back in surge
SURGE_START_5H = 20  # percent of the 5h window left that a run on another person's account needs to start in surge:
SURGE_SECOND_5H = 40  # a run spends ~10-15%, so it lands near SURGE_KEEP_5H; a second concurrent run needs this
SURGE_AT, SURGE_EXIT = 0.5, 0.25  # enter when the week left exceeds this share of what its remaining windows can spend
# at most; leave below the second (hysteresis: spending in a surge moves the week left toward the threshold)
SURGE_PRIOR = {"claude:personal2": 15.0}  # week percent one full 5h window spends, until learned (Claude Pro: ~15)
RATIO_MIN_5H, RATIO_MIN_WEEK = 60, 5  # percent of 5h and week use seen before a learned ratio replaces the prior
RATIO_BOUNDS = (2, 60)  # a ratio outside these is noise; no surge on it
SURGE_RESET_MARGIN = timedelta(minutes=15)  # no surge (and no read for one) this close to the week's reset
RATIO_HALVE_AT = 300  # the learned sums halve past this, so a plan change shows within a few windows
SURGE_READ_EVERY = 1800  # seconds: a shared account's reading older than this is renewed while a surge is possible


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


def pace(p, now):
    """R = L*W / (100*T): the burn rate that ends at zero at reset, over the steady rate."""
    p = fresh(p, now)
    t = max((p.reset - now).total_seconds(), 60)
    return p.left * p.window.total_seconds() / (100 * t)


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
    if d5 <= 0 or dw < 0:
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


def ratio_of(target, learned, pools=()):
    """Week percent one full short window spends: learned once enough use was seen, else the prior, else None."""
    pair = window_week(list(pools))
    if learned and pair and pair[0] and not same_length(learned, pair[0].window):
        learned = None  # sums of an earlier plan's window
    if learned and learned.get("d5", 0) >= RATIO_MIN_5H and learned.get("dw", 0) >= RATIO_MIN_WEEK:
        k = 100 * learned["dw"] / learned["d5"]
        return k if RATIO_BOUNDS[0] <= k <= RATIO_BOUNDS[1] else None
    return SURGE_PRIOR.get(target)


def surge(pools, now, k, was=None):
    """-> a reason when the week left can't be spent at normal pace (more than SURGE_AT of every remaining short
    window would be needed; SURGE_EXIT while this same week already surged: `was` is the reset of the week that last
    surged), else None. k: week percent per full short window (5h; Codex's 1d)."""
    pair = k and window_week(pools)
    if not pair or pair[1].reset is None or pair[1].reset - now < SURGE_RESET_MARGIN:  # a read after the reset
        return None  # too close to the reset: a run would spend the owner's next week
    p5, wk = pair[0] and fresh(pair[0], now), pair[1]
    was = bool(was) and abs(was - wk.reset.timestamp()) < 120
    if wk.left <= 0:
        return None
    t = (wk.reset - now).total_seconds()
    keep = (100 - SURGE_KEEP_5H) / 100
    size = p5.window if p5 else H5
    each, label = size.total_seconds(), f"{size.days}d" if size.days else "5h"
    if p5 and p5.reset is not None and not unstarted(p5, now):  # an open window: what is left of it, then fresh ones
        windows = max(p5.left - SURGE_KEEP_5H, 0) / 100 + keep * max(t - (p5.reset - now).total_seconds(), 0) / each
    else:
        windows = keep * t / each
    can = k * windows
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


def shared_assess(pools, now, surging=False):
    """(verdict, R, reason) for another person's account, from a reading that succeeded. Totals only: usage can't be
    attributed, so the caps hold whoever spent it. A missing 5h window means none is open (the owner is idle). In a
    surge each 5h window may be used down to SURGE_KEEP_5H percent and the weekly share is lifted."""
    # The account-wide windows, plus the weekly window of the one model shared runs use (`seven_day_sonnet`).
    pools = [fresh(p, now) for p in pools if p.model in (None, SHARED_MODEL)]
    weeks = [p for p in pools if not is_short(p, pools) and p.window > H5]
    if not any(p.model is None for p in weeks) or any(p.reset is None for p in weeks):
        return "blocked", None, "shared: no complete weekly reading"
    max5 = 100 - SURGE_START_5H if surging else SHARED_5H_MAX_USED
    for p in pools:
        if is_short(p, pools) and (p.reset is None or 100 - p.left > max5):
            when = f", rolls over in {until(p.reset, now)}" if p.reset else ""
            if surging:
                return "blocked", None, f"surge: {p.name} {p.left:.0f}% left, a run needs {SURGE_START_5H}%{when}"
            return "blocked", None, f"shared: owner active ({p.name} {100 - p.left:.0f}% used){when}"
    if surging:
        empty = [w for w in weeks if w.left <= 1]
        if empty:
            return "blocked", None, f"surge: {empty[0].name} spent, resets in {until(empty[0].reset, now)}"
        return "ok", pace(min(weeks, key=lambda w: w.left), now), ""
    def cap(w):  # each window against its own point in its own week
        return SHARED_WEEK_BASE + SHARED_WEEK_SLOPE * min(max(1 - (w.reset - now) / w.window, 0), 1)

    for w in weeks:
        if 100 - w.left > cap(w):
            return "blocked", None, f"shared: {w.name} {100 - w.left:.0f}% used > {cap(w):.0f}% share so far"
    w = max(weeks, key=lambda w: (100 - w.left) / cap(w))  # the closest to its cap
    return "ok", pace(w, now), f"shared: {w.name} {100 - w.left:.0f}% used of a {cap(w):.0f}% share so far"


RANK = {"surge": -1, "ok": 0, "metered": 1, "hold": 2, "stale": 2, "blocked": 3}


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


def kicks(tool, pools, now, shared=False):
    """agy weekly pools that delegate uses and whose first-use clock hasn't started. Never another person's: when
    their week starts is theirs."""
    return tool == "agy" and not shared and any(p.window > H5 and routed(tool, p) and unstarted(p, now) for p in pools)


# ---- collectors (one per CLI; return [Pool] or a status string) ----

# What of the caller's environment never reaches a probe or a child (delegate.sh strips the same): Claude Code's
# messaging socket, token and session ids; Anthropic, Codex/OpenAI and agy credentials and session markers that would
# switch the account a CLI uses; the user's SSH agent and GitHub tokens (children never push or comment).
STRIP = re.compile(r"^(CLAUDE|ANTHROPIC_|ANTIGRAVITY_|AGY_|OPENAI_|CODEX_|CLOUD_ML_REGION$|GOOGLE_APPLICATION_CREDENTIALS$"
                   r"|GOOGLE_CLOUD_PROJECT$|GOOGLE_CLOUD_QUOTA_PROJECT$|GEMINI_API_KEY$|GOOGLE_API_KEY$|SSH_AUTH_SOCK$"
                   r"|GH_TOKEN$|GITHUB_TOKEN$|GH_ENTERPRISE_TOKEN$|GITHUB_ENTERPRISE_TOKEN$|GITHUB_PERSONAL_ACCESS_TOKEN$"
                   r"|GITLAB_TOKEN$|GL_TOKEN$)")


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
    return env


def kill_group(proc):
    """The whole process group: the npm `codex` is a node wrapper whose child would keep the pipe open. A group that
    has already exited is gone: Linux says ESRCH, macOS says EPERM."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run(cmd, env=None, timeout=90, stop=None, cwd=None):
    """stdout and stderr together, up to the first line containing `stop` or until `timeout` seconds."""
    proc = subprocess.Popen(cmd, env=child_env(env), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, start_new_session=True)
    watchdog = threading.Timer(timeout, kill_group, [proc])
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
    return "".join(out)


def no_figures(out):
    return f"error: no usage figures ({' '.join(out.split())[:80] or 'empty reply'})"


CLAUDE_WINDOWS = {"five_hour": ("session 5h", H5), "seven_day": ("week", WEEK)}


def parse_claude_probe(out):
    """stream-json from a one-word headless run: its rate_limit_event carries every unified window
    (utilization 0-1, resetsAt epoch). Windows other than five_hour/seven_day limit one model."""
    windows, error = {}, ""
    for line in out.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("type") == "rate_limit_event":
            windows.update((msg.get("rate_limit_info") or {}).get("unifiedWindows") or {})
        elif msg.get("type") == "result" and msg.get("is_error"):
            error = str(msg.get("result") or msg.get("terminal_reason") or "is_error with no message")
    if "not logged in" in error.lower():
        return "logged out: start a session in that profile and run /login"
    if error:  # undocumented output: anything odd is an error, never a reading
        return f"error: {error[:80]}"
    pools = []
    for key, w in windows.items():
        u = w.get("utilization")
        if isinstance(u, bool) or not isinstance(u, (int, float)) or not math.isfinite(u) or not 0 <= u <= 1.5:
            return f"error: no valid utilization for {key}"
        name, window = CLAUDE_WINDOWS.get(key, (key.replace("seven_day_", "week "), WEEK))
        model = None if key in CLAUDE_WINDOWS else key.replace("seven_day_", "")
        reset = w.get("resetsAt") and datetime.fromtimestamp(w["resetsAt"], timezone.utc)
        left = 0.0 if w.get("status") == "rejected" else 100.0 * max(1 - float(u), 0)
        pools.append(Pool(name, left, window, reset, model))
    return pools or "error: no rate limits in claude reply"


CLAUDE_PROBE = ["claude", "-p", ".", "--model", "haiku", "--output-format", "stream-json", "--verbose", "--tools", "",
                "--system-prompt", "Reply ok", "--strict-mcp-config", "--disable-slash-commands",
                "--no-session-persistence"]


def claude(account, now):
    if account == "work":  # as delegate.sh launches it: the work launchers' settings, else the caller's Vertex project
        if not (os.path.isfile(f"{HOME}/.config/claude/work-env") or os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID")):
            return "not set up (no ~/.config/claude/work-env and no Vertex project in this session)"
        return "no quota: Vertex, billed per token (org model allow-list)"
    env = {"CLAUDE_CODE_USE_VERTEX": "0", "DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
           "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    # Always name the config dir: on macOS an unset CLAUDE_CONFIG_DIR is a separate Keychain login from an explicit
    # ~/.claude (the one cper uses), and it may be logged out.
    env["CLAUDE_CONFIG_DIR"] = f"{HOME}/.claude-per2" if account == "personal2" else f"{HOME}/.claude"
    if account == "personal2" and not os.path.isdir(env["CLAUDE_CONFIG_DIR"]):  # not enabled on this machine
        return "not set up (~/.claude-per2 missing)"
    # `/usage` in -p mode stopped printing limits in late 2026; a one-word haiku run (about $0.0004) returns them all.
    # It runs in an empty dir so no project instructions load.
    d = f"{HOME}/.cache/delegate/probe"
    os.makedirs(d, mode=0o700, exist_ok=True)
    return parse_claude_probe(run(CLAUDE_PROBE, env, cwd=d))


def parse_codex(reply):
    err = (reply.get("error") or {}).get("message", "")
    if "authentication required" in err.lower():  # no ChatGPT login: an API key, or no login at all (codex_login)
        return "no usage source: API-key auth, billed to the org budget"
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
                reset = w.get("resetsAt") and datetime.fromtimestamp(w["resetsAt"], timezone.utc)
                pools.append(Pool(f"{prefix}{label}", 100.0 - w["usedPercent"], timedelta(minutes=mins), reset, model))
    return pools or f"error: {err[:80] or 'no rate limits in codex reply'}"


def codex(account, now):
    home = {"work": ".codex", "personal": ".codex-personal", "personal2": ".codex-personal2"}[account]
    if not os.path.isdir(f"{HOME}/{home}"):
        return f"not set up (~/{home} missing)"
    proc = subprocess.Popen(["codex", "app-server"], env=child_env({"CODEX_HOME": f"{HOME}/{home}"}),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                            start_new_session=True)
    reply = {}
    watchdog = threading.Timer(30, kill_group, [proc])  # a wedged server must not stall every other target
    watchdog.start()
    try:
        hello = {"clientInfo": {"name": "delegate-budget", "version": "1"}}
        for msg in ({"id": 1, "method": "initialize", "params": hello}, {"method": "initialized"},
                    {"id": 2, "method": "account/rateLimits/read"}):
            proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:  # skip notifications until our reply
            msg = json.loads(line)
            if msg.get("id") == 2:
                reply = msg
                break
    finally:
        watchdog.cancel()
        kill_group(proc)
        proc.wait()
    got = parse_codex(reply)
    return codex_login(home) if isinstance(got, str) and got.startswith(METERED) else got


def codex_login(home):
    """No ChatGPT login: an API key bills the org (metered), no key means nothing can run. `codex login status` reads
    the local login only (it sends no request), so a revoked key still reads as metered until a run fails."""
    try:
        p = subprocess.run(["codex", "login", "status"], env=child_env({"CODEX_HOME": f"{HOME}/{home}"}),
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"error: codex login status: {type(e).__name__}"
    if p.returncode == 0 and "api key" in (p.stdout + p.stderr).lower():  # codex prints the status on stderr
        return "no usage source: API-key auth, billed to the org budget"
    return f"logged out: run `CODEX_HOME=~/{home} codex login` (no ChatGPT login or API key)"


AGY_DIRS = {"personal": ".gemini", "personal2": ".gemini-per2"}


def parse_agy(out, account="personal"):
    if "Authentication required" in out:
        # personal2's login must stay in its own dir, off the shared keyring
        env = "DBUS_SESSION_BUS_ADDRESS=unix:path=/dev/null " if account == "personal2" else ""
        return f"logged out: run `{env}agy --gemini_dir=$HOME/{AGY_DIRS.get(account, '.gemini')}` once to log in"
    pools = []
    for line in out.splitlines():  # "<pool>\t<limit name>\t<N>%\t<ISO time>" with percent remaining
        f = line.split("\t")
        if len(f) == 4 and f[2].endswith("%"):
            group = {"Gemini Models": "Gemini", "Claude and GPT models": "Claude/GPT"}.get(f[0], f[0])
            five = "Five Hour" in f[1]
            label = "5h" if five else "week" if "Weekly" in f[1] else f[1]
            pools.append(Pool(f"{group} {label}", float(f[2].rstrip("%")), H5 if five else WEEK,
                              datetime.fromisoformat(f[3].replace("Z", "+00:00"))))
    return pools or no_figures(out)


def agy(account, now):
    if account not in AGY_DIRS or not os.path.isdir(f"{HOME}/{AGY_DIRS[account]}"):
        return "not set up (no agy login for this account)"
    # A logged-out agy prints a login URL and waits 60 s for it, so stop reading there; a good reply takes ~2 s.
    out = run(["agy", "--prompt=/usage", f"--gemini_dir={HOME}/{AGY_DIRS[account]}", "--mode=plan"], agy_env(account),
              timeout=20, stop="Authentication required")
    return parse_agy(out, account)


def kick_model():
    """KICK_MODEL while agy lists it, else the best Gemini model it does list (models.py), so a retired model never
    leaves the weekly clocks unstarted again."""
    try:
        sys.path.insert(0, HERE)
        import models
        listed = models.listed("agy", "personal", datetime.now().timestamp()) or []
        if listed and KICK_MODEL not in listed:  # the raw list: candidates() always keeps the pinned fallback
            return models.candidates("agy:personal")[0]
    except Exception:  # noqa: BLE001 - the pinned model is the fallback
        pass
    return KICK_MODEL


def kick(account):
    """Start an agy first-use clock: one tiny prompt, detached, in its own dir so it reads nothing of yours.
    False if this account was kicked within KICK_COOLDOWN (the prompt file's mtime is the stamp)."""
    d = f"{HOME}/.cache/delegate/kick-{account}"
    os.makedirs(d, mode=0o700, exist_ok=True)
    prompt = f"{d}/prompt.md"
    if os.path.exists(prompt) and datetime.now().timestamp() - os.path.getmtime(prompt) < KICK_COOLDOWN:
        return False
    with open(prompt, "w") as f:
        f.write("Reply with exactly: ok\n")
    env = child_env({"DELEGATE_MODEL": kick_model(), "DELEGATE_EFFORT": "low", "DELEGATE_TIMEOUT": "300"})
    subprocess.Popen(["bash", f"{HERE}/delegate.sh", f"agy:{account}", prompt, f"{d}/out.md"], cwd=d,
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
CACHE_TTL = 300


def cache_path():
    return f"{HOME}/.cache/delegate/readings.json"


def to_json(pools):
    if isinstance(pools, str):
        return pools
    return [{"name": p.name, "left": p.left, "window": p.window.total_seconds(),
             "reset": p.reset and p.reset.timestamp(), "model": p.model} for p in pools]


def from_json(v):
    if isinstance(v, str):
        return v
    return [Pool(p["name"], p["left"], timedelta(seconds=p["window"]),
                 None if p["reset"] is None else datetime.fromtimestamp(p["reset"], timezone.utc), p["model"])
            for p in v]


def load_cache():
    try:
        with open(cache_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cache(cache):
    path = cache_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, path)


UNUSABLE_HOLD = 6 * 3600  # seconds a run-found sign-in failure outlasts readings: local checks can't see a revoked key
LOCAL = {"claude:work"}  # read from this session's own settings each time, never from another session's reading


def mark_unusable(target, why, now):
    """A run found the target unable to sign in: record that as its reading and keep it for UNUSABLE_HOLD, past normal
    refreshes (whose local checks, like `codex login status`, would call a revoked key fine again); `budget --fresh`
    clears it."""
    cache = load_cache()
    ratio = (cache.get(target) or {}).get("ratio")
    cache[target] = {"at": now.timestamp(), "pools": why, "hold_until": now.timestamp() + UNUSABLE_HOLD,
                     **({"ratio": ratio} if ratio else {})}
    save_cache(cache)


def collect(target, now):
    """-> [Pool] or a status string."""
    t = TARGETS[target]
    try:
        return {"claude": claude, "codex": codex, "agy": agy}[t.tool](t.account, now)
    except Exception as e:  # one broken CLI must not hide the others
        return f"error: {type(e).__name__}: {str(e)[:80]}"


def judge(target, pools, now, own=None, learned=None):
    """-> (verdict, R, reason). `own`: the claude target the caller itself spends (its subagents too). `learned`: the
    target's window/week sums (learn_ratio) and whether its last reading surged ("on"), for the surge test. "surge" is "ok" with a week that lapses unless used
    hard: picked first, each 5h window down to SURGE_KEEP_5H."""
    t = TARGETS[target]
    if isinstance(pools, str):
        return ("metered", None, pools) if pools.startswith(METERED) else (pools, None, "")
    mine = [p for p in pools if routed(t.tool, p, t.family)]
    if not mine and t.tool == "agy" and t.family != "gemini":  # judged only by those pools: none read, no run
        return "no Claude/GPT pool reported", None, ""
    hot = None if target == own or t.other and not t.shared else surge(mine, now, ratio_of(target, learned, mine),
                                                                       (learned or {}).get("on"))  # own: the Agent tool's
    if t.shared or t.other:  # another person's account: owner first, whatever the tool
        verdict, r, why = shared_assess(pools if t.tool == "claude" else mine, now, surging=bool(hot))
        if verdict == "ok" and target == own:  # the caller runs on the shared account: stricter rule wins
            verdict, r, why2 = assess(mine, now, orchestrator=True)
            why = why2 if verdict != "ok" else why
        return ("surge", r, hot) if hot and verdict == "ok" else (verdict, r, why)
    verdict, r, why = assess(mine, now, orchestrator=target == own, floor=SURGE_KEEP_5H if hot else None,
                             surging=bool(hot))
    return ("surge", r, hot) if hot and verdict == "ok" else (verdict, r, why)


LOGIN_PROBLEMS = ("logged out", "not set up")  # a read can't fix these: only a login can


def renew_due(target, c, now):
    """Whether `budget` should read another person's account again to notice a surge: from an old reading whose week
    could surge by now (the week left only falls, so a reading that can't surge at this moment rules it out), never
    while held. Without anything to judge from (never read, or a read that failed before any succeeded) it is read
    once, then no sooner than UNUSABLE_HOLD: otherwise a machine whose work never reads it would not see a surge."""
    if not available(target) or target == caller()[1] or unmade(target):
        return False
    if not c:
        return True
    age = now.timestamp() - c.get("at", 0)
    got = c.get("pools")
    if isinstance(got, str):  # failed: with no reading of the running week to go by, back off further
        last = c.get("last")
        blind = not last or any(p.window == WEEK and p.reset and p.reset <= now for p in from_json(last))
        if got.startswith(LOGIN_PROBLEMS) or blind and (age <= UNUSABLE_HOLD or c.get("hold_until", 0) > now.timestamp()):
            return False
        if not last:
            return True
    return age > SURGE_READ_EVERY and surge_possible(target, c, now)


def running_week(pools, now):
    """A lapsed Claude reading as the week now running: the weekly reset keeps its day and hour, so that week ends
    whole weeks later. Counted as full, its use unknown: only ever a reason to read, which then decides."""
    wk = next((p for p in pools if p.model is None and p.window == WEEK and p.reset), None)
    if not wk or wk.reset > now:
        return pools
    return [Pool(wk.name, 100.0, WEEK, wk.reset + ((now - wk.reset) // WEEK + 1) * WEEK)]


def surge_possible(target, c, now, second=False):
    """Whether a fresh read of another person's account could say surge, judged from its cached reading `c` without
    a request: the week left and an open window's left only fall, so a reading that can't surge (or can't start a
    run in a surge) at this moment rules it out; so does a hold, another machine, or the caller's own."""
    if not c or c.get("hold_until", 0) > now.timestamp():
        return False
    if not available(target) or target == caller()[1]:
        return False
    # after a failed read, its last good pools: a passed reset reads as full (fresh), and the next read decides
    got = c.get("pools") if isinstance(c.get("pools"), list) else c.get("last")
    if not isinstance(got, list):
        return False
    pools = from_json(got)
    if TARGETS[target].tool == "claude":
        pools = running_week(pools, now)
    if second and any(p.left < SURGE_SECOND_5H for p in (fresh(p, now) for p in pools)
                      if is_short(p, pools) and p.model is None and p.reset is not None):
        return False  # a second run at once needs SURGE_SECOND_5H of the 5h window
    return judge(target, pools, now, None, c.get("ratio"))[0] == "surge"


def unmade(t):
    """claude:personal2 is optional: with no home here it is not enabled on this machine, and is never read."""
    return t == "claude:personal2" and not os.path.isdir(f"{HOME}/.claude-per2")


def readings(targets, now, refresh=False, probe_shared=(), renew_shared=False):
    """{target: (pools or status, age in seconds)}. Cached readings younger than CACHE_TTL are reused unless
    `refresh`. A shared account is never read here unless named in `probe_shared` (each read is a real request on
    the owner's account); otherwise its last reading is returned with its age, or a status saying it is unread."""
    cache, stamp = load_cache(), now.timestamp()
    want = []
    for t in targets:
        c = cache.get(t)
        if unmade(t):  # a local check, no request
            continue
        if TARGETS[t].shared:  # renew_shared: an old reading is renewed while a surge is possible (one haiku probe)
            if t in probe_shared or renew_shared and renew_due(t, c, now):
                want.append(t)
        elif refresh or not c or (c.get("hold_until", 0) <= stamp and (t in LOCAL or stamp - c["at"] > CACHE_TTL)):
            want.append(t)
    if want:
        with ThreadPoolExecutor(len(want)) as ex:
            for t, got in zip(want, ex.map(lambda t: collect(t, now), want)):
                old, learned = cache.get(t) or {}, dict((cache.get(t) or {}).get("ratio") or {})
                if not isinstance(got, str):
                    def mine(ps, x=TARGETS[t]):
                        return [p for p in ps if routed(x.tool, p, x.family)]
                    if isinstance(old.get("pools"), list):
                        learned = learn_ratio(mine(from_json(old["pools"])), mine(got), learned, old.get("at"))
                    pair = window_week(mine(got))
                    hot = surge(mine(got), now, ratio_of(t, learned, mine(got)), learned.get("on"))
                    learned["on"] = pair[1].reset.timestamp() if hot else None
                # A failed read (a 5h limit, say) keeps the last good pools: without them a shared account's next
                # surge read would never be judged possible, and its error would stand for good
                last = old.get("pools") if isinstance(old.get("pools"), list) else old.get("last")
                keep = isinstance(got, str) and not got.startswith(LOGIN_PROBLEMS) and last
                cache[t] = {"at": stamp, "pools": to_json(got), **({"ratio": learned} if learned else {}),
                            **({"last": last} if keep else {})}
        save_cache(cache)
        for t in want:
            got = from_json(cache[t]["pools"])
            if not isinstance(got, str) and TARGETS[t].family == "gemini" and kicks(TARGETS[t].tool, got, now,
                                                                                 TARGETS[t].other):
                kick(TARGETS[t].account)
    out = {}
    for t in targets:
        c = cache.get(t)
        if unmade(t):
            out[t] = ("not set up (~/.claude-per2 missing)", None)
        elif c is None:
            out[t] = ("unread: a shared account is read only when a run is about to use it", None)
        else:
            out[t] = (from_json(c["pools"]), stamp - c["at"])
    return out


def rows(targets, now, refresh=False, probe_shared=(), renew_shared=False):
    """[{target, verdict, r, why, pools, age}] best first."""
    _, own = caller()
    got = readings(targets, now, refresh, probe_shared, renew_shared)
    learned = load_cache()
    res = []
    for t in targets:
        pools, age = got[t]
        verdict, r, why = judge(t, pools, now, own, (learned.get(t) or {}).get("ratio"))
        if TARGETS[t].shared and age is not None and age > SHARED_PROBE_MAX_AGE and verdict == "ok":
            verdict = "stale"  # display only; a run re-reads it first
        res.append({"target": t, "verdict": verdict, "r": r, "why": why, "age": age,
                    "pools": [] if isinstance(pools, str) else pools, "own": t == own})
    ordered = order([(x["target"], x["verdict"], x["r"], x["why"]) for x in res])
    by = {x["target"]: x for x in res}
    return [by[t] for t, *_ in ordered]



LEGEND = f"""\
Each row: verdict, account, pace, then the pool that decides it (or why it can't be read), [model family,
first-choice model, notes].
  surge    its week lapses unless used hard (more than half of each remaining short window, 5h or Codex's 1d):
           picked first, each window used down to {SURGE_KEEP_5H}% left; another person's account then also takes work.
  ok       has room: delegate picks it.
  hold     behind pace (pace below {HOLD_BELOW}; {HOLD_BELOW_ORCH} for this session's own account), or a short window
           near its floor: at most one run per call.
  blocked  a pool is empty, or a short window is at its floor ({FLOOR_5H}% left; {FLOOR_5H_ORCH}% for this session's own
           account): not used until the reset shown. "Near" the floor is within twice it.
  metered  billed per token, no quota to read; work accounts take at most 2 runs per call.
  stale    another person's shared account, read too long ago: read afresh right before a run would use it.
  -        not usable here, or not read yet; the reason follows (not set up, logged out, unread, an error).
  pace     how fast the account may spend: 1.00 uses what is left exactly by its reset, above 1 there is spare that
           lapses unused at the reset, below 1 spending now would run out early. "-": no quota to pace.
  Indented lines: each pool, the percent of it still left, and when it resets (and how long until then);
  "unstarted": its window starts with the next use; "(model only)": a limit on one model, not the account."""


def print_rows(title, rs, now):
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
        for p in sorted([p for p in x["pools"] if routed(t.tool, p, t.family) or p.model],
                        key=lambda p: p.reset or now + timedelta(days=999)):
            when = f"{p.reset:%Y-%m-%dT%H:%MZ}  {until(p.reset, now)}" if p.reset else "unknown"
            tag = " (model only)" if p.model else " unstarted" if unstarted(p, now) else ""
            print(f"            {p.name:<22} {p.left:>3.0f}% left  resets {when}{tag}")


def rows_json(rs):
    return [{**{k: v for k, v in x.items() if k != "pools"}, "family": TARGETS[x["target"]].family,
             "shared": TARGETS[x["target"]].shared, "owner": "other" if TARGETS[x["target"]].other else "user",
             "pools": to_json(x["pools"])} for x in rs]


def with_models(rs):
    """Each row's first-choice model (models.py: cached lists, refreshed when older than its TTL); never fails."""
    sys.path.insert(0, HERE)
    try:
        import models
    except Exception:  # noqa: BLE001 - models are optional in the report
        return rs
    for x in rs:
        if x["verdict"] not in RANK:  # not set up, logged out: no model to name
            continue
        try:
            c = models.candidates(x["target"])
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


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    as_json, refresh, legend = "--json" in args, "--fresh" in args, "--legend" in args
    args = [a for a in args if a not in ("--json", "--fresh", "--legend")] or ["personal", "work"]
    groups = []  # (title, targets)
    for a in args:
        if a in GROUPS:
            groups.append((f"{a} group", GROUPS[a]))
        elif a in TARGETS:
            groups.append((a, [a]))
        else:
            sys.exit(f"bad argument {a}: use --json, --fresh, personal, work or one of {', '.join(TARGETS)}")
    away = [t for _, ts in groups for t in ts if not available(t)]
    groups = [(title, here(ts)) for title, ts in groups]
    now = datetime.now(timezone.utc)
    targets = list(dict.fromkeys(t for _, ts in groups for t in ts))
    got = {x["target"]: x for x in with_models(rows(targets, now, refresh, renew_shared=True))}
    news = new_models()  # after with_models, which refreshes lists past their TTL
    if as_json:
        print(json.dumps({"now": now.isoformat(), "groups": {title: rows_json([got[t] for t in order_of(ts, got)])
                                                             for title, ts in groups}, "new_models": news}, indent=1))
    else:
        # The legend is the same every time and stays in the caller's context: one line points to it.
        print(f"now {now:%Y-%m-%dT%H:%MZ}" + ("" if legend else "  (what the columns mean: delegate budget --legend)"))
        if legend:
            print(LEGEND)
        for title, ts in groups:
            print_rows(title, [got[t] for t in order_of(ts, got)], now)
        hot = [t for t in targets if got[t]["verdict"] == "surge"]
        if hot:
            print(f"SURGE on {', '.join(hot)}: its week lapses unless used hard. Send real work there now (reviews, "
                  "audits, research, side tasks you would do anyway): delegate picks it first. "
                  + ("Work content may go to another person's account only while it surges. " if any(
                      TARGETS[t].other for t in hot) else ""))
        for t, ms in news.items():
            print(f"new on {t} this week: {' '.join(ms)} (delegate tries the newest first; compare before relying on it)")
        if away:
            print(f"not on this work machine (another person's accounts, personal machines only): "
                  f"{', '.join(dict.fromkeys(away))}")
    sys.exit(1 if any(x["verdict"].startswith("error") for x in got.values()) else 0)


def order_of(ts, got):
    return [t for t, *_ in order([(t, got[t]["verdict"], got[t]["r"], "") for t in ts])]


if __name__ == "__main__":
    main()
