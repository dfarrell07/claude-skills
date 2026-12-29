#!/usr/bin/env python3
"""Which models a delegated run tries, newest first, so delegation follows new releases without edits here.

    models.py <tool>:<account> [FALLBACK...]          models to try, best first, one line
    models.py --tier <tier> <tool>:<account> [FALLBACK...]   the models a run of that tier tries, best first
    (DELEGATE_VIEW=K in the environment: a panel's K-th lane on the account starts at the K-th different model)
    models.py --record <tool>:<account> <model> ok|denied
    models.py --new                                  models first listed in the last NEW_DAYS days

A run's kind (`delegate run --kind`, KINDS) names a tier (top, balanced, cheap) and an effort. Each target resolves a
tier to a model from its live list, so a new flagship becomes `top` without an edit here; a tier a target lacks takes
the nearest lower one (else the nearest higher), and a refused model falls through to the tiers below it.

- claude: aliases (`sonnet`, `haiku`), which Claude Code resolves to the newest release.
- codex: the account's own list (`codex debug models`, local and instant), in the provider's priority order.
- agy: `agy models` (one list for every agy account): the measured variants (PREFER) of the newest generation that
  has one, then variants not yet measured, which `--new` reports so they can be compared before joining PREFER.

The FALLBACKs (delegate.sh's static list) follow the listed models, minus any the list no longer has. A model the
account refused (codex; agy's errors cannot tell a refusal from a bad effort) is left out for
DENY_DAYS, then tried again, so access granted later is picked up and a new model costs at most one refusal a week;
the last fallback is always kept, so a run never has nothing to try. Another person's account gets nothing in a
scheduled call. Any failure prints the fallbacks.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager

sys.dont_write_bytecode = True  # no __pycache__ in the skill's directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import budget  # noqa: E402
from limits import knob  # noqa: E402

HOME = os.path.expanduser("~")
STATE = f"{HOME}/.cache/delegate/models.json"
LIST_TTL = knob("LIST_TTL", 6 * 3600, 60, 604800,
    "seconds a model list is reused")  # seconds a model list is reused
FAIL_TTL = knob("FAIL_TTL", 600, 10, 86400,
    "seconds before a failed model listing is tried again")  # seconds before a failed listing is tried again
LIST_TIMEOUT = knob("LIST_TIMEOUT", 10, 2, 120,
    "seconds a model listing may take")
DENY_DAYS = 7
NEW_DAYS = 7
MAX = knob("MAX", 2, 1, 10,
    "newest listed models tried per run (each refusal costs up to about 25 s)")  # newest listed models per run (each refusal costs up to about 25 s)

CLAUDE = {"personal": ["sonnet"], "personal2": ["sonnet"], "work": ["sonnet", "haiku"]}  # legacy (no kind) order
TIERS = ["cheap", "balanced", "top"]  # low to high
KINDS = {  # kind: (tier, effort, what it is for): the one table a run's model and effort come from
    "lookup": ("cheap", "low", "find or summarize: where X is, what a file does"),
    "review": ("balanced", "medium", "a second opinion or a diff review (the usual case)"),
    "audit": ("top", "high", "a security review, hard debugging, release gating"),
}
CLAUDE_TIER = {"top": "opus", "balanced": "sonnet", "cheap": "haiku"}  # aliases: Claude Code resolves the newest release
# Older releases a panel's repeat slots may use on a personal Claude account (probed 2026-12-29: each answered). The
# aliases above are the newest; these are explicit ids of the releases before it. A retired id fails and the lane
# falls through to the next model, so a stale entry costs one failed try, not a lane.
CLAUDE_OLDER = {"opus": ("claude-opus-5-5", "claude-opus-4-7", "claude-opus-4-6", "claude-opus-4-5"),
                "sonnet": ("claude-sonnet-5-5", "claude-sonnet-4-6"), "haiku": ()}
AGY_TIER = {"top": "neon", "balanced": "hydrogen", "cheap": "carbon"}  # PREFER's order
AGY_CLAUDE_TIER = {"top": "opus", "balanced": "sonnet", "cheap": "haiku"}
CODEX_NAME = {"balanced": "sol", "cheap": "luna"}  # tier names; the top is the provider's own flagship
def lapsing(target):
    """delegate-cli sets this only for a shared account whose week lapses (budget.shared_assess): no cap on its tier."""
    return os.environ.get("DELEGATE_SHARED_LAPSE") == "1" and budget.TARGETS[target].shared


def cap_of(target):
    """The highest tier a target's runs may take: a free or shared account's cap, a work account's limit while the shared
    work budget's phase sets one (budget.work_tier_cap), whichever is lower."""
    caps = [c for c in (None if lapsing(target) else CAP.get(target), budget.work_tier_cap(target)) if c]
    return min(caps, key=TIERS.index) if caps else None


