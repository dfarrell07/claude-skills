#!/usr/bin/env python3
"""Read-only `gh` for delegated reviewers, served through a spool directory.

delegate.sh starts this OUTSIDE the child's sandbox, with the caller's own gh login, and gives the child a `gh` shim
(ghshim/gh) that only forwards its arguments here. The child never sees a token or the gh config: it gets the output
of calls this file allows (viewing and listing pull requests, issues, runs, releases and repositories, searching, and
`gh api` GET requests) and a refusal for everything else, so a child can read what a reviewer needs and cannot post,
push, merge, comment or change settings.

Usage: ghbroker.py SPOOL_DIR   (runs until killed; prints nothing)
"""
import json
import os
import re
import subprocess
import sys
import time

MAX_OUT = 2_000_000
TIMEOUT = 60

# (command, subcommands that only read). An empty set means every subcommand of the command reads.
READ = {
    "pr": {"view", "diff", "list", "checks", "status"},
    "issue": {"view", "list", "status"},
    "run": {"view", "list"},
    "release": {"view", "list"},
    "repo": {"view", "list"},
    "workflow": {"view", "list"},
    "search": set(),
    "label": {"list"},
    "gist": {"view", "list"},
}
# Flags that open a browser, post, or take input from the caller's terminal.
REFUSED_FLAGS = {"--web", "-w", "--comment", "--edit", "--editor"}
# `gh api` flags that make a request a write, or send a body.
API_BODY = {"-f", "-F", "--field", "--raw-field", "--input", "-X", "--method"}


def check(argv):
    """-> None when this gh call only reads, else the reason it is refused."""
    if not argv or not all(isinstance(a, str) for a in argv):
        return "no command"
    flags = [a.split("=", 1)[0] for a in argv if a.startswith("-")]
    bad = [f for f in flags if f in REFUSED_FLAGS]
    if bad:
        return f"{bad[0]} is not available here"
    cmd = argv[0]
    if cmd.startswith("-"):
        return "start with the gh command (pr, issue, run, api, ...), then its flags"
    if cmd == "api":
        for i, a in enumerate(argv[1:], 1):
            flag = a.split("=", 1)[0]
            if flag in ("-X", "--method"):
                val = a.split("=", 1)[1] if "=" in a else (argv[i + 1] if i + 1 < len(argv) else "")
                if val.upper() != "GET":
                    return "gh api is read-only here: GET requests only"
            elif flag in API_BODY or re.match(r"^-[fF]\S", a):
                return "gh api is read-only here: no request bodies or fields"
        paths = [a for a in argv[1:] if not a.startswith("-")]
        if any(p.lstrip("/").split("?")[0].split("/")[0] == "graphql" for p in paths):
            return "gh api graphql is not available here"
        return None
    if cmd not in READ:
        return f"gh {cmd} is not available here (read-only: {', '.join(sorted(READ) + ['api GET'])})"
    subs = READ[cmd]
    if subs:
        sub = next((a for a in argv[1:] if not a.startswith("-")), "")
        if sub not in subs:
            return f"gh {cmd} {sub} is not available here (read-only: {', '.join(sorted(subs))})"
    return None


def handle(argv, env):
    why = check(argv)
    if why:
        return {"rc": 2, "out": "", "err": f"gh (delegate): {why}\n"}
    try:
        p = subprocess.run(["gh", *argv], env=env, capture_output=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"rc": 124, "out": "", "err": "gh (delegate): timed out\n"}
    return {"rc": p.returncode, "out": p.stdout[:MAX_OUT].decode("utf-8", "replace"),
            "err": p.stderr[:MAX_OUT].decode("utf-8", "replace")}


def serve(spool):
    """A request is a file req.ID.json in the spool directory (a directory the child may write: a socket is not
    something every sandbox lets a child connect to); the reply is rsp.ID.json."""
    env = {k: v for k, v in os.environ.items() if k != "DELEGATE_DEPTH"}
    env["GH_PROMPT_DISABLED"] = "1"
    env["GH_NO_UPDATE_NOTIFIER"] = "1"
    while True:
        for name in sorted(os.listdir(spool)):
            m = re.fullmatch(r"req\.([0-9a-f]{8,32})\.json", name)
            if not m:
                continue
            req = os.path.join(spool, name)
            try:
                with open(req) as f:
                    argv = json.load(f)
                os.unlink(req)
                reply = handle(argv, env)
            except Exception as e:  # a bad request never stops the server
                reply = {"rc": 2, "out": "", "err": f"gh (delegate): {type(e).__name__}\n"}
                try:
                    os.unlink(req)
                except OSError:
                    pass
            tmp = os.path.join(spool, f".rsp.{m.group(1)}")
            with open(tmp, "w") as f:
                json.dump(reply, f)
            os.rename(tmp, os.path.join(spool, f"rsp.{m.group(1)}.json"))
        time.sleep(0.2)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--check":  # for tests: print the verdict for a JSON argv
        print(check(json.loads(sys.argv[2])) or "ok")
    elif len(sys.argv) == 2:
        serve(sys.argv[1])
    else:
        sys.exit("usage: ghbroker.py SPOOL_DIR")
