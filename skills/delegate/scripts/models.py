#!/usr/bin/env python3
"""Which models a delegated run tries, newest first, so delegation follows new releases without edits here.

    models.py <tool>:<account> [FALLBACK...]          models to try, best first, one line
    models.py --record <tool>:<account> <model> ok|denied
    models.py --new                                  models first listed in the last NEW_DAYS days

- claude: aliases (`sonnet`, `haiku`), which Claude Code resolves to the newest release.
- codex: the account's own list (`codex debug models`, local and instant), in the provider's priority order.
- agy: `agy models` (one list for every agy account): the measured variants (PREFER) of the newest generation that
  has one, then variants not yet measured, which `--new` reports so they can be compared before joining PREFER.

The FALLBACKs (delegate.sh's static list) follow the listed models, minus any the list no longer has. A model the
account refused (codex; agy's errors cannot tell a refusal from a bad effort) is left out for
DENY_DAYS, then tried again, so access granted later is picked up and a new model costs at most one refusal a week;
the last fallback is always kept, so a run never has nothing to try. Another person's account on a work machine gets
nothing. Any failure prints the fallbacks.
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

HOME = os.path.expanduser("~")
STATE = f"{HOME}/.cache/delegate/models.json"
LIST_TTL = 6 * 3600  # seconds a model list is reused
FAIL_TTL = 600  # seconds before a failed listing is tried again
LIST_TIMEOUT = 10
DENY_DAYS = 7
NEW_DAYS = 7
MAX = 2  # newest listed models per run (each refusal costs up to about 25 s)

CLAUDE = {"personal": ["sonnet"], "personal2": ["sonnet"], "work": ["haiku"]}  # work: the org's Vertex allow-list has haiku only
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


def candidates(target, fallbacks=(), now=None):
    now = now or time.time()
    tool, account = target.split(":", 1)
    if account == "personal2" and budget.machine_profile() != "personal":
        return []  # another person's account: personal machines only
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
        if outcome == "ok":
            s.setdefault("good", {})[target] = model
            s.get("denied", {}).get(target, {}).pop(model, None)
        else:
            s.setdefault("denied", {}).setdefault(target, {})[model] = now or time.time()


def fresh_news(now=None):
    """{target: [model]} first listed in the last NEW_DAYS days."""
    now = now or time.time()
    out = {}
    for target, ms in load().get("new", {}).items():
        recent = [m for m, at in ms.items() if now - at < NEW_DAYS * 86400]
        if recent:
            out[target] = recent
    return out


def main(argv):
    if argv[:1] == ["--record"] and len(argv) == 4 and argv[3] in ("ok", "denied"):
        record(*argv[1:])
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
        print(f"models.py: {e}", file=sys.stderr)