CAP = {"codex:personal": "balanced", "claude:personal2": "balanced",
       "codex:personal2": "balanced"}  # a free or shared account never takes top
MONTHLY = ("claude:work",)  # a refused model stays refused until the 1st of next month (its quota is monthly)
# Gemini variants, best first, from measurement (references/models.md). One not listed here is never put first: a
# new generation's cheap tier must not displace the measured best.
PREFER = ["neon", "hydrogen", "carbon"]
# Codex lists by its UI default (a fast tier first), not by capability. Delegated work is mostly reviews and audits, so
# the model the provider describes as its most capable goes first: that label moves to each new flagship, whatever its
# tier is called; the rest keep the provider's order. Without the label, CODEX_PREFER tiers lead.
FLAGSHIP = re.compile(r"\bmost capable\b", re.I)
NOT_FLAGSHIP = re.compile(r"\b(small|smaller|mini|nano|lite|fast|faster|efficient|cheap|cheaper)\b", re.I)
CODEX_PREFER = ["astra"]
CODEX_TIER = re.compile(r"^gpt-([\d.]+)-([a-z]+)$")
CODEX_HOME = {"work": ".codex", "personal": ".codex-personal", "personal2": ".codex-personal2"}
AGY_CLAUDE = re.compile(r"^((?:claude-)([a-z]+)-(\d+(?:-\d+)*))(?:-(?:low|medium|high|xhigh|max))?$")
CLAUDE_TIERS = ["opus", "sonnet", "haiku"]
GEMINI = re.compile(r"^gemini-(\d+(?:\.\d+)?)-([a-z]+)$")


def load():
    try:
        with open(STATE) as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


@contextmanager
def updating():
    """The state, locked and re-read, saved on exit: parallel runs never overwrite each other's records."""
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(f"{STATE}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        s = load()
        yield s
        tmp = f"{STATE}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(s, f, indent=1)
        os.replace(tmp, STATE)


def run(cmd, env=None):
    """stdout of a command that exits 0, within LIST_TIMEOUT: past that its whole process group is killed (an npm
    wrapper's child would keep the pipe open, and `communicate` with it)."""
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=budget.child_env(env), start_new_session=True)
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=LIST_TIMEOUT)
    except subprocess.TimeoutExpired:
        budget.kill_group(proc)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:  # something outside the group still holds the pipes: give up on them
            pass
        return None
    finally:
        budget.kill_group(proc)  # what the command left behind
    return out if proc.returncode == 0 else None


def codex_list(account):
    out = run(["codex", "debug", "models"], {"CODEX_HOME": f"{HOME}/{CODEX_HOME[account]}"})
    try:
        ms = [m for m in json.loads(out)["models"] if m.get("visibility") == "list" and m.get("slug")]
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    return codex_rank(sorted(ms, key=lambda m: m.get("priority", 99)))


def codex_rank(ms):
    """`codex debug models` entries (provider order) -> slugs: the one described as most capable first, then the rest
    in the provider's order (newest first), so a panel's second Codex slot gets the newest fast model, not an old
    flagship ("most capable small model" is not one). With no such label, a CODEX_PREFER tier of the provider's first
    model's generation leads instead."""
    def flagship(m):
        d = str(m.get("description") or "")
        return bool(FLAGSHIP.search(d)) and not NOT_FLAGSHIP.search(d)
    flag = [flagship(m) for m in ms]
    first = CODEX_TIER.match(ms[0]["slug"]) if ms else None

    def key(i_m):
        i, m = i_m
        if any(flag):
            return (not flag[i], i)
        tier = CODEX_TIER.match(m["slug"])  # a preferred tier leads only in the provider's newest generation
        return (not (tier and first and tier.group(1) == first.group(1) and tier.group(2) in CODEX_PREFER), i)
    return [m["slug"] for _, m in sorted(enumerate(ms), key=key)]


def agy_ids(text):
    """`agy models` lines -> Gemini base names (effort suffix dropped): measured variants, newest generation first,
    in PREFER order; then the rest, newest generation first."""
    seen = []
    for line in text.splitlines():
        base = re.sub(r"-(low|medium|high|xhigh)$", "", line.split("\t")[0].strip())
        if GEMINI.match(base) and base not in seen:
            seen.append(base)

    def key(base):
        gen, name = GEMINI.match(base).groups()
        known = name in PREFER
        return (not known, -float(gen), PREFER.index(name) if known else 0, seen.index(base))
    return sorted(seen, key=key)


