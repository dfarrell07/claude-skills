"""Presentation of `delegate tokens`: one compact row per account, a warning block, no pacing math of its own.

Everything shown comes from budget.py (pools, plan, verdicts); this module only lays it out. `delegate tokens
--verbose` keeps the long per-window listing; `--json` is unchanged.
"""
import os
import re
import shutil
import textwrap

BAR = 6
NEAR = 15  # percent left at or below which an account is called near its limit
GOOD = ("ok", "spare", "surge")
RED, GREEN, YELLOW, DIM, BOLD = "31", "32", "33", "2", "1"


def want_color(stream, env=None):
    """Color only on a TTY, and never with NO_COLOR set (any value, per no-color.org) or TERM=dumb."""
    env = os.environ if env is None else env
    return bool(stream.isatty() and not env.get("NO_COLOR") and env.get("TERM") != "dumb")


def width_of(stream, default=100):
    try:
        return max(40, min(shutil.get_terminal_size((default, 24)).columns, default)) if stream.isatty() else default
    except (OSError, ValueError):
        return default


def bar(used, n=BAR):
    filled = round(min(max(used, 0), 100) / 100 * n)
    return "#" * filled + "." * (n - filled)


def local_reset(t, now):
    """Plain local time: HH:MM today, 'Tue 09:00' within a week, 'Jan 12' beyond."""
    t, now = t.astimezone(), now.astimezone()
    if t.date() == now.date():
        return f"{t:%H:%M}"
    if (t.date() - now.date()).days < 7:
        return f"{t:%a %H:%M}"
    return f"{t:%b} {t.day}"


def window_tag(pool, b):
    w = pool.window
    if w <= b.H5:
        return "5h" if w == b.H5 else f"{round(w.total_seconds() / 3600)}h"
    if w == b.DAY:
        return "1d"
    if w == b.WEEK:
        return "wk"
    return f"{round(w.total_seconds() / 86400)}d"


def pick_pools(pools, b):
    """(short, long) display pools: the short ceiling with least left and the long budget with least left."""
    own = [p for p in pools if p.model is None]
    short = [p for p in own if b.is_short(p, own)]
    long = [p for p in own if not b.is_short(p, own)]
    return (min(short, key=lambda p: p.left) if short else None,
            min(long, key=lambda p: p.left) if long else None)


def used_color(used):
    return RED if used >= 90 else YELLOW if used >= 70 else GREEN


def cell(pool, b, now, full):
    """(plain text, color) for one window; fixed width per mode."""
    if pool is None:
        return "-", DIM
    used = round(100 - pool.left)
    reset = local_reset(pool.reset, now) if pool.reset else "?"
    text = f"{window_tag(pool, b):<2} {bar(used) + ' ' if full else ''}{used:>3}% {reset}"
    return text, used_color(used)


def state_color(verdict):
    return GREEN if verdict in GOOD else RED if verdict in ("blocked", "reserved") else YELLOW


def pace_of(pools, b, now):
    """ahead / on / behind from the week pool's existing plan(); '-' where there is none."""
    got = [pl for pl in (b.plan(p, now) for p in pools) if pl and pl["state"] != "unstarted"]
    if not got:
        return "-", DIM
    pl = max(got, key=lambda pl: pl["line"] - pl["used"])  # the week furthest under its line decides, as the summary does
    return {"on": ("on", GREEN), "ahead": ("ahead", YELLOW), "behind": ("behind", YELLOW)}[pl["state"]]


def warnings(accounts, unauth, b, now):
    out = []
    for x in unauth:
        out.append((x["target"], f"needs login: {x['verdict']}"))
    for x in accounts:
        short, long = pick_pools(x["pools"], b)
        low = [p for p in (short, long) if p is not None and p.left <= NEAR]
        low += [p for p in x["pools"] if p.model and p.left <= NEAR]
        if low:  # a share or floor rule alone shows in the STATE column; only a nearly spent window is a warning
            out.append((x["target"], "near limit: " + ", ".join(
                f"{window_tag(p, b)} {p.left:.0f}% left, resets {local_reset(p.reset, now)}" if p.reset
                else f"{window_tag(p, b)} {p.left:.0f}% left" for p in low)))
    return out


def render(accounts, unauth, now, profile, caller, b, summary="", color=False, width=100, expected=None):
    """-> the text of the default `delegate tokens` view."""
    def paint(text, code):
        return f"\033[{code}m{text}\033[0m" if color and code else text

    full = width >= 96
    rows = []
    for x in accounts:
        short, long = pick_pools(x["pools"], b)
        rows.append((("> " if x["target"] == caller else "  ") + x["target"], x["verdict"],
                     cell(short, b, now, full), cell(long, b, now, full), pace_of(x["pools"], b, now)))
    w0 = max([len(r[0]) for r in rows] + [7])
    w1 = max([len(r[1]) for r in rows] + [5])
    w2 = max([len(r[2][0]) for r in rows] + [5])
    w3 = max([len(r[3][0]) for r in rows] + [5])
    usable = sum(x["verdict"] in ("ok", "spare", "surge", "hold", "metered", "stale") for x in accounts)
    total = expected if expected is not None else len(accounts) + len(unauth)
    local = now.astimezone()
    lines = [(paint(f"{profile} machine  {local:%a %d %b %H:%M %Z}", BOLD) + f"   usable now: {usable} of {total}")
             if width >= 62 else f"{profile} {local:%H:%M} usable {usable}/{total}"[:width]]
    warn = warnings(accounts, unauth, b, now)
    if warn:
        lines.append(paint("NEEDS ATTENTION", RED + ";" + BOLD))
        for target, why in warn:
            for ln in textwrap.wrap(f"! {target}  {why}", width - 2, subsequent_indent="    "):
                lines.append(paint("  " + ln, YELLOW))
        lines.append("")
    head = f"  {'ACCOUNT':<{w0}}  {'STATE':<{w1}}  {'SHORT WINDOW':<{w2}}  {'LONG WINDOW':<{w3}}  PACE"
    lines.append(paint(head[:width], DIM))
    for name, verdict, c2, c3, pc in rows:
        segs = [(f"{name:<{w0}}", None), (f"{verdict:<{w1}}", state_color(verdict)),
                (f"{c2[0]:<{w2}}", c2[1]), (f"{c3[0]:<{w3}}", c3[1]), (pc[0], pc[1])]
        plain = "  " + "  ".join(t for t, _ in segs)
        if len(plain) > width:  # never wrap: cut the plain text, then no color
            lines.append(plain[:width])
            continue
        lines.append("  " + "  ".join(paint(t, c) for t, c in segs))
    for x in accounts:  # why a row is not ok: the reading's own reason, one dim line each
        if x["verdict"] not in GOOD and x.get("why"):
            lines.append(paint(f"  {x['target']}: {x['why']}"[:width], DIM))
    lines.append(paint((("  bars: % used." if full else "  % used.")
                       + " times: local. pace: week vs an even spend (behind = spare that lapses)")[:width], DIM))
    if summary:
        lines.extend(textwrap.wrap(summary, width))
    return "\n".join(lines)


ANSI = re.compile(r"\033\[[0-9;]*m")
