"""Draw the pacing figures from budget.py alongside delegate's routing decision."""
import os
import re
import shutil
import functools
import textwrap
from datetime import datetime, timedelta, timezone

BAR = 14
RED, GREEN, YELLOW, DIM, BOLD, CYAN = "31", "32", "33", "2", "1", "36"
GOOD = ("ok", "spare", "surge")
RUNOUT_MARGIN = 0.2  # empty at least this share of the window before the reset to be worth a note
MIN_ELAPSED = 0.05  # share of a window that must have passed before an empty-by projection means anything

wrap_words = functools.partial(textwrap.wrap, break_on_hyphens=False)  # account names hold hyphens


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
    if 0 <= (t.date() - now.date()).days < 7:  # a past date is not "Thu 09:00": that reads as the coming Thursday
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


RESET_KINDS = {"5h": "refills the 5-hour window", "weekly": "refills the weekly limit",
               "fable": "gives back the week's Fable use and refills the 5-hour window",
               "full": "refills the 5-hour window and the weekly limit"}
EXPIRED_SHOWN = timedelta(days=14)  # a declared reset that ran out is still said once, so it does not vanish silently


def banked_entries(entries, target, now):
    """The declared resets of one account worth showing: unexpired ones, and ones that ran out in the last two weeks."""
    return sorted((e for e in entries if e["target"] == target and now - e["expires"] < EXPIRED_SHOWN),
                  key=lambda e: e["expires"])


def banked_line(e, now):
    n = e["count"]
    what = f"{n} banked {e['kind']} reset{'s' if n != 1 else ''} ({RESET_KINDS.get(e['kind'], 'refills a limit')})"
    if e["expires"] > now:
        return f"{what}: expire{'' if n != 1 else 's'} {local_reset(e['expires'], now)} (in {span(e['expires'] - now)})"
    return (f"{what} ran out {local_reset(e['expires'], now)}, {span(now - e['expires'])} ago; if they were not clicked "
            f"they were lost; if still live: delegate resets set {e['target']} {e['kind']} {n} EXPIRES")


def models_lines(m, width):
    """What an account's runs go to: the model each kind gets, and what answered in the last 7 days."""
    if not m or not m.get("kinds"):
        return []
    kinds = m["kinds"]
    if len(set(kinds.values())) == 1:
        default = f"always {next(iter(kinds.values())) or 'unknown'}"
    else:
        default = ", ".join(f"{k} {v or 'none'}" for k, v in kinds.items())
    recent = m.get("recent") or {}
    used = ", ".join(f"{name} x{n}" for name, n in sorted(recent.items(), key=lambda kv: -kv[1])) or "no runs"
    out = []
    for i, text in enumerate((f"model by kind of job: {default}", f"answered in the last 7 days: {used}")):
        out += wrap_words(text, width, initial_indent="    ", subsequent_indent="          ")
    return out


def plain_window(name):
    """A pool's name as words: '5h' -> '5-hour window', 'Gemini 5h' -> 'Gemini 5-hour window', 'week' -> 'weekly window'."""
    n = re.sub(r"\b(\d+)h\b", r"\1-hour", name)
    n = re.sub(r"\b(\d+)d\b", r"\1-day", n)
    n = re.sub(r"\bweek\b", "weekly", n)
    n = re.sub(r"\bsession\b", "", n).strip() or name
    return n if "window" in n else n + " window"


def _when(name, pools, now, until):
    """'Wed 10:27 (in 16h40m)' for the window called `name`, else just 'in 16h40m'."""
    for q in pools or []:
        if q.name == name and q.reset is not None:
            return f"{local_reset(q.reset, now)} (in {until})"
    return f"in {until}"


