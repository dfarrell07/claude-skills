"""Presentation of `delegate tokens`: each window's use against its even-spend target, in plain words.

The goal is to USE the quota, so each window is drawn by its distance from the even-spend target, in points of quota:
near it is good, ahead of it is neutral (running an account down early is often the plan; at most a note says when it
would empty) and only behind it, with quota left to lapse, calls for action. The target is
budget.py's own line (total_line of week_x) and its PLAN_BAND; nothing here changes a pacing number, it only draws them.
`--verbose` keeps the long listing and `--json` is unchanged.
"""
import os
import shutil
import textwrap
from datetime import timedelta

BAR = 14
RED, GREEN, YELLOW, DIM, BOLD, CYAN = "31", "32", "33", "2", "1", "36"
GOOD = ("ok", "spare", "surge")
RUNOUT_MARGIN = 0.2  # empty at least this share of the window before the reset to be worth a note
MIN_ELAPSED = 0.05  # share of a window that must have passed before an empty-by projection means anything


def want_color(stream, env=None):
    """Color only on a TTY, and never with NO_COLOR set (any value, per no-color.org) or TERM=dumb."""
    env = os.environ if env is None else env
    return bool(stream.isatty() and not env.get("NO_COLOR") and env.get("TERM") != "dumb")


def width_of(stream, default=100):
    try:
        return max(40, min(shutil.get_terminal_size((default, 24)).columns, default)) if stream.isatty() else default
    except (OSError, ValueError):
        return default


def local_reset(t, now):
    """Plain local time, always with the time of day: 'today 16:47', 'Tue 09:00' within the coming week, 'Jan 12 09:00' beyond."""
    t, now = t.astimezone(), now.astimezone()
    if t.date() == now.date():
        return f"today {t:%H:%M}"
    if (t.date() - now.date()).days < 7:
        return f"{t:%a %H:%M}"
    return f"{t:%b} {t.day} {t:%H:%M}"


def span(td):
    s = int(td.total_seconds())
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d{h}h" if d else f"{h}h{m:02d}m" if h else f"{m}m"


def window_name(p, b):
    w = p.window
    if w <= b.H5:
        base = "5-hour" if w == b.H5 else f"{round(w.total_seconds() / 3600)}-hour"
    elif w == b.DAY:
        base = "1-day"
    elif w == b.WEEK:
        base = "week"
    else:
        base = f"{round(w.total_seconds() / 86400)}-day"
    return f"{base} ({p.model})" if p.model else base


def bar(used, target, n=BAR):
    """'=' for the share used, '|' where the target is, '-' for the rest, n cells inside brackets."""
    u = round(min(max(used, 0), 100) / 100 * n)
    t = min(round(min(max(target, 0), 100) / 100 * n), n - 1)
    cells = ["=" if i < u else "-" for i in range(n)]
    cells[t] = "|"
    return "".join(cells)


def spend_blocked(p, pools, now, b):
    """True when `p`'s quota cannot be spent before it resets: a short window of the same scope (a Codex 1d beside its
    week) is at its floor and refills only after `p` resets, so no run can draw on `p` first. What is left of `p`
    then lapses whatever delegate routes: capacity the plan cannot spend, not a routing miss."""
    p = b.fresh(p, now)
    if p.reset is None:
        return False
    group = lambda x: x.name.split(" ")[0] if x.name.startswith(("Gemini ", "Claude/GPT ")) else ""  # agy's families
    for q in pools:
        q = b.fresh(q, now)
        if p.model is None and q.model is None and group(q) != group(p):
            continue  # another family's pool (agy draws on each separately)
        if (q.model in (None, p.model) and q.window < p.window and q.reset is not None and b.is_short(q, pools)
                and q.left <= min(b.FLOOR_5H, b.SURGE_KEEP_5H, b.SHARED_LAPSE_KEEP_5H)  # the lowest floor any policy uses
                and q.reset >= p.reset):
            return True
    return False


FAR_BEHIND = 25  # points under the target on a long window: the loudest thing on the page


