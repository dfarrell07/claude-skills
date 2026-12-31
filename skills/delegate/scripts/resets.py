#!/usr/bin/env python3
"""Usage-limit resets: declare the ones an account holds, and say when each is worth using.

A limit reset is a gift from the provider that expires: Anthropic's "Reset for free" button (Settings > Usage on the
web, desktop or mobile; not Claude Code, no API) refills one limit at once and the account's usual reset day and time
stay as they are. Four kinds exist:
  5h      refills the 5h session window.
  weekly  refills the weekly limit (usage back to zero; the weekly reset keeps its day and time).
  fable   gives back the weekly usage spent on Fable models (usage on other models stays) and refills the 5h window.
  full    the app's plain "reset": taken to refill the 5h window and the weekly limit both (advice: the better of the two).
Nothing reads a reset's existence from the provider, so they are declared here (`delegate resets add`), and a click is a
person's (or a browser session's): this module only computes when one is worth it. See references/resets.md.

Usage: resets.py list [--json] | add TARGET KIND EXPIRES [COUNT] | set TARGET KIND COUNT [EXPIRES] | used TARGET KIND
       | remove TARGET [KIND]
       | advice [TARGET] [--fresh] [--json] [--click-only]
"""
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from limits import knob  # noqa: E402

KINDS = ("5h", "weekly", "fable", "full")
H5 = timedelta(hours=5)

RESET_WINDOW_WEEK = knob("RESET_WINDOW_WEEK", 8.0, 1.0, 30.0,
    "percent of a week one full 5h window spends (measured 7 to 11 on Opus; plan figure 15)")
RESET_5H_BELOW = knob("RESET_5H_BELOW", 10, 5, 50, "5h reset: worth a click when the window has this percent left or less")
RESET_MIN_GAIN_H = knob("RESET_MIN_GAIN_H", 1.5, 0.5, 5.0,
    "5h reset: not worth a click with less than this many hours left in the window")
RESET_WEEKLY_BELOW = knob("RESET_WEEKLY_BELOW", 10, 1, 50, "weekly reset: worth a click when the week has this percent left or less")
RESET_FABLE_BELOW = knob("RESET_FABLE_BELOW", 10, 1, 50,
    "Fable reset: worth a click when the Fable share has this percent left or less")
RESET_FABLE_CAP = knob("RESET_FABLE_CAP", 50, 10, 100, "percent of a week the Fable share may spend (Anthropic: up to 50%)")
RESET_LAST_H = knob("RESET_LAST_H", 1.5, 0.25, 12.0, "hours before a reset expires that it is used when a click still adds something")
RESET_RAMP_DAYS = knob("RESET_RAMP_DAYS", 14, 2, 60,
    "your own account: a banked reset is mild urgency until this many days before it expires")
RESET_LAPSE_HOURS = knob("RESET_LAPSE_HOURS", 36, 0, 36,
    "another person's account: a reset expiring within this many hours (not in its last 30 min) is a lapse")


def path():
    return os.environ.get("DELEGATE_RESETS_FILE") or os.path.expanduser("~/.config/delegate/resets.json")


def parse_time(s):
    t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("a time needs its zone: 2026-12-16T07:59:00Z or +00:00 form")
    return t.astimezone(timezone.utc)


def load(strict=False):
    """[{target, kind, expires (aware UTC), count}]; a missing or broken file is no resets (named once on stderr).
    With `strict`, for a caller about to rewrite the file, anything that would be lost raises ValueError instead."""
    try:
        with open(path()) as f:
            raw = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError) as e:
        if strict:
            raise ValueError(e) from None
        print(f"delegate: ignoring {path()}: {e}", file=sys.stderr)
        return []
    if strict and not isinstance(raw, list):
        raise ValueError("it is not a list")
    out = []
    for e in raw if isinstance(raw, list) else []:
        try:
            if e["kind"] not in KINDS or not isinstance(e["target"], str) or int(e["count"]) < 1:
                raise ValueError("unknown kind, target or count")
            # other keys stay, so that a rewrite does not drop them
            out.append({**e, "expires": parse_time(e["expires"]), "count": int(e["count"])})
        except (KeyError, ValueError, TypeError, OverflowError) as err:
            if strict:
                raise ValueError(f"bad entry {json.dumps(e)}: {err}") from None
    return out


