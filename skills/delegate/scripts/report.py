"""`delegate report`: where this Claude home's tokens went, for measuring changes to models, compaction and delegation.

Reads only the calling session's own Claude home (CLAUDE_CONFIG_DIR, else ~/.claude) and delegate's own run records.
Cost is priced at API list rates as a relative measure: subscription quota is not published per model, so read the
shares, not the dollars."""
import glob
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

# $ per million tokens: input, output, cache write (5 min; 1-hour writes cost 2x input, added in cost()), cache read
PRICES = {"opus": (4, 20, 5, 0.20), "sonnet": (2, 10, 2.5, 0.10), "haiku": (0.10, 0.50, 0.125, 0.01),
          "fable": (4, 20, 5, 0.20)}
KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
STEERED = "delegate: this "  # the subagent steer's note
REFUSED = "Built-in subagents are off while"


def family(model):
    m = (model or "").lower()
    return next((f for f in PRICES if f in m), "other")


def cost(model, u):
    p = PRICES.get(family(model), PRICES["opus"])
    return sum((u.get(k, 0) or 0) * v for k, v in zip(KEYS, p)) / 1e6 + hour_writes(u) * p[0] * 0.75 / 1e6


def hour_writes(u):
    """Cache writes with the 1-hour lifetime: 2x the input rate, not the 1.25x the 5-minute price in PRICES."""
    c = u.get("cache_creation")
    return (c.get("ephemeral_1h_input_tokens") or 0) if isinstance(c, dict) else 0