def judge(p, now, b, short, blocked=False):
    """-> dict for one window: name, used, target, state and what lapses.
    State: on (near the target: good), under (behind it: quota will lapse, act), idle (a short window with room:
    nothing that matters lapses), ahead (spent faster than the target: neutral; `out_at` says when it would empty if
    that is well before the reset), empty (spent; waiting for the reset), fresh (not started), unknown (no reset
    time), capped (behind, but a short window is at its floor past the reset, so it cannot be spent). `delta` is used
    minus target, in points. `blocked`: spend_blocked()."""
    p = b.fresh(p, now)
    used = 100 - p.left
    out = {"name": window_name(p, b), "pool": p, "used": used, "target": None, "state": "unknown"}
    if p.reset is None:
        return out
    x = b.week_x(p, now)
    out.update(target=b.total_line(x), state="on")
    out["delta"] = round(used) - round(out["target"])  # as the row prints them
    if b.unstarted(p, now):
        out["state"] = "fresh"
    elif used >= 99:
        out["state"] = "empty"
    elif used > out["target"] + b.PLAN_BAND:
        out["state"] = "ahead"
        if x >= MIN_ELAPSED and used > 0 and not short:  # a short window refills: nothing to note
            gone = timedelta(seconds=(100 - used) / used * x * p.window.total_seconds())
            if now + gone < p.reset - RUNOUT_MARGIN * p.window:  # a near miss is only a fast pace
                out["out_at"] = now + gone
    elif used < out["target"] - b.PLAN_BAND:
        out["state"] = "idle" if short else "capped" if blocked else "under"
        days = max((p.reset - now).total_seconds() / 86400, 1)
        out["lapse"], out["per_day"] = round(p.left), round(p.left / days)
        out["far"] = out["state"] == "under" and p.model is None and out["delta"] <= -FAR_BEHIND  # not a capped or per-model limit
    return out


STATUS = {  # state -> (word, color) for states with no distance to show
    "on": ("on target", GREEN), "capped": ("capped", DIM), "empty": ("used up", CYAN), "fresh": ("not started", DIM), "unknown": ("?", DIM)}


def status_of(j):
    """-> (word, color): the distance from the target in points of quota, ahead or behind. Only behind a long window,
    where quota will lapse, is drawn to be noticed."""
    d = j.get("delta") or 0
    if j["state"] == "ahead":
        return f"{min(d, 99):+.0f} ahead", CYAN
    if j["state"] in ("under", "idle"):
        if j.get("far"):
            return f"{min(-d, 99):.0f} behind", RED + ";" + BOLD
        return f"{min(-d, 99):.0f} behind", (YELLOW + ";" + BOLD) if j["state"] == "under" else DIM
    return STATUS[j["state"]]


def judge_account(x, b, now):
    """The account's windows, shortest first, each judged; a window is short beside a longer one of its scope."""
    pools = x["pools"]
    return [judge(p, now, b, b.is_short(p, [q for q in pools if q.model == p.model] or pools),
                  spend_blocked(p, pools, now, b))
            for p in sorted(pools, key=lambda p: (p.window, p.model or ""))]


def busy(verdict):
    """A probe killed by its timeout (a loaded machine): not a fault of the account, so no action to take."""
    return verdict.startswith("error") and ("did not answer in time" in verdict or "TimeoutExpired" in verdict)


NO_5H_TIERS = {"max_20x"}  # Claude plans (`claude auth status` planTier) that have no 5-hour limit: only a weekly one
PLAN_NAMES = {"max_20x": "Max 20x", "max_5x": "Max 5x", "pro": "Pro"}