def load_to_rewrite():
    try:
        return load(strict=True)
    except ValueError as e:
        sys.exit(f"delegate resets: {path()} is left as it is: {e}. Fix or remove it, then run this again.")


def save(entries):
    p = path()
    try:  # before the temp file: another key can hold what JSON cannot write back (1e400, or nesting too deep)
        text = json.dumps([{**e, "expires": e["expires"].isoformat().replace("+00:00", "Z")} for e in entries],
                          indent=1, allow_nan=False)
    except (ValueError, RecursionError) as e:
        sys.exit(f"delegate resets: {p} is left as it is: {e}. Fix or remove it, then run this again.")
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".resets.")
    with os.fdopen(fd, "w") as f:
        f.write(text + "\n")
    os.replace(tmp, p)


def active(entries, target, now):
    return sorted((e for e in entries if e["target"] == target and e["expires"] > now), key=lambda e: e["expires"])


def expired_notes(target, now, entries=None, days=14):
    """One line per declared reset of the target that expired within `days`: an expired entry stops counting, and the view
    that drops it silently hides that the declaration is out of date (the app may show a later expiry)."""
    out = []
    for e in sorted(load() if entries is None else entries, key=lambda x: x["expires"]):
        gone = now - e["expires"]
        if e["target"] == target and timedelta(0) <= gone <= timedelta(days=days):
            ago = f"{int(hours(gone))}h" if gone < timedelta(days=2) else f"{gone.days}d"
            out.append(f"{e['kind']} x{e['count']} expired {ago} ago, not counted; if still live: "
                       f"delegate resets set {target} {e['kind']} {e['count']} EXPIRES")
    return out


CREDIT_LAST = timedelta(minutes=30)  # a reset this close to its expiry adds no credit and opens no lapse: a run could outlast it


def lapse_until(target, now, entries=None):
    """The soonest expiry of a declared reset of this target within RESET_LAPSE_HOURS (and not in its last
    CREDIT_LAST), else None: until then the account's windows are worth using down to the margin (shared_assess)."""
    for e in active(load() if entries is None else entries, target, now):
        if CREDIT_LAST < e["expires"] - now <= timedelta(hours=RESET_LAPSE_HOURS):
            return e["expires"]
    return None


# ---- advice (pure: pools and now in, lines out) ----

def hours(td):
    return td.total_seconds() / 3600


def pick(pools, now):
    """(5h, week, fable) pools of the account as they stand now, any None when not read."""
    def fresh(p):
        if p.reset and p.reset <= now:  # a reading from before its reset: a full, unstarted pool
            return type(p)(p.name, 100.0, p.window, now + p.window, p.model)
        return p
    pools = [fresh(p) for p in pools]
    s5 = next((p for p in pools if p.window <= H5 and p.model is None), None)
    week = next((p for p in pools if p.window > H5 and p.model is None and p.window >= timedelta(days=6)), None)
    fable = next((p for p in pools if p.model == "fable"), None)
    return s5, week, fable


def week_deficits(week, until_exp, now):
    """How many percent of a week the windows before `until_exp` could spend beyond what the weekly limit holds:
    (first, after). `first` is for [now to the weekly reset (or expiry)]; `after` is a list with one deficit per 7-day
    stretch from that reset on, since each stretch has its own refill of 100 and room left in one cannot pay for
    another. Each deficit above 100 needs one more weekly reset."""
    w = RESET_WINDOW_WEEK
    reset = week.reset or now + week.window
    to_reset = min(reset, until_exp) - now
    first = max(0.0, hours(to_reset) / 5 * w - week.left)
    after = []
    if reset < until_exp:
        later = hours(until_exp - reset)
        full, rest = divmod(later, 168.0)
        after = [max(0.0, 168.0 / 5 * w - 100.0)] * int(full)
        if rest > 0:
            after.append(max(0.0, rest / 5 * w - 100.0))
    return first, after