_AGY_TEXT = []  # this process's one `agy models` answer (None: it failed), shared by the agy and agy-claude lists


def agy_text():
    """`agy models` of the default login (its credentials are in the keyring; the command takes no --gemini_dir),
    asked once per process: the agy and agy-claude lists read the same output, and a hung one is not waited on twice."""
    if not _AGY_TEXT:
        try:
            env = budget.agy_env("personal")  # never a browser, even when logged out
            _AGY_TEXT.append(run(["agy", "models"], env))
        except RuntimeError:
            _AGY_TEXT.append(None)
    return _AGY_TEXT[0]


def agy_list():
    """The default login's list. Every agy account is offered the same Gemini models, and the fallbacks cover one that
    is not."""
    out = agy_text()
    return (agy_ids(out) or None) if out else None


def agy_claude_ids(text):
    """`agy models` lines -> its Claude models (effort suffix dropped): Opus first, then Sonnet, then the rest, newest
    version first within each, so a new Opus is adopted without an edit."""
    bases = []
    for line in text.splitlines():
        m = AGY_CLAUDE.match(line.split("\t")[0].strip())
        if m and m.group(1) not in bases:
            bases.append(m.group(1))

    def key(b):
        m = AGY_CLAUDE.match(b)
        tier, ver = m.group(2), tuple(int(x) for x in m.group(3).split("-"))
        return (CLAUDE_TIERS.index(tier) if tier in CLAUDE_TIERS else len(CLAUDE_TIERS), tuple(-v for v in ver))
    return sorted(bases, key=key)


def agy_claude_list():
    out = agy_text()
    return (agy_claude_ids(out) or None) if out else None


RANK = 2  # bump when a ranking changes: lists cached under another ranking are listed again at once


def listed(tool, account, now):
    if tool == "claude":
        return CLAUDE.get(account)
    if account == "personal2" and budget.scheduled():
        return None  # another person's account: a scheduled call never lists it, whoever asks
    key = tool if tool in ("agy", "agy-claude") else f"{tool}:{account}"
    cached = load().get("lists", {}).get(key)
    if cached and cached.get("rank") == RANK and now - cached.get("at", 0) < (LIST_TTL if cached.get("models")
                                                                             else FAIL_TTL):
        return cached.get("models")
    got = codex_list(account) if tool == "codex" and account in CODEX_HOME else agy_list() if tool == "agy" else \
        agy_claude_list() if tool == "agy-claude" else None
    with updating() as s:  # a failed listing is cached too, briefly, so a hung CLI does not delay every run
        stored = s.get("lists", {}).get(key) or {}
        if not got and stored.get("models") and stored.get("rank") == RANK and stored.get("at", 0) >= now - LIST_TTL:
            return stored["models"]  # a parallel run listed it meanwhile: keep that
        s.setdefault("lists", {})[key] = {"at": now, "models": got or [], "rank": RANK}
        if got:
            old = set(s.get("seen", {}).get(key, []))
            if old:  # the first listing is the baseline, not news
                new = s.setdefault("new", {}).setdefault(key, {})
                for m in got:
                    if m not in old:
                        new.setdefault(m, now)
            s.setdefault("seen", {})[key] = sorted(old | set(got))
    return got


def fill(found):
    """{tier: model or None} -> every tier with a model: a missing one takes the nearest lower tier's, else the nearest
    higher one's."""
    out = {}
    for i, t in enumerate(TIERS):
        order = sorted(range(len(TIERS)), key=lambda j: (abs(j - i), j > i))  # nearest first, lower before higher
        out[t] = next((found[TIERS[j]] for j in order if found.get(TIERS[j])), None)
    return out


def tier_models(target, now=None):
    """-> {tier: model} for a target, or {} when its list is unknown (the static fallbacks then apply)."""
    now = now or time.time()
    tool, account = target.split(":", 1)
    if tool == "claude":
        found = dict(CLAUDE_TIER)
    else:
        try:
            got = listed(tool, account, now) or []
        except OSError:
            got = []
        if not got:
            return {}
        if tool == "codex":
            def named(n):
                return next((m for m in got if (CODEX_TIER.match(m) or [0, 0, ""])[2] == n), None)
            found = {"top": got[0], "balanced": named(CODEX_NAME["balanced"]), "cheap": named(CODEX_NAME["cheap"])}
        elif tool == "agy":
            found = {t: next((m for m in got if GEMINI.match(m) and GEMINI.match(m).group(2) == n), None)
                     for t, n in AGY_TIER.items()}
        else:  # agy-claude
            found = {t: next((m for m in got if (AGY_CLAUDE.match(m) or [0, 0, ""])[2] == n), None)
                     for t, n in AGY_CLAUDE_TIER.items()}
    out = fill(found)
    cap = cap_of(target)
    if cap and out.get(cap):
        for t in TIERS[TIERS.index(cap) + 1:]:
            out[t] = out[cap]
    return out