def plan_tiers(targets, path, run_status=None, now=None, max_age=7 * 86400, retry=3600):
    """{target: planTier} for Claude accounts, from a small cache file; a missing or week-old entry is read once with
    `run_status(target)` (a slow `claude auth status`) and saved. A failed read is saved too, and not retried for
    `retry` seconds, so a busy machine is not asked every run. Anything unreadable is left out: the view then says
    nothing about the plan rather than guessing."""
    import json, os, time
    now = now or time.time()
    try:
        with open(path) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    out, changed = {}, False
    for t in targets:
        c = cache.get(t)
        at = c.get("at") if isinstance(c, dict) else None
        at = at if isinstance(at, (int, float)) and not isinstance(at, bool) else 0
        tier = c.get("tier") if isinstance(c, dict) else None
        fresh = now - at < (max_age if isinstance(tier, str) else retry)
        if not fresh and run_status:
            tier = run_status(t)
            cache[t] = {"tier": tier if isinstance(tier, str) else None, "at": now}
            changed = True
        if isinstance(tier, str):
            out[t] = tier
    if changed:
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            tmp = f"{path}.{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump(cache, f)
            os.replace(tmp, path)
        except OSError:
            pass
    return out


def unused(x, judged, b):
    """A usable account whose long windows have all never been started: nothing is being spent on it at all."""
    long_ = [j for j in judged[x["target"]] if j["pool"].window > b.H5]
    return x["verdict"] in GOOD and bool(long_) and all(j["state"] == "fresh" for j in long_)


def attention(accounts, unauth, judged, now, usable=GOOD, b=None):
    """(target, text) that need action: a login, a failed reading, quota that will lapse."""
    out = [(x["target"], f"needs a login: {x['verdict']}") for x in unauth]
    for x in accounts:
        if x["verdict"].startswith("error") and not busy(x["verdict"]):
            out.append((x["target"], f"the usage reading failed: {x['verdict']}"))
        if b is not None and unused(x, judged, b):
            out.append((x["target"], "nothing used at all: its quota is not being spent, so all of it will lapse "
                        "unless work is sent to it  << FAR BEHIND"))
        for j in judged[x["target"]]:
            p = j["pool"]
            if j["state"] == "under":
                soon = p.reset - now < timedelta(days=1)
                held = f"; delegate is not using it now ({x['why']})" if x["verdict"] == "blocked" and x.get("why") else ""
                out.append((x["target"], f"{j['name']}: {j['lapse']}% of the quota will lapse at "
                            f"{local_reset(p.reset, now)} unless used"
                            + (f" (in {span(p.reset - now)})" if soon else f" (about {j['per_day']}% a day to catch up)") + held
                            + ("  << FAR BEHIND" if j.get("far") else "")))
    return sorted(out, key=lambda a: "FAR BEHIND" not in a[1])  # the worst first