def summary(x, now, pools=None):
    """-> one plain sentence for an account's heading: its state, why, and what happens next and when. It rewrites the
    wording of budget.py's reasons (which stays as it is, for `delegate budget`) and never shows its internal terms."""
    v, why = x["verdict"], (x.get("why") or "").strip()
    pools = pools if pools is not None else x.get("pools")
    pools = pools if isinstance(pools, list) else []
    m = re.match(r"^(.+?) (\d+)% <= (\d+)% floor, rolls over in (.+)$", why)
    if m:
        n, left, keep, t = m.groups()
        return (f"Paused: its {plain_window(n)} has {left}% left and delegate keeps the last {keep}% unspent, so it sends no "
                f"work until that window refills {_when(n, pools, now, t)}.")
    m = re.match(r"^(.+?) (\d+)% near its (\d+)% floor, rolls over in (.+)$", why)
    if m:
        n, left, keep, t = m.groups()
        return (f"On hold: its {plain_window(n)} is down to {left}%, close to the last {keep}% delegate keeps unspent, so it "
                f"is used only when no other account has room, until that window refills {_when(n, pools, now, t)}.")
    m = re.match(r"^(.+?) empty, resets in (.+)$", why)
    if m:
        n, t = m.groups()
        return f"Paused: its {plain_window(n)} is used up, so it is usable again when it resets {_when(n, pools, now, t)}."
    m = re.match(r"^surge: (.+?) (\d+)% left, resets in (.+?); its (\w+) windows can spend about (\d+)% by then.*"
                 r"use each down to (\d+)%$", why)
    if m:
        n, left, t, short, can, keep = m.groups()
        return (f"Use it hard: its {plain_window(n)} has {left}% left and resets in {t}, and its {plain_window(short)}s can spend "
                f"only about {can}% of the week by then even run down to {keep}% left, so delegate uses each that far.")
    if why == "shared: no complete weekly reading":
        return ("Not used: it is another person's account and its weekly usage could not be read in full, so delegate "
                "stays off it until a reading succeeds.")
    if why.startswith("shared: ") and why.endswith(" is about to reset"):
        return ("Not used: it is another person's account and a weekly window is about to reset; a run now would "
                "spend next week's quota, so delegate waits for the reset.")
    m = re.match(r"^shared lapse: (.+?) (\d+)% used, keeping (\d+)% left$", why)
    if m:
        n, used, keep = m.groups()
        return (f"Paused: another person's account with quota about to lapse, but its {plain_window(n)} is {used}% used and "
                f"delegate keeps {keep}% for the owner; work resumes when that window has room.")
    m = re.match(r"^shared lapse: (.+?) does not lapse and is (\d+)% used$", why)
    if m:
        n, used = m.groups()
        return (f"Paused: another person's account; its {plain_window(n)} is {used}% used and does not run out soon, so it is "
                "left for the owner.")
    m = re.match(r"^shared lapse: (.+?) (\d+)% used, (.+?): use each 5h window down to (\d+)% left", why)
    if m:
        n, used, what, keep = m.groups()
        return (f"Use it: another person's account whose {plain_window(n)} is {used}% used and {what}, so delegate runs each "
                f"5-hour window down to {keep}% left before it lapses.")
    m = re.match(r"^shared: owner active \((.+?) (\d+)% used\)(?:, rolls over in (.+))?$", why)
    if m:
        n, used, t = m.groups()
        return (f"Paused: another person's account and its owner is using it (its {plain_window(n)} is {used}% used), so "
                + (f"delegate waits until that window refills {_when(n, pools, now, t)}." if t else "delegate waits."))
    m = re.match(r"^shared: (.+?) (\d+)% used > (\d+)% share so far$", why)
    if m:
        n, used, cap = m.groups()
        return (f"Paused: another person's account whose {plain_window(n)} is {used}% used, past the {cap}% share delegate may "
                "take by now; it resumes as the share grows with the window.")
    m = re.match(r"^shared: (.+?) (\d+)% used of a (\d+)% share so far$", why)
    if m:
        n, used, cap = m.groups()
        return (f"Available: another person's account; its {plain_window(n)} is {used}% used, inside the {cap}% share delegate "
                "may take by now.")
    m = re.match(r"^anchor reserve: week (\d+)% left <= the (\d+)% floor kept for sessions and the scheduler, resets in (.+)$", why)
    if m:
        left, keep, t = m.groups()
        return (f"Held back: this is the account your sessions run on and its week has {left}% left; delegate leaves "
                f"the last {keep}% for them, so it uses other accounts until the week resets {_when('week', pools, now, t)}.")
    if why.startswith("anchor reserve: no week reading"):
        return ("Held back: this is the account your sessions run on and its week could not be read, so delegate does "
                "not spend it until a reading succeeds.")
    m = re.match(r"^(week's allowance|budget) (\d+)% used(?: \((.*?)\))?(?:, plus (\d+) delegated runs? since(?: \(about ([^)]*) counted\))?)?"
                 r" as of (\d\d-\d\d), resets in (.+?) "
                 r"\((?:recorded figure|read by [^,)]+)(?:, (\d+)d old: .*)?\)(?:: (.*))?$", why)
    if m:
        what, used, money, runs, runs_cost, day, t, old, tail = m.groups()
        base = (f"its {what} was {used}% used{f' ({money})' if money else ''}"
                + (f", plus {runs} delegated runs since{f' (about {runs_cost})' if runs_cost else ''}," if runs else "")
                + f" as of {day} and resets in {t}"
                + (f"; that figure is {old} days old" if old else ""))
        end = {"behind pace": "delegate rests it until its use falls back in line with an even spend",
               "under-used, use it": "it is under-used, so delegate uses it before it lapses",
               "past the budget, lowest models only": "the budget is spent, so only the cheapest models are run"}.get(tail or "")
        head = {"blocked": "Not used", "hold": "On hold", "ok": "Available", "metered": "Available, billed per token"}.get(v, "Usable")
        return f"{head}: {base}" + (f"; {end}." if end else "; it is used within that budget." if v != "blocked" else
                                    "; it is used up, so delegate sends it nothing until the reset.")
    word = {"ok": "Available", "spare": "Available", "surge": "Available", "metered": "Available, billed per token",
            "hold": "On hold", "stale": "Available (the reading is old)", "blocked": "Not used now",
            "reserved": "Held back"}.get(v)
    if word:
        if v in ("ok", "spare") and why and x.get("r") is not None:
            return f"Available: delegate can send it work, paced on its {plain_window(why)}."
        if v == "hold" and why and "%" not in why:
            return (f"On hold: it has used more of its {plain_window(why)} than an even spend would by now, so delegate rests "
                    "it until the target catches up.")
        if v == "stale":
            return "Available, but its usage reading is old; delegate reads it again before sending work."
        return f"{word}." if not why else f"{word}: {why}."
    if v.startswith("logged out") or v.startswith("not set up"):
        return v[0].upper() + v[1:] + "; delegate cannot use it until then."
    if v.startswith("error") or v.startswith("unread"):
        return f"Could not be read ({v}); delegate skips it until a reading succeeds."
    return v[0].upper() + v[1:] + (f": {why}" if why else "") + "." if v else "Unknown state."


