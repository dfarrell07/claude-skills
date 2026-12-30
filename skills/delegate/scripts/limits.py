#!/usr/bin/env python3
"""Delegate's tunable limits: concurrency, pacing lines, timeouts, cache lifetimes and caps.

Every number below is a knob with a default and a range. A value comes from, first found:
  1. the environment: DELEGATE_LIMIT_<NAME>=value (one process tree, e.g. a scheduled job)
  2. the file $DELEGATE_LIMITS_FILE, else ~/.config/delegate/limits.json (a JSON object: {"NAME": value})
  3. the default in code.
A value outside its range, or of the wrong type, is ignored (the next source stands) and named once on stderr.
The ranges keep the agreements with another account's owner: the margin kept for them cannot go below 5%, the shared
caps (timeouts, dollars) can only go down, and the lapse window cannot be longer than 36 hours.

Usage: limits.py list [--json] | get NAME | set NAME VALUE | reset NAME | shell | markdown
(`delegate limits ...` runs the same.) `shell` prints the timeouts and caps delegate.sh reads, as assignments.
Knobs are read when a command starts; a change applies to the next command, not to runs already going.
"""
import json
import math
import os
import sys
import tempfile
from dataclasses import dataclass


if __name__ == "__main__":
    sys.modules["limits"] = sys.modules["__main__"]  # budget.py's `from limits import knob` shares these tables


@dataclass(frozen=True)
class Knob:
    name: str
    default: object
    lo: object
    hi: object
    doc: str


KNOBS = {}
PROBLEMS = set()


def path():
    return os.environ.get("DELEGATE_LIMITS_FILE") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "delegate", "limits.json")


def decode_int(digits):
    """int(), but a float (infinity, then refused) past the length int() accepts: its ValueError would drop the whole file."""
    return int(digits) if len(digits) < 100 else float(digits)


def file_values(strict=False):
    """The file's values; a missing or broken file is none. With `strict`, for a caller about to rewrite the file, a
    broken one raises ValueError instead."""
    if not strict and path() == os.devnull:
        return {}
    try:
        with open(path()) as f:
            v = json.load(f, parse_int=decode_int)
        if isinstance(v, dict):
            return v
        why = "it is not a JSON object"
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        why = e
    if strict:
        raise ValueError(why)
    if (path(), "file") not in PROBLEMS:  # every knob would fall back to its default without a word: a lowered cap loosens
        PROBLEMS.add((path(), "file"))
        print(f"delegate: ignoring {path()}: {why}; its values are ignored", file=sys.stderr)
    return {}


def parse(k, raw):
    """-> the value of knob k from raw (a string or a JSON value), or raises ValueError saying why not."""
    if isinstance(raw, bool):
        raise ValueError("not a number")
    if isinstance(raw, str):
        try:
            raw = float(raw) if isinstance(k.default, float) else int(raw)
        except ValueError:
            raise ValueError("not a number") from None
    if not isinstance(raw, (int, float)):
        raise ValueError("not a number")
    if isinstance(raw, float) and not math.isfinite(raw):  # int(inf) raises OverflowError, which no caller catches
        raise ValueError("not a number")
    if isinstance(k.default, int) and raw != int(raw):
        raise ValueError("not a whole number")
    if not k.lo <= raw <= k.hi:  # before converting: float() of a huge int overflows too
        raise ValueError(f"outside {k.lo}..{k.hi}")
    return type(k.default)(raw)


def lookup(k, env=None, values=None):
    """-> (value, source) for knob k."""
    env = os.environ if env is None else env
    values = file_values() if values is None else values
    for src, raw in ((f"env DELEGATE_LIMIT_{k.name}", env.get(f"DELEGATE_LIMIT_{k.name}")),
                     (f"file {path()}", values.get(k.name))):
        if raw is None or raw == "":
            continue
        try:
            return parse(k, raw), src
        except ValueError as e:
            if (k.name, src) not in PROBLEMS:
                PROBLEMS.add((k.name, src))
                print(f"delegate: ignoring {k.name}={raw!r} from {src}: {e}", file=sys.stderr)
    return k.default, "default"


def knob(name, default, lo, hi, doc):
    """Register a knob and return its value now."""
    k = Knob(name, default, lo, hi, doc)
    KNOBS[name] = k
    return lookup(k)[0]