def refused(target, model, now):
    """Whether the account refused `model` and the refusal still stands: a week for most, to the month's end for a
    monthly quota."""
    at = load().get("denied", {}).get(target, {}).get(model)
    if at is None:
        return False
    if target in MONTHLY:
        from datetime import datetime
        return now < budget.next_month(datetime.fromtimestamp(at).astimezone()).timestamp()
    return now - at <= DENY_DAYS * 86400


def tier_chain(target, tier, fallbacks=(), now=None):
    """The models a run of `tier` tries on `target`, best first: the tier's model, then the tiers below it, each only
    once and not while refused. No list known: the static fallbacks. Not empty unless the account is not usable here
    (another person's, in a scheduled call); a list with no recognised model names gives [], and delegate.sh then uses
    its static list."""
    now = now or time.time()
    if not budget.available(target):
        return []  # another person's account: never for a timer's call
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier}")
    by = tier_models(target, now)
    if not by:
        return candidates(target, fallbacks, now)
    top = TIERS.index(tier)
    cap = cap_of(target)
    if cap:
        top = min(top, TIERS.index(cap))
    chain = []
    for t in reversed(TIERS[:top + 1]):
        if by.get(t) and by[t] not in chain:
            chain.append(by[t])
    live = [m for m in chain if not refused(target, m, now)]
    return live or chain[-1:]  # never nothing to try: the lowest tier is tried even when refused


def older_models(target, model, now=None):
    """Earlier releases of the same tier name as `model` on this account (claude-opus-5-5 for opus, gpt-6.2-astra for
    gpt-6.3-astra), newest first: what a panel's repeat slots use for a view that differs from the first's. A shared or
    work account has none: a repeat there is the same model."""
    now = now or time.time()
    tool, account = target.split(":", 1)
    if budget.TARGETS[target].other or budget.TARGETS[target].group == "work":
        return []
    if tool == "claude":
        return [m for m in CLAUDE_OLDER.get(model, ()) if not refused(target, m, now)]
    got = listed(tool, account, now) or []
    pat = {"codex": CODEX_TIER, "agy": GEMINI, "agy-claude": AGY_CLAUDE}.get(tool)
    me = pat.match(model) if pat else None
    if not me:
        return []
    name = me.group(2)
    return [m for m in got if m != model and (pat.match(m) or [0, 0, None])[2] == name and not refused(target, m, now)]


def view_chain(target, tier, view=0, fallbacks=(), now=None):
    """tier_chain, for the panel slot `view` (0: the first lane on this account, 1: the second, ...). The first lane
    gets the tier's best model; a later one starts at the next model that differs from the earlier ones: the same
    tier's older releases first, then the tier below (never the cheap tier, unless that is the kind's own: a weak model
    is no second opinion). The models it passes over stay at the end as fallbacks."""
    chain = tier_chain(target, tier, fallbacks, now)
    if not view or not chain or budget.TARGETS[target].other or budget.TARGETS[target].group == "work":
        return chain
    try:
        cheap = tier_models(target, now).get("cheap") if tier != "cheap" else None
        views = [chain[0]] + [m for m in older_models(target, chain[0], now) if m not in chain] \
            + [m for m in chain[1:2] if m != cheap]
    except OSError:
        return chain
    k = view % len(views)
    return views[k:] + views[:k] + [m for m in chain if m not in views]


def model_tier(target, model):
    """The tier a model belongs to on a work account: Claude by alias or id, Codex by its name (luna, sol, else the
    flagship). Anything unrecognised counts as top, so a limit never lets an unknown model through."""
    if target.startswith("claude:"):
        low = model.lower()
        return next((t for t, alias in CLAUDE_TIER.items() if alias in low), "top")
    found = CODEX_TIER.match(model)
    named = {v: k for k, v in CODEX_NAME.items()}
    return named.get(found.group(2), "top") if found else "top"


def work_allow(target, models):
    """The models that fit the work budget's tier limit on this account (all of them without one)."""
    cap = budget.work_tier_cap(target)
    return list(models) if not cap else [x for x in models if TIERS.index(model_tier(target, x)) <= TIERS.index(cap)]