def bar(used, target, n=BAR):
    """'=' for the share used, '|' where the target is, '-' for the rest, n cells inside brackets."""
    u = round(min(max(used, 0), 100) / 100 * n)
    t = min(round(min(max(target, 0), 100) / 100 * n), n - 1)
    cells = ["=" if i < u else "-" for i in range(n)]
    cells[t] = "|"
    return "".join(cells)


def judge(p, now, b, short, pools=None, k=None, weekly_only=False, other=False):
    """Use the long pool's pace when available. Short and model windows still show their even line."""
    p = b.fresh(p, now)
    used = 100 - p.left if p.left is not None else None
    out = {"name": window_name(p, b), "pool": p, "used": used, "target": None, "state": "unknown"}
    if p.reset is None or used is None:
        return out
    pace = None if short else b.pacing(p, pools or [p], now, k, weekly_only, other)
    x = b.week_x(p, now)
    if pace:
        out.update(pacing=pace, target=pace["target_used"], state=pace["state"])
    else:
        out.update(target=b.aim_line(p, now, other and not short), state="on")
    out["delta"] = round(used) - round(out["target"])
    if not pace:
        if b.unstarted(p, now):
            out["state"] = "unstarted"
        elif used >= 99:
            out["state"] = "empty"
        elif used > out["target"] + b.PLAN_BAND:
            out["state"] = "ahead"
        elif used < out["target"] - b.PLAN_BAND:
            out["state"] = "idle" if short else "behind"
    if out["state"] == "ahead" and x >= MIN_ELAPSED and used > 0 and not short:
        gone = timedelta(seconds=(100 - used) / used * x * p.window.total_seconds())
        if now + gone < p.reset - RUNOUT_MARGIN * p.window:
            out["out_at"] = now + gone
    return out


PACE_COLORS = {"bad": RED + ";" + BOLD, "warn": YELLOW + ";" + BOLD, "good": GREEN, "low": CYAN, "blocked": DIM}


