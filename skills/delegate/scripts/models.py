#!/usr/bin/env python3
"""Which models a delegated run tries, newest first, so delegation follows new releases without edits here.

    models.py <tool>:<account>                       candidate models, best first, one line
    models.py --record <tool>:<account> <model> ok|denied
    models.py --new                                  models first listed in the last NEW_DAYS days

- claude: aliases (`sonnet`, `haiku`), which Claude Code resolves to the newest release.
- codex: the account's own list (`codex debug models`, local and instant), in the provider's priority order.
- agy: `agy models` (one list for every agy account); the newest Gemini generation first, in the measured order of its variants (PREFER).

A model the account refuses is remembered for DENY_DAYS and skipped, then tried again, so a model the account gains
access to later is adopted, and a new top model costs one refusal a week at most. Shared accounts never come here:
delegate.sh gives them fixed cheap defaults. Any failure prints nothing, and delegate.sh uses its static list.
"""
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import budget  # noqa: E402

HOME = os.path.expanduser("~")
STATE = f"{HOME}/.cache/delegate/models.json"
LIST_TTL = 6 * 3600  # seconds a model list is reused
DENY_DAYS = 7
NEW_DAYS = 7
MAX = 2  # newest listed models per run (each refusal costs up to about 25 s); delegate.sh adds its fallbacks

CLAUDE = {"personal": ["sonnet"], "work": ["haiku"]}  # work: the org's Vertex allow-list has haiku only
# Gemini variants within one generation, best first, from measurement (references/models.md). A variant not
# listed here comes after these, and `--new` reports it so it can be measured.
PREFER = ["neon", "hydrogen", "carbon"]
CODEX_HOME = {"work": ".codex", "personal": ".codex-personal", "personal2": ".codex-personal2"}
GEMINI = re.compile(r"^gemini-(\d+(?:\.\d+)?)-([a-z]+)$")


def load():
    try:
        with open(STATE) as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def save(s):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = f"{STATE}.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, STATE)


def run(cmd, env=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
                           env=budget.child_env(env))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def codex_list(account):
    out = run(["codex", "debug", "models"], {"CODEX_HOME": f"{HOME}/{CODEX_HOME[account]}"})
    try:
        ms = [m for m in json.loads(out)["models"] if m.get("visibility") == "list" and m.get("slug")]
    except (TypeError, ValueError, KeyError):
        return None
    return [m["slug"] for m in sorted(ms, key=lambda m: m.get("priority", 99))]


def agy_ids(text):
    """`agy models` lines -> Gemini base names (effort suffix dropped), newest generation first, PREFER order."""
    seen = []
    for line in text.splitlines():
        mid = line.split("\t")[0].strip()
        base = re.sub(r"-(low|medium|high|xhigh)$", "", mid)
        if GEMINI.match(base) and base not in seen:
            seen.append(base)

    def key(base):
        gen, name = GEMINI.match(base).groups()
        return (-float(gen), PREFER.index(name) if name in PREFER else len(PREFER), seen.index(base))
    return sorted(seen, key=key)


def agy_list():
    """The default login's list (its credentials are in the keyring; `agy models` takes no --gemini_dir). Every agy
    account is offered the same Gemini models, and the fallback covers one that is not."""
    try:
        env = budget.agy_env("personal")  # never a browser, even when logged out
    except RuntimeError:
        return None
    out = run(["agy", "models"], env)
    return agy_ids(out) if out else None


def listed(tool, account, s, now):
    key = "agy" if tool == "agy" else f"{tool}:{account}"
    if tool == "claude":
        return CLAUDE.get(account)
    cached = s.get("lists", {}).get(key)
    if cached and now - cached.get("at", 0) < LIST_TTL:
        return cached["models"]
    got = codex_list(account) if tool == "codex" and account in CODEX_HOME else agy_list() if tool == "agy" else None
    if got:
        old = set(s.get("seen", {}).get(key, []))
        if old:  # the first listing is the baseline, not news
            new = s.setdefault("new", {}).setdefault(key, {})
            for m in got:
                if m not in old:
                    new.setdefault(m, now)
        s.setdefault("seen", {})[key] = sorted(old | set(got))
        s.setdefault("lists", {})[key] = {"at": now, "models": got}
        save(s)
    return got


def candidates(target, now=None):
    now = now or time.time()
    tool, account = target.split(":", 1)
    s = load()
    got = listed(tool, account, s, now)
    if not got:
        return []
    denied = s.get("denied", {}).get(target, {})
    live = [m for m in got if m not in denied or now - denied[m] > DENY_DAYS * 86400]
    good = s.get("good", {}).get(target)
    out = live[:MAX - 1] if good in live else live[:MAX]
    if good in live and good not in out:
        out.append(good)  # the last model that answered stays as the fallback
    return out


def record(target, model, outcome, now=None):
    s = load()
    if outcome == "ok":
        s.setdefault("good", {})[target] = model
        s.get("denied", {}).get(target, {}).pop(model, None)
    else:
        s.setdefault("denied", {}).setdefault(target, {})[model] = now or time.time()
    save(s)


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
    elif len(argv) == 1 and ":" in argv[0]:
        print(" ".join(candidates(argv[0])))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as e:  # state trouble never stops a run: delegate.sh falls back to its own list
        print(f"models.py: {e}", file=sys.stderr)
