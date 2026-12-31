#!/usr/bin/env python3
"""`run --confine` (delegate-cron's scheduled runs): what a delegated child's tools may read.

Readable: the system, /var/tmp, the run's own folders and the folders the caller allows. Hidden: the home and every other
home, the runtime and temp dirs, mounts and the rest of /var. The model's tools are held to that by an operating system
sandbox, never by a prompt: Claude Code's own (delegate.sh gives it these directories; the shell is its only file tool),
and for codex a bubblewrap box around the whole CLI with, inside it, codex's permission profile hiding its login dir from
its shell. agy reads files inside its own process, so it cannot be kept from its login and is refused.

    confine.py hidden HOME                                   one hidden directory or file per line
    confine.py shared HOME                                   one place claude's shell must be denied writing, per line
    confine.py check HOME GUARD ALLOW... -- DENIED...              exit 2 unless every ALLOW (r=DIR or w=DIR) is safe to open
    confine.py box HOME SNAP SCRATCH LOGIN HELPERS TOOL ALLOW...   NUL-separated: the bwrap command, ending `-- TOOL`
    confine.py profile SNAP SCRATCH LOGIN ANSWERS ALLOW...   codex's filesystem table"""

import glob
import json
import os
import platform
import shutil
import sys
from pathlib import Path

KEEP = ("usr", "etc", "bin", "sbin", "lib", "lib32", "lib64", "opt", "proc", "dev", "sys", "var")  # top-level system trees
KEEP_VAR = ("tmp",)
# macOS shells read the /bin/sh selection, the time zone and the developer-tools link; none holds a secret
MAC_KEEP_VAR = ("tmp", "select")
MAC_KEEP_DB = ("timezone", "xcode_select_link")
MAC_HIDDEN = ("Users", "Volumes", "private/tmp")


class ConfineError(Exception):
    pass


def within(path, top):
    return path == top or path.startswith(top.rstrip("/") + "/")


def hidden(home, system=None, top="/"):
    """-> the directories and files a confined child must not read, none inside another."""
    if (system or platform.system()) == "Darwin":
        paths = [os.path.join(top, n) for n in MAC_HIDDEN]
        var = os.path.join(top, "private/var")
    else:
        var = os.path.join(top, "var")
        paths = [os.path.join(top, n) for n in os.listdir(top) if n not in KEEP]
        paths.append(os.path.join(top, "dev/shm"))  # other programs' shared memory
    mac = (system or platform.system()) == "Darwin"
    if os.path.isdir(var):
        paths += [os.path.join(var, n) for n in os.listdir(var) if n not in (MAC_KEEP_VAR if mac else KEEP_VAR)]
    db = os.path.join(var, "db")
    if mac and db in paths:
        try:
            entries = os.listdir(db)
        except OSError:
            pass  # unlisted: hidden whole
        else:
            paths.remove(db)
            # a link is skipped: resolving it would hide what it points at
            paths += [os.path.join(db, n) for n in entries
                      if n not in MAC_KEEP_DB and not os.path.islink(os.path.join(db, n))]
    found = sorted({os.path.realpath(p) for p in [*paths, home]}, key=len)
    out = []
    for p in found:
        # a link into the system (or to the root itself) must not take the system away
        if not os.path.exists(p) or p == "/" or within(p, os.path.join(top, "usr")) or within(p, os.path.join(top, "etc")):
            continue
        if not any(within(p, q) for q in out):
            out.append(p)
    return sorted(out)


def shared_places(home, system=None):
    """-> what Claude Code's sandbox lets its shell write whatever the run allows: the temp folder every session shares
    and its logs. On Linux the hidden trees are a throwaway layer, so only macOS needs them denied."""
    if (system or platform.system()) != "Darwin":
        return []
    uid = os.getuid()
    places = [f"{base}/{name}" for base in ("/tmp", "/private/tmp") for name in ("claude", f"claude-{uid}")]
    configs = [os.path.join(home, ".claude"), *glob.glob(os.path.join(home, ".claude-*"))]
    return places + [os.path.join(home, ".npm/_logs")] + sorted({os.path.join(c, "debug") for c in configs})


def parse(allowed):
    """["r=/a", "w=/b"] -> [("r", "/a"), ("w", "/b")]"""
    out = []
    for item in allowed:
        mode, sep, path = item.partition("=")
        if not sep or mode not in ("r", "w"):
            raise ConfineError(f"not r=DIR or w=DIR: {item}")
        out.append((mode, path))
    return out


def own_folders(home):
    """delegate's code, run folders and state, the PATH folders and where the CLIs are installed: a child
    that could write one would change what a later run executes or reads."""
    out = [os.path.dirname(os.path.dirname(os.path.realpath(__file__)))]
    out += [os.path.realpath(os.path.join(home, p)) for p in (".cache/delegate", ".local/state/delegate", ".local/bin")]
    path = map(os.path.realpath, filter(os.path.isabs, os.environ.get("PATH", "").split(os.pathsep)))
    out += [p for p in path if p != home]  # the home itself would block every folder below it
    for tool in ("claude", "codex", "node"):
        try:
            out += install_paths(tool)[1]
        except ConfineError:  # not installed here
            pass
    return out