def context(u):
    return sum(u.get(k, 0) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def pct(values, q):
    return values[min(len(values) - 1, int(len(values) * q))] if values else 0


def records(path, since):
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            ts = e.get("timestamp")
            if ts and datetime.fromisoformat(ts.replace("Z", "+00:00")) >= since:
                yield e


def text_of(x):
    c = x.get("content")
    return c if isinstance(c, str) else json.dumps(c)


def collect(home, since):
    s = {"spend": defaultdict(float), "turns": Counter(), "model": defaultdict(float), "project": defaultdict(float),
         "parts": defaultdict(float), "ctx": [], "at_message": [], "after_compact": [], "compactions": 0,
         "growth": Counter(), "growth_tool": Counter(), "sub_models": Counter(), "sub_types": Counter(),
         "steered": 0, "refused": 0, "over200": 0.0}
    for path in glob.glob(os.path.join(home, "projects", "*", "**", "*.jsonl"), recursive=True):
        if os.path.getmtime(path) < since.timestamp():
            continue
        kind = "subagent" if f"{os.sep}subagents{os.sep}" in path else "main"
        project = path.split(f"{os.sep}projects{os.sep}")[1].split(os.sep)[0]
        if kind == "subagent":
            meta = path[:-len(".jsonl")] + ".meta.json"
            try:
                with open(meta) as f:
                    m = json.load(f)
                got = m.get("model") or "inherit"
                s["sub_models"][got if got == "inherit" else family(got)] += 1
                s["sub_types"][m.get("agentType") or "?"] += 1
            except (OSError, ValueError):
                pass
        names, pending, compacted = {}, False, False
        for e in records(path, since):
            hook = e.get("attachment") if e.get("type") == "attachment" else None
            if kind == "main" and isinstance(hook, dict) and hook.get("hookEvent") == "PreToolUse" \
                    and hook.get("type") == "hook_success" and str(hook.get("hookName", "")).split(":")[-1] in ("Agent", "Task"):
                try:
                    out = json.loads(hook.get("stdout") or "{}").get("hookSpecificOutput") or {}
                except ValueError:
                    out = {}
                if out.get("permissionDecision") == "deny" and REFUSED in str(out.get("permissionDecisionReason")):
                    s["refused"] += 1
                elif str(out.get("additionalContext", "")).startswith(STEERED) and out.get("updatedInput"):
                    s["steered"] += 1
            if e.get("type") == "system" and e.get("subtype") == "compact_boundary" and kind == "main":
                s["compactions"] += 1
                compacted = True
            msg = e.get("message") or {}
            content = msg.get("content")
            if e.get("type") == "assistant":
                u = msg.get("usage") or {}
                c = cost(msg.get("model"), u)
                s["spend"][kind] += c
                s["turns"][kind] += 1
                s["model"][f"{kind} {family(msg.get('model'))}"] += c
                s["project"][project] += c
                if kind != "main":
                    continue
                p = PRICES.get(family(msg.get("model")), PRICES["opus"])
                for k, v in zip(KEYS, p):
                    s["parts"][k] += (u.get(k, 0) or 0) * v / 1e6
                s["parts"]["cache_creation_input_tokens"] += hour_writes(u) * p[0] * 0.75 / 1e6
                x = context(u)
                s["ctx"].append(x)
                if x > 200_000:
                    s["over200"] += c
                if pending:
                    s["at_message"].append(x)
                    pending = False
                if compacted:
                    s["after_compact"].append(x)
                    compacted = False
                for b in content or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        names[b.get("id")] = b.get("name")
                        s["growth"]["model tool calls"] += len(json.dumps(b.get("input"))) / 4
                    elif isinstance(b, dict) and b.get("type") in ("text", "thinking"):
                        s["growth"]["model text"] += len(b.get("text") or b.get("thinking") or "") / 4
            elif e.get("type") == "user" and kind == "main":
                if isinstance(content, str):
                    s["growth"]["person, peer and hook text"] += len(content) / 4
                    if not e.get("isMeta"):
                        pending = True
                    continue
                for b in content or []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_result":
                        n = len(text_of(b)) / 4
                        tool = names.get(b.get("tool_use_id"), "?")
                        s["growth"]["tool results"] += n
                        s["growth_tool"]["mcp" if tool.startswith("mcp__") else tool] += n
                    elif b.get("type") == "text":
                        s["growth"]["person, peer and hook text"] += len(b.get("text") or "") / 4
                        if not e.get("isMeta"):
                            pending = True
    return s


RUNS = os.path.expanduser("~/.cache/delegate/runs")


def runs(since):
    got = Counter()
    for plan in glob.glob(os.path.join(RUNS, "*", "plan.json")):
        try:
            with open(plan) as f:
                p = json.load(f)
        except (OSError, ValueError):
            continue
        if p.get("started", 0) < since.timestamp():
            continue
        got["runs"] += 1
        got["write"] += bool(p.get("write"))
        for st in glob.glob(os.path.join(os.path.dirname(plan), "*.status")):
            try:
                with open(st) as f:
                    r = json.load(f)
            except (OSError, ValueError):
                continue
            got[f"{r.get('target')} {'ok' if r.get('ok') else 'failed'}"] += 1
            if r.get("ok") and r.get("model"):
                got[f"model {r.get('target')} {r['model']}"] += 1
    return got


def share(part, whole):
    return f"{100 * part / whole:.0f}%" if whole else "-"


def render(s, r, home, since):
    out = [f"delegate report: {home}, since {since:%Y-%m-%d %H:%M} UTC (API list prices as a relative measure)"]
    total = sum(s["spend"].values())
    out.append(f"Claude spend: main {share(s['spend']['main'], total)}, subagents {share(s['spend']['subagent'], total)}"
               f" ({s['turns']['main']} and {s['turns']['subagent']} turns)")
    out.append("  by model: " + ", ".join(f"{k} {share(v, total)}" for k, v in
                                          sorted(s["model"].items(), key=lambda kv: -kv[1])))
    out.append("  by project: " + ", ".join(f"{k[-28:]} {share(v, total)}" for k, v in
                                            sorted(s["project"].items(), key=lambda kv: -kv[1])[:6]))
    main = s["spend"]["main"]
    names = {"cache_read_input_tokens": "re-reading context", "output_tokens": "output",
             "cache_creation_input_tokens": "cache writes", "input_tokens": "uncached input"}
    out.append("Main sessions: " + ", ".join(f"{names[k]} {share(v, main)}" for k, v in
                                             sorted(s["parts"].items(), key=lambda kv: -kv[1])))
    ctx, at, after = sorted(s["ctx"]), sorted(s["at_message"]), sorted(s["after_compact"])
    k = lambda v: f"{v / 1e3:.0f}k"  # noqa: E731
    out.append(f"  context per turn: median {k(pct(ctx, .5))}, p90 {k(pct(ctx, .9))}, max {k(ctx[-1] if ctx else 0)};"
               f" spend on turns above 200k: {share(s['over200'], main)}")
    out.append(f"  context when a new message arrives: median {k(pct(at, .5))}, p90 {k(pct(at, .9))};"
               f" above 200k: {share(sum(x > 200_000 for x in at), len(at))}")
    out.append(f"  compactions: {s['compactions']}; context right after: median {k(pct(after, .5))}")
    g = sum(s["growth"].values())
    out.append("  context grows from: " + ", ".join(f"{n} {share(v, g)}" for n, v in s["growth"].most_common())
               + "; tool results by tool: " + ", ".join(f"{n} {share(v, g)}" for n, v in s["growth_tool"].most_common(4)))
    subs = sum(s["sub_models"].values())
    out.append(f"Subagents: {subs} calls; models: " + ", ".join(f"{n} {c}" for n, c in s["sub_models"].most_common())
               + "; types: " + ", ".join(f"{n} {c}" for n, c in s["sub_types"].most_common(5)))
    out.append(f"  delegate's hook: {s['steered']} steered, {s['refused']} refused")
    targets = sorted((key for key in r if " " in key and not key.startswith("model ")), key=lambda key: -r[key])
    out.append(f"Delegate runs: {r['runs']} ({r['write']} with --write); " + ", ".join(f"{t} {r[t]}" for t in targets))
    models = sorted((key for key in r if key.startswith("model ")), key=lambda key: -r[key])
    if models:
        out.append("  answered by: " + ", ".join(f"{key[len('model '):]} {r[key]}" for key in models))
    return "\n".join(out)


def main(argv):
    import argparse
    p = argparse.ArgumentParser(prog="delegate report", add_help=False)
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    home = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
    since = datetime.now(timezone.utc) - timedelta(days=a.days)
    s, r = collect(home, since), runs(since)
    if a.json:
        json.dump({"home": home, "since": since.isoformat(), "stats": s, "runs": r}, sys.stdout, default=list)
        print()
    else:
        print(render(s, r, home, since))