# Timeouts and caps of one run (delegate.sh reads these through `shell`).
knob("TIMEOUT_DEFAULT", 1800, 60, 14400, "seconds before an ordinary run is killed (DELEGATE_TIMEOUT sets one run)")
knob("TIMEOUT_AGY", 3000, 60, 14400, "seconds before an agy run is killed: high effort takes about 17 minutes")
knob("TIMEOUT_SHARED", 900, 60, 900, "seconds before a run on another person's account is killed (outside a lapse)")
knob("TIMEOUT_LAPSE", 1800, 60, 1800, "seconds before a run on another person's account is killed in a lapse")
knob("KILL_GRACE", 30, 1, 600, "seconds between the TERM and the KILL of a timed-out run")
knob("MAX_USD_WORK", 3.0, 0.1, 20.0, "dollar cap of one claude:work run (DELEGATE_MAX_USD can only lower it)")
knob("MAX_USD_SHARED", 1.0, 0.1, 1.0, "dollar cap of one run on another person's account")
knob("MAX_USD_LAPSE", 5.0, 0.1, 5.0, "dollar cap of one run on another person's account in a lapse")


def shell():
    """Assignments for delegate.sh (values are numbers, safe to eval)."""
    names = [n for n in KNOBS if n.startswith(("TIMEOUT_", "KILL_GRACE", "MAX_USD_"))]
    return "\n".join(f"LIMIT_{n}={lookup(KNOBS[n])[0]:g}" for n in names)  # 1.0 prints as 1


def load_all():
    """Import every module that registers knobs, so `list` shows them all."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import budget  # noqa: F401
    import models  # noqa: F401
    import resets  # noqa: F401
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("delegate_cli_limits", os.path.join(here, "delegate-cli"))
    spec = importlib.util.spec_from_loader("delegate_cli_limits", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)


def write(values):
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".limits-")
    with os.fdopen(fd, "w") as f:
        json.dump(values, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, p)


def rows():
    values = file_values()
    out = []
    for name in sorted(KNOBS):
        k = KNOBS[name]
        v, src = lookup(k, values=values)
        out.append({"name": name, "value": v, "default": k.default, "min": k.lo, "max": k.hi, "source": src,
                    "doc": k.doc})
    return out


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "shell":
        print(shell())
        return 0
    load_all()
    if cmd in ("set", "reset") and int(os.environ.get("DELEGATE_DEPTH") or 0) >= 1:
        print("delegate: limits cannot be changed inside a delegated run", file=sys.stderr)
        return 2
    if cmd == "markdown":  # the table in references/limits.md
        for x in rows():
            print(f"| `{x['name']}` | {x['default']} | {x['min']}..{x['max']} | {x['doc']} |")
        return 0
    if cmd == "list":
        r = rows()
        if rest == ["--json"]:
            print(json.dumps(r, indent=2))
        else:
            for x in r:
                mark = "" if x["source"] == "default" else f"  [{x['source']}]"
                print(f"{x['name']} = {x['value']}  (default {x['default']}, {x['min']}..{x['max']}){mark}\n    {x['doc']}")
        return 0
    if cmd in ("get", "set", "reset") and rest and rest[0] in KNOBS:
        k = KNOBS[rest[0]]
        if cmd == "get":
            print(lookup(k)[0])
            return 0
        try:
            values = file_values(strict=True)
        except ValueError as e:
            print(f"delegate: {path()} is left as it is: {e}. Fix or remove it, then run this again.", file=sys.stderr)
            return 2
        if cmd == "reset":
            values.pop(k.name, None)
        elif len(rest) == 2:
            try:
                values[k.name] = parse(k, rest[1])
            except ValueError as e:
                print(f"delegate: {k.name}={rest[1]!r}: {e} (allowed {k.lo}..{k.hi})", file=sys.stderr)
                return 2
        else:
            print("usage: set NAME VALUE", file=sys.stderr)
            return 2
        write(values)
        print(f"{k.name} = {lookup(k)[0]}")
        return 0
    if cmd in ("get", "set", "reset") and rest:
        print(f"delegate: no limit named {rest[0]} (see `delegate limits list`)", file=sys.stderr)
        return 2
    print("usage: limits.py list [--json] | get NAME | set NAME VALUE | reset NAME", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