def inside(path, top):
    """Real paths can still spell the same folder differently on a case-insensitive volume."""
    if within(path, top):
        return True
    try:
        root = os.stat(top)
    except OSError:  # missing or unreadable, as a stale PATH entry can be: the spelling above has decided
        return False
    p = Path(path)
    for ancestor in (p, *p.parents):
        try:
            if os.path.samestat(root, ancestor.stat()):
                return True
        except OSError:
            continue  # a credential or PATH entry may not exist yet
    return False


def check_allowed(home, allowed, denied=(), guard=None):
    """Each allowed folder: a real directory, not one that holds the home, and clear of every credential path; a writable
    one also clear of delegate's own folders, and none inside a writable one."""
    home = os.path.realpath(home)
    for mode, path in allowed:
        if not path or "\n" in path or not os.path.isdir(path) or os.path.realpath(path) != path:
            raise ConfineError(f"allowed folder {path!r}: not a directory (give its real path)")
        if inside(home, path):
            raise ConfineError(f"allowed folder {path}: it holds the home")
        for d in map(os.path.realpath, denied):
            if inside(path, d) or inside(d, path):
                raise ConfineError(f"allowed folder {path}: it overlaps a credential path ({d})")
        if mode == "w" and guard and (inside(path, guard) or inside(guard, path)):
            raise ConfineError(f"writable folder {path}: it overlaps the guard project ({guard})")
        for d in own_folders(home) if mode == "w" else ():
            if inside(path, d) or inside(d, path):
                raise ConfineError(f"writable folder {path}: it overlaps delegate's own folder ({d})")
    for i, (mode, path) in enumerate(allowed):  # a run could swap a folder inside a writable one for a link
        for j, (other, top) in enumerate(allowed):
            if i != j and other == "w" and inside(path, top) and (mode, path) != ("w", top):
                raise ConfineError(f"allowed folder {path}: it sits in the writable {top}")


def install_paths(tool):
    """What the CLI's process needs to start when it lives under a hidden directory: its package (npm) or its one file,
    and node's binary for a script."""
    exe = shutil.which(tool)
    if not exe:
        raise ConfineError(f"{tool} is not on PATH")
    real = os.path.realpath(exe)
    parts = real.split(os.sep)
    if "node_modules" in parts:
        i = len(parts) - 1 - parts[::-1].index("node_modules")
        out = [os.sep.join(parts[:i + 2])]  # node_modules/@scope (the platform package may sit beside) or node_modules/pkg
    else:
        out = [real]
    node = shutil.which("node")
    if real.endswith(".js") and node:
        out.append(os.path.realpath(node))
    return real, out


def box(home, snap, scratch, login, helpers, tool, allowed):
    """-> the bwrap command line that runs `tool` seeing only the system, the run's folders and the allowed ones."""
    out = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--die-with-parent", "--new-session"]
    gone = hidden(home)
    for p in gone:
        out += ["--tmpfs", p] if os.path.isdir(p) else ["--ro-bind", "/dev/null", p]
    for _, p in allowed:  # checked already: one that has become a link since would open what it points at
        if os.path.realpath(p) != p:
            raise ConfineError(f"allowed folder {p}: it changed while the run was starting")
    exe, installed = install_paths(tool)
    binds = {}  # path -> "--ro-bind" or "--bind"
    resolv = os.path.realpath("/etc/resolv.conf")  # usually a link into /run
    if os.path.isfile(resolv) and any(within(resolv, p) for p in gone):
        binds[resolv] = "--ro-bind"
    for p in [*installed, helpers] + [p for m, p in allowed if m == "r"]:
        binds[os.path.realpath(p)] = "--ro-bind"
    for p in [login, snap, scratch] + [p for m, p in allowed if m == "w"]:
        binds[os.path.realpath(p)] = "--bind"
    for p in sorted(binds, key=len):  # a parent is mounted before what sits in it
        out += [binds[p], p, p]
    return out + ["--", exe]


def profile(snap, scratch, login, answers, allowed):
    """codex's permission profile inside the box: its shell reads what the box shows, never its login or the folder codex
    writes the answer into."""
    rules = {":root": "read", os.path.realpath(login): "deny", os.path.realpath(answers): "deny",
             snap: "write", scratch: "write"}
    if os.path.isdir(f"{snap}/.git"):
        rules[f"{snap}/.git"] = "write"
    for mode, path in allowed:
        rules[path] = "write" if mode == "w" else "read"
    return "{" + ",".join(f"{json.dumps(k)}={json.dumps(v)}" for k, v in rules.items()) + "}"


def main(argv):
    try:
        cmd, args = argv[0], argv[1:]
        if cmd == "hidden":
            print("\n".join(hidden(args[0])))
        elif cmd == "shared":
            print("\n".join(shared_places(args[0])))
        elif cmd == "check":
            split = args.index("--")
            check_allowed(args[0], parse(args[2:split]), args[split + 1:], os.path.realpath(args[1]) if args[1] else None)
        elif cmd == "box":
            sys.stdout.write("".join(a + "\0" for a in box(*args[:6], parse(args[6:]))))
        elif cmd == "profile":
            print(profile(*args[:4], parse(args[4:])))
        else:
            raise ConfineError(f"unknown command {cmd}")
    except (ConfineError, IndexError, ValueError, TypeError, OSError) as e:
        print(f"confine: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