def render(accounts, unauth, now, profile, caller, b, color=False, width=100, expected=None, banked=None, plans=None):
    """-> the text of the default `delegate tokens` view. banked: {target: [text, ...]} of declared resets."""
    banked = banked or {}
    plans = plans or {}

    def paint(text, code):
        return f"\033[{code}m{text}\033[0m" if color and code else text

    full = width >= 92
    judged = {x["target"]: judge_account(x, b, now) for x in accounts}
    usable = sum(x["verdict"] in ("ok", "spare", "surge", "hold", "metered", "stale") for x in accounts)
    total = expected if expected is not None else len(accounts) + len(unauth)
    local = now.astimezone()
    lines = [paint(ln, BOLD) for ln in textwrap.wrap(
        f"Token use against an even-spend target - {profile} machine, {local:%a %d %b %H:%M %Z}", width)]
    lines += [paint(ln, DIM) for ln in textwrap.wrap(
        "Goal: use the quota so none lapses unused. Each line is one window: how much of its quota is used, and where "
        "an even spend would be by now (the target). What matters is the distance: behind it quota lapses, ahead of "
        "it is fine.", width)]
    if full:
        lines.append(paint("  Bar:  = used so far    | even-spend point for now ('target')    - not used yet", DIM))
    warn = attention(accounts, unauth, judged, now, b=b)
    if warn:
        lines += ["", paint("NEEDS ACTION", RED + ";" + BOLD)]
        for target, why in warn:
            wrapped = textwrap.wrap(f"{target}: {why}", width - 4)
            code = RED + ";" + BOLD if "FAR BEHIND" in why else YELLOW
            lines += [paint(("  ! " if i == 0 else "    ") + ln, code) for i, ln in enumerate(wrapped)]
    lines.append("")
    nw = max([len(j["name"]) for js in judged.values() for j in js] + [6])
    for x in accounts:
        verdict, why = x["verdict"], x.get("why") or ""
        state = {"ok": "usable", "spare": "usable", "surge": "usable (use it or lose it)",
                 "metered": "usable, billed per token", "hold": "on hold", "stale": "usable (reading is old)",
                 "blocked": "not used now", "reserved": "held in reserve"}.get(verdict, verdict)
        mark = " (this session)" if x["target"] == caller else ""
        if busy(verdict):
            state, why = "not read this time", "timed out (machine busy); run again"
        head = f"{x['target']}{mark}  {state}" + (f": {why}" if why and verdict not in GOOD else "")
        idle_all = unused(x, judged, b)
        far = idle_all or any(j.get("far") for j in judged[x["target"]])
        lines.append(paint(head[:width], RED + ";" + BOLD if far else BOLD if verdict in GOOD else DIM))
        tier = plans.get(x["target"])
        if b.TARGETS[x["target"]].tool == "claude" and x["pools"] and not any(
                p.window <= b.H5 for p in x["pools"] if p.model is None):
            if tier in NO_5H_TIERS:
                lines.append(paint(f"    5-hour  none: the {PLAN_NAMES.get(tier, tier)} plan has no 5-hour limit"[:width], DIM))
            else:
                lines.append(paint("    5-hour  not reported now (none open); starts with the next use"[:width], DIM))
        if not judged[x["target"]]:
            lines.append(paint("    no usage windows reported" if not busy(verdict) else "    (no figures this time)", DIM))
        for j in judged[x["target"]]:
            p = j["pool"]
            word, col = status_of(j)
            if j["state"] == "fresh":  # the clock starts at the first use: there is no even-spend point yet
                j = {**j, "target": None}
            reset = f"resets {local_reset(p.reset, now)} (in {span(p.reset - now)})" if p.reset else "reset unknown"
            nums = f"{'used %.0f%%' % j['used']:<12}" + (f"{'target %.0f%%' % j['target']:<12}" if j["target"] is not None else " " * 12)
            drawing = (bar(j["used"], j["target"]) + "  ") if full and j["target"] is not None else " " * (BAR + 2) if full else ""
            plain = f"    {j['name']:<{nw}}  {drawing}{nums}"
            if j.get("far") or (idle_all and p.window > b.H5):  # the whole row, so it cannot be missed
                lines.append(paint((plain + f"{word:<13}{reset}")[:width], RED + ";" + BOLD))
            elif len(plain) + 13 + len(reset) > width:
                lines.append((plain + f"{word:<13}{reset}")[:width])
            else:
                lines.append(plain + paint(f"{word:<13}", col) + reset)
        for j in judged[x["target"]]:  # ahead and empty well before the reset: said once, as information
            if j.get("out_at"):
                lines.append(paint(f"    {j['name']}: at this pace it empties about {local_reset(j['out_at'], now)}, "
                                   f"before the {local_reset(j['pool'].reset, now)} reset"[:width], CYAN))
        lines += [paint(f"    banked reset: {t}"[:width], DIM) for t in banked.get(x["target"], [])]
    lines += [""] + [paint(ln, BOLD) for ln in textwrap.wrap(f"Usable now: {usable} of {total} accounts on this machine.", width)]
    key = {"on": "on target = within a few points of the target: good",
           "under": f"N behind = N points under the target; the quota left will lapse unless used (red: {FAR_BEHIND}+ behind)",
           "ahead": "+N ahead = N points over the target: fine, an account may run down early",
           "idle": "N behind on a short window = room that refills; nothing lapses",
           "capped": "capped = behind the target, but a short window is at its floor past the reset: it cannot be used",
           "empty": "used up = empty until the reset",
           "fresh": "not started = the window opens at its first use, so no target yet"}
    seen = {j["state"] for js in judged.values() for j in js}
    lines += [paint(ln, DIM) for ln in textwrap.wrap("  ".join(v + "." for k, v in key.items() if k in seen), width)]
    return "\n".join(lines)