def status_of(j):
    if "pacing" in j:
        pace = j["pacing"]
        return pace["word"], PACE_COLORS[pace["level"]]
    if j["state"] == "ahead":
        return f"{min(j['delta'], 99):+.0f} over", CYAN
    if j["state"] in ("behind", "idle"):
        return f"{min(-j['delta'], 99):.0f} under", DIM
    return {"on": ("on pace", GREEN), "empty": ("used up", CYAN),
            "unstarted": ("not started", DIM), "unknown": ("?", DIM)}[j["state"]]


def judge_account(x, b, now, k=None, facts=None):
    pools = x["pools"]
    weekly = weekly_only(facts, now)
    return [judge(p, now, b, b.is_short(p, [q for q in pools if q.model == p.model]), pools, k, weekly,
                  b.share_paced(x["target"], x["pools"], now))
            for p in sorted(pools, key=lambda p: (p.window, p.model or ""))]


def busy(verdict):
    """A probe killed by its timeout (a loaded machine): not a fault of the account, so no action to take."""
    return verdict.startswith("error") and ("did not answer in time" in verdict or "TimeoutExpired" in verdict)


WATCH_DAYS = 2  # days, and
WATCH_READINGS = 6  # distinct readings with no 5-hour window, before an account is said to show none
LAST_SEEN_DAYS = 30  # a 5-hour window not seen for this long no longer counts as one the account has


def tier_of(status):
    """The plan id a `claude auth status` answer names, as the account reports it (no table of names), else None:
    planTier, or subscriptionType when there is no planTier. A planTier present but blank is a failed read, not a reason
    to switch to the other id."""
    if not isinstance(status, dict):
        return None
    tier = status.get("planTier")
    if tier is None:
        tier = status.get("subscriptionType")
    return tier if isinstance(tier, str) else None


def plan_facts(accounts, path, run_status=None, now=None, max_age=7 * 86400, retry=3600, b=None):
    """{target: {"tier", "first", "last_5h", "obs"}} for Claude accounts, learned from real data and kept in a small
    cache: `tier` is the plan id the account itself reports (`run_status(target)` runs the slow `claude auth status`, at
    most weekly; a failed read is retried after `retry` seconds), `last_5h` is when a 5-hour window was last seen in its
    readings, and `obs` how many distinct readings since then showed none while the account was being used (a window that is not open is not reported,
    so one reading proves nothing). `first` is when this account was first watched. No plan name or limit is written
    down here: what an account has is what it reports."""
    import json, math, os, time
    now = now or time.time()
    try:
        with open(path) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None
    out, changed = {}, False
    for x in accounts:
        t = x["target"]
        c = cache.get(t) if isinstance(cache.get(t), dict) else {}
        rec = {"tier": c["tier"].strip() if isinstance(c.get("tier"), str) and c["tier"].strip() else None, "at": num(c.get("at")) or 0,
               "first": num(c.get("first")) or now, "last_5h": num(c.get("last_5h")),
               "obs": max(0, int(min(num(c.get("obs")) or 0, 10**6))), "last_obs": num(c.get("last_obs")) or 0,
               "used": num(c.get("used"))}
        stamp = now - (num(x.get("age")) or 0)  # when this reading was taken: the same one is not counted twice
        if x["pools"] and stamp - rec["last_obs"] > 300:
            rec["last_obs"], changed = stamp, True
            long_used = sum(100 - q.left for q in x["pools"] if q.model is None and q.window > timedelta(hours=5))
            if any(q.model is None and q.window <= timedelta(hours=5) for q in x["pools"]):
                rec["last_5h"], rec["obs"] = now, 0
            elif rec["used"] is not None and long_used > rec["used"]:
                rec["obs"] += 1  # counts only when the account was used since the last reading: an idle one proves nothing
            rec["used"] = long_used
        if run_status and now - rec["at"] >= (max_age if rec["tier"] else retry):
            tier = run_status(t)
            if isinstance(tier, str) and tier.strip():  # a blank answer names no plan: a failed read, the id stays
                rec["tier"], rec["at"] = " ".join(tier.split()), now
            else:
                rec["at"] = now - max_age + retry if rec["tier"] else now
            changed = True
        if cache.get(t) != rec:
            changed = True
        cache[t] = rec
        out[t] = rec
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