def quota_spent(target, now=None, tier="balanced"):
    """True for a monthly-quota account (claude:work) whose `tier` model is refused until the month ends, so only
    its cheapest still answers: it must not take work that needs more. Reviews ask for the balanced model, audits
    the top one (refused Sonnet alone does not spend an Opus that may still answer)."""
    now = now or time.time()
    if target not in MONTHLY:
        return False
    by = tier_models(target, now)
    return bool(by) and by["cheap"] != by[tier] and tier_chain(target, tier, (), now) == [by["cheap"]]


def matrix(targets, now=None):
    """-> [(target, {kind: (model, effort)})]: what each kind runs as on each target, as a run would pick it now."""
    now = now or time.time()
    out = []
    for target in targets:
        row = {}
        for kind, (tier, effort, _) in KINDS.items():
            chain = tier_chain(target, tier, (), now)
            spent = quota_spent(target, now, tier=tier)  # an audit never runs on the post-quota model: show nothing
            row[kind] = (chain[0] if chain and not (spent and tier == "top") else None, effort)
        out.append((target, row))
    return out


def candidates(target, fallbacks=(), now=None):
    now = now or time.time()
    tool, account = target.split(":", 1)
    if not budget.available(target):
        return []  # another person's account: never for a timer's call
    try:
        got = listed(tool, account, now) or []
    except OSError:
        got = []
    s = load()
    denied = s.get("denied", {}).get(target, {}) if tool == "codex" else {}  # only codex refusals are recorded

    def live(m):
        return m not in denied or now - denied[m] > DENY_DAYS * 86400
    good = s.get("good", {}).get(target)
    out = [m for m in got if live(m)][:MAX]
    if good in got and live(good) and good not in out:
        out.append(good)  # the last model that answered
    # A fallback the account no longer lists (a retired model) is left out when its list is known.
    out += [m for m in fallbacks if live(m) and m not in out and (not got or tool == "claude" or m in got)]
    if fallbacks and fallbacks[-1] not in out:
        out.append(fallbacks[-1])  # never nothing to try
    return out


def record(target, model, outcome, now=None):
    with updating() as s:
        first = s.setdefault("first", {}).setdefault(target, {})
        if model and model not in first:  # the first run of a model, kept once: when and whether it answered
            first[model] = {"at": now or time.time(), "outcome": outcome}
        if outcome == "ok":
            s.setdefault("good", {})[target] = model
            s.get("denied", {}).get(target, {}).pop(model, None)
        else:
            s.setdefault("denied", {}).setdefault(target, {})[model] = now or time.time()


def fresh_news(now=None):
    """{target: [model]} first listed in the last NEW_DAYS days."""
    now = now or time.time()
    s, out = load(), {}
    for target, ms in s.get("new", {}).items():
        # a model that has run once is no longer news. agy lists are kept per tool, runs per target ("agy:personal")
        seen = {m for t, runs in s.get("first", {}).items() if target in (t, t.split(":")[0]) for m in runs}
        recent = [m for m, at in ms.items() if now - at < NEW_DAYS * 86400 and m not in seen]
        if recent:
            out[target] = recent
    return out


def main(argv):
    if argv[:1] == ["--record"] and len(argv) == 4 and argv[3] in ("ok", "denied"):
        record(*argv[1:])
    elif argv[:1] == ["--tier"] and len(argv) >= 3 and ":" in argv[2]:
        try:
            view = os.environ.get("DELEGATE_VIEW", "")  # the panel slot on this account (delegate-cli sets it)
            print(" ".join(view_chain(argv[2], argv[1], int(view) if view.isdigit() else 0, argv[3:])))
        except (OSError, ValueError):
            print(" ".join(argv[3:]))
    elif argv[:1] == ["--work-cap"] and len(argv) == 2:
        print(budget.work_tier_cap(argv[1]) or "")
    elif argv[:1] == ["--work-allow"] and len(argv) >= 2:
        print(" ".join(work_allow(argv[1], argv[2:])))
    elif argv == ["--new"]:
        for target, ms in fresh_news().items():
            print(f"{target}: {' '.join(ms)}")
    elif argv and ":" in argv[0] and not argv[0].startswith("-"):
        try:
            print(" ".join(candidates(argv[0], argv[1:])))
        except (OSError, ValueError):
            print(" ".join(argv[1:]))  # state trouble never stops a run
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as e:
        sys.exit(f"models.py: {e}")  # nonzero: for delegate.sh, printing nothing means "no work tier limit"