def one(e, pools, now, held=None):
    """Advice for one entry: {kind, expires, count, action: click|wait|skip, gain (percent of a week), text}."""
    s5, week, fable = pick(pools, now)
    left_h = hours(e["expires"] - now)
    base = {"kind": e["kind"], "expires": e["expires"], "count": e["count"], "gain": 0.0}
    w = RESET_WINDOW_WEEK

    def out(action, text, gain=0.0):
        return {**base, "action": action, "gain": round(gain, 1), "text": text}

    if e["kind"] == "full":  # refills the window and the week: the better use of the two
        both = [one({**e, "kind": k}, pools, now, held) for k in ("5h", "weekly")]
        clicks = [x for x in both if x["action"] == "click"]
        best = max(clicks, key=lambda x: x["gain"]) if clicks else next((x for x in both if x["action"] == "wait"), both[0])
        return {**best, "kind": "full", "count": e["count"], "text": "full reset: " + best["text"]}
    if e["kind"] in ("5h", "fable"):
        if s5 is None and e["kind"] == "5h":  # no window open (the owner is idle): all of it is there
            return out("wait", "no 5h window open: nothing to refill")
        left5 = s5.left if s5 else 100.0  # a Fable reset also gives back week usage, window or not
        to_reset = hours(s5.reset - now) if s5 and s5.reset else 0.0
        room = week.left if week else 100.0  # a refilled window can only be spent while the week has room
        refund = 0.0
        if e["kind"] == "fable":
            if fable is None:
                return out("wait", "no Fable meter in the reading: use it when Fable answers with its limit")
            if week and week.reset and week.reset < e["expires"] and left_h > RESET_LAST_H \
                    and hours(week.reset - now) / 5 * w - week.left < w \
                    and hours(e["expires"] - week.reset) / 5 * w >= RESET_FABLE_CAP:  # room to run Fable down again
                return out("wait", "the week resets on its own before this expires: click after that")
            refund = min((100 - fable.left) / 100 * RESET_FABLE_CAP, 100 - week.left if week else 100.0)
            room += refund  # the refunded share is room for the refilled window too
        gain = min(w, room) * (100 - left5) / 100 + refund
        if e["kind"] == "fable":
            if fable.left > RESET_FABLE_BELOW and left_h > RESET_LAST_H:
                return out("wait", f"Fable share {fable.left:.0f}% left: wait until it is at {RESET_FABLE_BELOW}% (a click gives "
                           f"back {refund:.0f}% of the week and refills the 5h window)")
            return out("click", f"click a Fable reset: Fable share {fable.left:.0f}% left, gives back about {refund:.0f}% of the week "
                       f"and refills the 5h window", gain)
        if left_h <= RESET_LAST_H and s5.left < 100:
            return out("click", f"last chance, it expires in {left_h:.1f}h: click a 5h reset now (window {s5.left:.0f}% left)", gain)
        if room < 5 + w * (100 - s5.left) / 100:
            return out("skip", f"week has {room:.0f}% left: a refilled window would run into the weekly limit; use a weekly "
                       "reset first")
        if s5.left <= RESET_5H_BELOW and to_reset >= RESET_MIN_GAIN_H:
            return out("click", f"click a 5h reset now: the window has {s5.left:.0f}% left and {to_reset:.1f}h to its reset, "
                       f"worth about {gain:.1f}% of the week", gain)
        why = (f"window {s5.left:.0f}% left" if s5.left > RESET_5H_BELOW else
               f"only {to_reset:.1f}h left in the window")
        return out("wait", f"wait: {why}; click when it has {RESET_5H_BELOW}% left or less and {RESET_MIN_GAIN_H:g}h or more to go")
    # weekly
    if week is None:
        return out("wait", "no weekly reading")
    first, after = week_deficits(week, e["expires"], now)
    if left_h <= RESET_LAST_H and week.left < 100 and not (week.reset and week.reset <= e["expires"]):  # (else it resets anyway)
        # what the windows can spend before the week resets on its own, beyond what the week already holds, is all a click
        # can add
        worth = (min(100 - week.left, max(0.0, hours(week.reset - now) / 5 * RESET_WINDOW_WEEK - week.left))
                 if week.reset else 100 - week.left)
        if worth <= 0:
            return out("skip", f"not needed: the week's {week.left:.0f}% covers every window until it resets")
        return out("click", f"last chance, it expires in {left_h:.1f}h: click a weekly reset now (week {week.left:.0f}% left)",
                   worth)
    if first <= 0 and any(after):
        return out("wait", f"the week's {week.left:.0f}% covers the windows until it resets; a click is for after that")
    if first <= 0:
        return out("skip", f"not needed now: the week's {week.left:.0f}% covers every window until it resets or this expires "
                   f"({RESET_WINDOW_WEEK:g}% of a week a window)")
    worth = min(100 - week.left, first)  # a click now; after a weekly reset each full 100 of deficit, and the rest, takes one
    better = sum((int(d // 100) if worth < 100 else 0) + (d % 100 > worth) for d in after)
    if left_h > RESET_LAST_H and better >= (held or e["count"]):  # every reset held has a better use later
        return out("wait", "wait: a click is worth more after the week resets on its own")
    if week.left <= RESET_WEEKLY_BELOW or left_h <= RESET_LAST_H:
        return out("click", f"click a weekly reset: the week has {week.left:.0f}% left and the windows before the weekly "
                   f"reset or expiry could spend {first + week.left:.0f}%", min(100 - week.left, first))
    return out("wait", f"wait until the week has {RESET_WEEKLY_BELOW}% left (now {week.left:.0f}%); then a click is worth "
               f"{min(100 - week.left, first):.0f}% of a week")


def expiry_urgency(target, now, shared, entries=None):
    """0..1 from the nearest expiry of an unexpired reset: another person's account rises to 1 over RESET_LAPSE_HOURS;
    one's own is mild (0.1) until RESET_RAMP_DAYS before the expiry, then rises to 1. 0 with none."""
    es = active(load() if entries is None else entries, target, now)
    if not es:
        return 0.0
    h = hours(es[0]["expires"] - now)
    if shared:
        return round(min(1.0, max(0.0, 1 - h / max(RESET_LAPSE_HOURS, 1))), 2) or 0.1
    ramp = RESET_RAMP_DAYS * 24
    return 0.1 if h >= ramp else round(0.1 + 0.9 * (1 - h / ramp), 2)


def extra_pct(target, now, entries=None, week_used=None):
    """Percent of a week the unexpired banked resets add as budget: about one 5h window (RESET_WINDOW_WEEK) each. The
    first reset that refills the week (kind weekly or full) is worth the lesser of the week used (`week_used`, percent,
    when known) and what the 5h windows left before its expiry can spend."""
    total, week_taken = 0.0, False
    for e in sorted(active(load() if entries is None else entries, target, now), key=lambda x: x["expires"]):
        for _ in range(e["count"]):
            if e["kind"] in ("weekly", "full") and not week_taken and week_used is not None:
                week_taken = True
                windows = max(1, int((e["expires"] - now).total_seconds() // (5 * 3600)))
                total += max(RESET_WINDOW_WEEK, min(week_used, windows * RESET_WINDOW_WEEK))
            else:
                total += RESET_WINDOW_WEEK
    return total


def advice(target, pools, now, entries=None):
    """One advice dict per active reset of the target (soonest expiry first); extra weekly resets beyond what the
    windows can spend are marked skip."""
    out = []
    s5, week, fable = pick(pools, now)
    clicked = False
    used = 0  # later expiries include the same weeks as earlier ones
    es = active(load() if entries is None else entries, target, now)
    held = sum(e["count"] for e in es if e["kind"] in ("weekly", "full"))
    for e in es:
        for _ in range(e["count"] if e["kind"] == "weekly" else 1):
            a = one(e, pools, now, held)
            if e["kind"] == "weekly" and week is not None:
                first, after = week_deficits(week, e["expires"], now)
                # A click now only tops up this week. Waiting resets can refill a spent week.
                if clicked:
                    first = max(0.0, first - (100 - week.left))
                useful = int(clicked) + math.ceil(first / 100) + sum(math.ceil(d / 100) for d in after)
                if used >= useful and not (used == 0 and a["action"] == "click"):  # the last-chance click needs no deficit
                    a = {**a, "action": "skip", "gain": 0.0, "text": "not worth a click: the windows before it expires "
                         f"cannot spend more than the week plus {useful} refill(s)"}
                elif used and a["action"] == "click":
                    a = {**a, "action": "wait", "gain": 0.0, "text": "after the first: click one at a time, as the week runs down again"}
                if a["action"] == "click":
                    clicked = True
                if a["action"] != "skip":
                    used += 1
                if week.reset is None and week.left < 100:
                    a["text"] += " (weekly reset time unknown, assuming a full week from now)"
            out.append(a)
    return out


# ---- command line ----

def fmt_entry(e, now):
    d = e["expires"] - now
    gone = d <= timedelta(0)
    d = -d if gone else d  # a timedelta of -2h holds days=-1, seconds=79200
    return (f"{e['target']:<17} {e['kind']:<7} x{e['count']}  expires {e['expires']:%Y-%m-%dT%H:%MZ} "
            f"({'expired ' if gone else 'in '}{d.days}d{d.seconds // 3600:02d}h{' ago' if gone else ''})")


def main(argv):
    now = datetime.now(timezone.utc)
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    cmd, rest = args[0], args[1:]
    if cmd == "list":
        entries = load()
        if "--json" in rest:
            print(json.dumps([{"target": e["target"], "kind": e["kind"], "expires": e["expires"].isoformat(),
                               "count": e["count"]} for e in entries], indent=1))
        else:
            for e in sorted(entries, key=lambda e: e["expires"]):
                print(fmt_entry(e, now))
            if not entries:
                print("no resets declared (delegate resets add TARGET KIND EXPIRES [COUNT])")
        return 0
    if cmd == "add":
        if len(rest) not in (3, 4):
            sys.exit("usage: delegate resets add TARGET KIND EXPIRES [COUNT]  (KIND: 5h|weekly|fable|full; EXPIRES with its zone)")
        target, kind, exp = rest[:3]
        try:
            n = int(rest[3]) if len(rest) == 4 else 1
            when = parse_time(exp)
            if kind not in KINDS or n < 1 or n > 20:
                raise ValueError(f"KIND is one of {', '.join(KINDS)}; COUNT 1 to 20")
            import budget
            if target not in budget.TARGETS or budget.TARGETS[target].tool != "claude":
                raise ValueError(f"{target}: usage resets are for claude targets")
            if when <= now:
                raise ValueError("that time has passed")
        except ValueError as e:
            sys.exit(f"delegate resets: {e}")
        entries = load_to_rewrite()
        for e in entries:
            if (e["target"], e["kind"], e["expires"]) == (target, kind, when):
                e["count"] = n
                break
        else:
            entries.append({"target": target, "kind": kind, "expires": when, "count": n})
        save(entries)
        print(f"ok: {target} {kind} x{n} expires {when:%Y-%m-%dT%H:%MZ}")
        return 0
    if cmd == "set":
        if len(rest) not in (3, 4):
            sys.exit("usage: delegate resets set TARGET KIND COUNT [EXPIRES]  (COUNT 0 removes; EXPIRES with its zone)")
        target, kind = rest[:2]
        try:
            n = int(rest[2])
            if kind not in KINDS or not 0 <= n <= 20:
                raise ValueError(f"KIND is one of {', '.join(KINDS)}; COUNT 0 to 20")
            import budget
            if target not in budget.TARGETS or budget.TARGETS[target].tool != "claude":
                raise ValueError(f"{target}: usage resets are for claude targets")
            old = [e for e in load_to_rewrite() if (e["target"], e["kind"]) == (target, kind) and e["expires"] > now]
            if n and len(rest) == 3 and len({e["expires"] for e in old}) > 1:
                raise ValueError("several expiry times are declared for it: give EXPIRES to replace them all")
            when = parse_time(rest[3]) if len(rest) == 4 else (old[0]["expires"] if old else None)
            if n and when is None:
                raise ValueError("no expiry known for it yet: give EXPIRES")
            if n and when <= now:
                raise ValueError("that time has passed")
        except ValueError as e:
            sys.exit(f"delegate resets: {e}")
        entries = [e for e in load_to_rewrite() if (e["target"], e["kind"]) != (target, kind)]
        if n:
            entries.append({"target": target, "kind": kind, "expires": when, "count": n})
        save(entries)
        print(f"ok: {target} {kind} x{n}" + (f" expires {when:%Y-%m-%dT%H:%MZ}" if n else " removed"))
        return 0
    if cmd in ("used", "remove"):
        if not rest or (cmd == "used" and len(rest) != 2):
            sys.exit(f"usage: delegate resets {'used TARGET KIND' if cmd == 'used' else 'remove TARGET [KIND]'}")
        if len(rest) > 1 and rest[1] not in KINDS:
            sys.exit(f"delegate resets: KIND is one of {', '.join(KINDS)}")
        entries, left = load_to_rewrite(), []
        done = False
        for e in sorted(entries, key=lambda e: e["expires"]):
            hit = e["target"] == rest[0] and (len(rest) < 2 or e["kind"] == rest[1])
            if hit and cmd == "used" and not done and e["expires"] > now:
                done = True
                if e["count"] > 1:
                    left.append({**e, "count": e["count"] - 1})
            elif not (hit and cmd == "remove"):
                left.append(e)
        if cmd == "used" and not done:
            sys.exit(f"delegate resets: no unexpired {rest[0]} {rest[1]} reset declared")
        save(left)
        if cmd == "used":  # the owner's click lifts the limit a run was told of; a run that still fails records it again
            import budget
            budget.clear_limit_hits([rest[0]])
            budget.forget_reading(rest[0])  # else advice from the old figures says to click the next one at once
        print("ok")
        return 0
    if cmd == "advice":
        import budget
        flags = {a for a in rest if a.startswith("--")}
        if flags - {"--fresh", "--json", "--click-only"}:
            sys.exit(f"delegate resets: unknown option {', '.join(sorted(flags - {'--fresh', '--json', '--click-only'}))}")
        targets = [a for a in rest if not a.startswith("--")] or sorted({e["target"] for e in load()})
        res = []
        for t in targets:
            if t not in budget.TARGETS:
                sys.exit(f"delegate resets: unknown target {t}")
            if not budget.available(t) or not active(load(), t, now):
                continue
            pools, _ = budget.readings([t], now, "--fresh" in flags)[t]
            if isinstance(pools, str):
                res.append({"target": t, "kind": "-", "action": "wait", "text": f"no reading: {pools}", "gain": 0.0,
                            "count": 0, "expires": None})
                continue
            res += [{"target": t, **a} for a in advice(t, pools, now)]
        if "--click-only" in flags:
            res = [a for a in res if a["action"] == "click"]
        if "--json" in flags:
            print(json.dumps([{**a, "expires": a["expires"] and a["expires"].isoformat()} for a in res], indent=1))
        else:
            for a in res:
                exp = f" (expires in {hours(a['expires'] - now):.0f}h)" if a["expires"] else ""
                print(f"{a['action']:<5} {a['target']} {a['kind']}{exp}: {a['text']}")
        return 0
    sys.exit(f"delegate resets: unknown command {cmd} (list, add, set, used, remove, advice)")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