def weekly_only(f, now):
    if not f:
        return False
    t = now.timestamp()
    seen = f.get("last_5h")
    base = max(f.get("first") or t, seen or 0)
    return ((not seen or t - seen >= LAST_SEEN_DAYS * 86400)
            and t - base >= WATCH_DAYS * 86400 and (f.get("obs") or 0) >= WATCH_READINGS)


def five_hour_note(f, now):
    """The 5-hour line of a Claude account that reports no 5-hour window right now, from what it has reported before."""
    if not f:
        return "    5-hour  not reported now (none open); starts with the next use"
    t = now.timestamp()
    seen = f.get("last_5h")
    if seen and t - seen < LAST_SEEN_DAYS * 86400:
        return f"    5-hour  not open now (last seen {span(timedelta(seconds=t - seen))} ago); opens with the next use"
    base = max(f.get("first") or t, seen or 0)
    days, obs = (t - base) / 86400, f.get("obs") or 0
    if weekly_only(f, now):
        plan = f" (plan: {str(f['tier'])[:16]})" if f.get("tier") else ""
        return f"    5-hour  none seen in {obs} readings of use over {days:.0f} days: weekly limit only{plan}"
    return (f"    5-hour  not open now; none seen in {obs} reading{'s' if obs != 1 else ''} of use so far "
            "(a plan with one shows it when open)")


def loud_idle(x, j, judged, live):
    """A short window with nothing used on an account delegate should be spending (usable, or holding banked resets),
    unless a longer window is not behind its target (nothing to catch up on)."""
    if j["state"] != "idle" or j["used"] > 1:
        return False
    if x["verdict"] not in GOOD and not live:
        return False
    return any(w.get("pacing") and w["state"] in ("behind", "lapsing") for w in judged[x["target"]])


def attention(accounts, unauth, judged, now, b=None, banked=None, routes=None):
    """(target, text) that need action: a login, a failed reading, quota that will lapse. routes: the decision's accounts, so
    that quota no run will spend now is said to be that."""
    out = [(x["target"], f"needs a login: {x['verdict']}") for x in unauth]
    for x in accounts:
        if x["verdict"].startswith("error") and not busy(x["verdict"]):
            out.append((x["target"], f"the usage reading failed: {x['verdict']}"))
        route = (routes or {}).get(x["target"])  # only the figure rests a hold or blocked row, and only a route that is held
        m = route and x["verdict"] in ("hold", "blocked") and (route["state"] in ("no", "busy") or route.get("held")) and re.search(
            r"\(read by ([^,)]+), (\d+)d old", x.get("why") or "")
        if m:  # nothing renews a figure that was read once: delegate keeps resting the account on it
            days = int(m.group(2))
            paced = " (at most an occasional paced run)" if x["verdict"] == "hold" else ""
            out.append((x["target"], f"delegate holds it back{paced} on a budget figure {days} day{'' if days == 1 else 's'} "
                        f"old (read by {m.group(1)}); no newer reading has been recorded, so it stays judged on that "
                        "figure until one is or the budget resets"))
        live = [e for e in (banked or {}).get(x["target"], []) if not isinstance(e, str) and e["expires"] > now]
        if live and x["verdict"] in ("blocked", "reserved"):  # a reset that expires is a reason to spend: say it when nothing is
            n, soonest = sum(e["count"] for e in live), live[0]["expires"]
            out.append((x["target"], f"{n} banked reset{'s' if n != 1 else ''} expire{'' if n != 1 else 's'} "
                        f"{local_reset(soonest, now)} (in {span(soonest - now)}) but delegate is not sending it work "
                        f"now, so they are lost unless used. {summary(x, now)}"
                        + ("  << ACT NOW" if soonest - now < timedelta(days=2) else "")))
        long = [j for j in judged[x["target"]] if not b.is_short(j["pool"], x["pools"])]
        usable = x["verdict"] in GOOD and (not route or (route["state"] == "ok" and not route.get("held")))
        if usable and long and all(j["state"] == "unstarted" for j in long):
            out.append((x["target"], "nothing used at all: send work to start the quota windows"))
        for j in judged[x["target"]]:
            p = j["pool"]
            if loud_idle(x, j, judged, live):
                out.append((x["target"], f"{j['name']}: nothing used in this window and it refills "
                            f"{local_reset(p.reset, now)} (in {span(p.reset - now)}); unused room is lost then  << ACT NOW"))
            if j["state"] not in ("lapsing", "behind"):
                continue
            held = f"; delegate is not using it now: {route['why']}" if route and route["state"] != "ok" else ""
            remaining = p.reset - now
            when = f"{local_reset(p.reset, now)} (in {span(remaining)})"
            if j["state"] == "lapsing":
                detail = f"will lapse: {j['pacing']['detail']} at {when}"
            elif limit := b.spending_limit(p, x["pools"], now) or p.model and next(
                    (q for q in x["pools"] if not q.model and b.same_scope(p, q) and q.left is not None and q.left < 1
                     and q.reset and q.reset >= p.reset), None):  # the account's own week, as long as the model's
                resume = f"resets {local_reset(limit.reset, now)} (in {span(limit.reset - now)})" if limit.reset else "refills"
                detail = f"behind: use can resume when the {window_name(limit, b)} window {resume}"
            else:
                rate = f"about {p.left / (remaining / b.DAY):.0f}% a day to " if remaining >= b.DAY else ""
                detail = f"behind: {rate}catch up before {when}"
            out.append((x["target"], f"{j['name']}: {detail}" + held))
    return sorted(out, key=lambda a: (": will lapse:" not in a[1], "<< " not in a[1]))


FEEDBACK_LINE = 'Does this look wrong, or differ from what delegate does? Report it: tk feedback "what you saw"'


def render(accounts, unauth, now, profile, caller, b, color=False, width=100, banked=None, facts=None, models=None,
           decision=None, ratios=None):
    """-> the text of the default `delegate tokens` view. banked: {target: [text, ...]} of declared resets. decision: what
    delegate-cli's explain() says `run` would do now: each account's line and the closing summary come from it, not from here."""
    banked = banked or {}
    models = models or {}
    facts = facts or {}

    def paint(text, code):
        return f"\033[{code}m{text}\033[0m" if color and code else text

    full = width >= 92
    judged = {x["target"]: judge_account(x, b, now, (ratios or {}).get(x["target"]), facts.get(x["target"]))
              for x in accounts}
    decision = decision or {}
    routes = decision.get("accounts", {})
    has_decision = "summary" in decision
    local = now.astimezone()
    lines = [paint(ln, BOLD) for ln in wrap_words(
        f"Token use against target pace - {profile} machine, {local:%a %d %b %H:%M %Z}", width)]
    lines += [paint(ln, DIM) for ln in wrap_words(
        "Target pace accounts for how much the remaining windows can spend. Red shows quota that can no longer be used.", width)]
    if full:
        lines.append(paint("  Bar:  = used so far    | target pace    - not used yet", DIM))
    warn = attention(accounts, unauth, judged, now, b=b, banked=banked, routes=routes)
    if warn:
        lines += ["", paint("NEEDS ACTION", BOLD)]
        for target, why in warn:
            wrapped = wrap_words(f"{target}: {why}", width - 4)
            code = PACE_COLORS["bad"] if ": will lapse:" in why else YELLOW
            lines += [paint(("  ! " if i == 0 else "    ") + ln, code) for i, ln in enumerate(wrapped)]
    lines.append("")
    nw = max([len(j["name"]) for js in judged.values() for j in js] + [6])
    for x in accounts:
        verdict = x["verdict"]
        mark = " (this session)" if x["target"] == caller else ""
        text = ("Not read this time: the machine was busy and the reading timed out; run it again."
                if busy(verdict) else summary(x, now))
        route = routes.get(x["target"])  # the one decision `delegate run` takes, for this account
        held = route and route["state"]
        if held in ("busy", "no", "left out") and text.startswith(("Available", "Use it")):
            text = "Has quota left (the reading is fine)."  # the delegate line below says why a run will not use it now
        elif held == "ok" and text.startswith(("Could not be read", "Not used")):
            text = "No usable reading yet."  # a run reads it first, as the delegate line says
        head = wrap_words(f"{x['target']}{mark}  {text}", width, subsequent_indent="    ")
        live = [e for e in banked.get(x["target"], []) if not isinstance(e, str) and e["expires"] > now]
        pace = b.account_pacing((j["pool"], j.get("pacing")) for j in judged[x["target"]])
        code = PACE_COLORS[pace["level"]] if pace else BOLD if verdict in GOOD else DIM
        if code == GREEN and (verdict not in GOOD or route and held != "ok"):
            code = DIM
        lines += [paint(ln, code) for ln in head]
        if route:
            lines += [paint(ln, GREEN if held == "ok" else YELLOW) for ln in wrap_words(
                f"    delegate: {b.ROUTE_WORDS[held]}: {route['why']}", width, subsequent_indent="      ")]
            if route.get("audit"):
                lines += [paint(ln, YELLOW) for ln in wrap_words(
                    f"    but a big audit would not start: {route['audit']}", width, subsequent_indent="      ")]
        if b.TARGETS[x["target"]].tool == "claude" and x["pools"] and not any(
                p.window <= b.H5 for p in x["pools"] if p.model is None):
            lines.append(paint(five_hour_note(facts.get(x["target"]), now)[:width], DIM))
        if not judged[x["target"]]:
            lines.append(paint("    no usage windows reported" if not busy(verdict) else "    (no figures this time)", DIM))
        for j in judged[x["target"]]:
            p = j["pool"]
            word, col = status_of(j)
            if j["state"] == "unstarted":  # the clock starts at the first use: there is no even-spend point yet
                j = {**j, "target": None}
            reset = f"resets {local_reset(p.reset, now)} (in {span(p.reset - now)})" if p.reset else "reset unknown"
            nums = f"{'used %.0f%%' % j['used']:<12}" if j["used"] is not None else " " * 12
            nums += f"{'target %.0f%%' % j['target']:<12}" if j["target"] is not None else " " * 12
            drawing = (bar(j["used"], j["target"]) + "  ") if full and j["target"] is not None else " " * (BAR + 2) if full else ""
            plain = f"    {j['name']:<{nw}}  {drawing}{nums}"
            if j["state"] == "lapsing" or loud_idle(x, j, judged, live):
                code = col if j["state"] == "lapsing" else YELLOW + ";" + BOLD
                lines.append(paint((plain + f"{word:<13}{reset}")[:width], code))
            elif len(plain) + 13 + len(reset) > width:
                lines.append((plain + f"{word:<13}{reset}")[:width])
            else:
                lines.append(plain + paint(f"{word:<13}", col) + reset)
        for j in judged[x["target"]]:  # ahead and empty well before the reset: said once, as information
            if j.get("out_at"):
                lines.append(paint(f"    {j['name']}: at this pace it empties about {local_reset(j['out_at'], now)}, "
                                   f"before the {local_reset(j['pool'].reset, now)} reset"[:width], CYAN))
        lines += [paint(ln, DIM) for ln in models_lines(models.get(x["target"]), width)]
        for e in banked.get(x["target"], []):
            text = e if isinstance(e, str) else banked_line(e, now)
            code = DIM if not isinstance(e, str) and e["expires"] <= now else CYAN
            lines += [paint(("    " if i == 0 else "      ") + ln, code) for i, ln in enumerate(wrap_words(text, width - 6))]
    if models:
        lines += [""] + [paint(ln, DIM) for ln in wrap_words(
            "Models: an agent picks how demanding the job is (lookup, review or audit), not a model; each account turns "
            "that into its own model. Setting DELEGATE_MODEL forces one model, but only when every account in the run "
            "is the same CLI and model family (the others ignore it). A model an account refuses, or a work account's budget cap, falls back to the next one down.", width)]
    if has_decision:
        lines += [""] + [paint(ln, BOLD) for ln in wrap_words(decision["summary"], width)]
    key = {"lapsing": "will lapse = some quota can no longer be used before the reset",
           "unknown": "? = usage or reset time unknown",
           "used up": "used up = empty until the reset",
           "on": "on pace = near the target pace",
           "behind": "underused = less used than the target pace asks",
           "ahead": "overused = more used than the target pace, so the account may run down early",
           "idle": "N under on a 5-hour or 1-day window = it refills on its own and room left unused is lost then; it matters when the week is also underused",
           "empty": "blocked = empty until the reset",
           "unstarted": "not started = the window opens at its first use, so no target yet"}
    seen = {"used up" if j["state"] == "empty" and "pacing" not in j else j["state"]
            for js in judged.values() for j in js}
    lines += [paint(ln, DIM) for ln in wrap_words("  ".join(v + "." for k, v in key.items() if k in seen), width)]
    if has_decision:
        lines += [paint(FEEDBACK_LINE, DIM)]
    return "\n".join(lines)
