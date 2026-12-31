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
import secrets
import selectors
import stat
import subprocess
import sys
import tempfile
import time

MAX_OUT = 2_000_000
MAX_COMMANDS = 400  # per run, including refused calls. A single --paginate can make many API requests.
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
# `gh api` flags that take no value / take a value. Anything else is refused: a flag that sets the method, a body or
# fields, an input file or another host is how a request becomes a write or sends a file the child cannot read.
API_PLAIN = {"--paginate", "--slurp", "-i", "--include", "--silent", "--verbose"}
API_VALUE = {"-q", "--jq", "-t", "--template", "--cache", "-H", "--header"}
# Flags (of any command) that take a value, so the value is not mistaken for a subcommand.
REPO_FLAGS = {"-R", "--repo"}
# Flags that open a browser or edit: `-w`, alone or inside a cluster such as `-cw`.
REFUSED_FLAGS = {"--web", "--comment", "--edit", "--editor"}
# The short flags that take a value in every command allowed here (`gh ... --help`): what follows one in a cluster is its
# value. Any other letter may be boolean, and pflag then goes on to the next: `-wRo/r` opens a browser.
CLUSTER = r"-(?:(?![ABHLORSbefijlmqstu])[A-Za-z])*"
CLUSTER_W = re.compile(CLUSTER + "w")
# gh takes the host from -R, from a URL or git address, and in `repo view` from HOST/OWNER/REPO. It sends GH_TOKEN to
# any *.ghe.com host, and a request to any other host carries whatever the child put in it, so only github.com passes.
CLUSTER_R = re.compile(CLUSTER + "R")  # -R alone or ending a cluster: `-cR x`, `-cRx`
ADDRESS = re.compile(r"\s*(git@|(ssh|git\+ssh|git|http|git\+https|https):)", re.I)
# ASCII, because ignoring case the Unicode way reads "g\u0131thub.com" (dotless i), another domain, as this one.
GITHUB_URL = re.compile(r"https?://(www\.|gist\.)?github\.com/.*", re.I | re.ASCII)
GITHUB_REPO = re.compile(r"(www\.)?github\.com/[^/]+/[^/]+", re.I | re.ASCII)  # HOST/OWNER/REPO on the one host allowed
# A jq program can read the broker's environment (`$ENV`, `env`) and its input files. A minus beside the word is jq's
# own (`-env`, `env-1`), and jq's error message then quotes the object.
JQ_ENV = re.compile(r"\$ENV|(?<!\w)(env|inputs?|input_filename|\$__prog_args)(?!\w)")


def jq_programs(argv):
    """The jq programs a call carries: `--jq X`, `--jq=X`, and `-q` in any spelling pflag takes (`-q X`, `-qX`, `-q=X`,
    last or first in a cluster)."""
    for i, a in enumerate(argv[1:], 1):
        after = argv[i + 1] if i + 1 < len(argv) else ""
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if name == "--jq":
                yield val if eq else after
        elif a.startswith("-"):
            for j in range(1, len(a)):
                if a[j] == "q":
                    yield a[j + 1:].removeprefix("=") or after


def jq_code(program):
    """`program` without the text of its string literals; interpolations `\\(...)` stay, as they are code. The whole
    program when a comment or an unfinished string makes that unsure."""
    out, depths, i, text = [], [], 0, False  # depths: open parentheses in each interpolation we are inside
    while i < len(program):
        c = program[i]
        if text:
            if c == "\\":
                if program[i + 1:i + 2] == "(":
                    depths.append(0)
                    out.append("(")
                    text = False
                i += 2
                continue
            text = c != '"'
        elif c == "#":
            return program
        elif c == '"':
            out.append(" ")  # the words either side of a string stay two words
            text = True
        elif c == ")" and depths and not depths[-1]:
            depths.pop()
            out.append(")")
            text = True
        else:
            if c in "()" and depths:
                depths[-1] += 1 if c == "(" else -1
            out.append(c)
        i += 1
    return program if text or depths else "".join(out)


def check_api(argv):
    i = 1
    while i < len(argv):
        tok = argv[i]
        name, eq, val = tok.partition("=")
        if tok.startswith("--"):
            if name in API_PLAIN and not eq:
                pass
            elif name in API_VALUE:
                if not eq:
                    i += 1
            elif name == "--method":
                if not eq:
                    i += 1
                    val = argv[i] if i < len(argv) else ""
                if val.upper() != "GET":
                    return "gh api is read-only here: GET requests only"
            else:
                return f"gh api {name} is not available here (read-only: GET with --jq, --paginate, -i, -H, --cache)"
        elif tok.startswith("-") and len(tok) > 1:
            if tok in API_PLAIN:
                pass
            elif tok in API_VALUE:
                i += 1
            elif tok == "-X":
                i += 1
                if i >= len(argv) or argv[i].upper() != "GET":
                    return "gh api is read-only here: GET requests only"
            else:
                return f"gh api {tok} is not available here (read-only: GET with --jq, --paginate, -i, -H, --cache)"
        else:
            endpoint = tok.lstrip("/")
            if "://" in tok or endpoint.split("?")[0].split("/")[0] == "graphql":
                return "gh api takes a github.com REST path (no URLs, no graphql)"
        i += 1
    return None


def check(argv):
    """-> None when this gh call only reads, else the reason it is refused."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0]:
        return "no command"
    cmd = argv[0]
    if cmd.startswith("-"):
        return "start with the gh command (pr, issue, run, api, ...), then its flags"
    if any(JQ_ENV.search(jq_code(p)) for p in jq_programs(argv)):
        return "jq's env and input functions are not available here"
    if cmd == "api":
        return check_api(argv)
    for i, a in enumerate(argv[1:], 1):
        after = argv[i + 1] if i + 1 < len(argv) else ""
        val, short = None, CLUSTER_R.match(a)
        if a == "--repo":
            val = after
        elif a.startswith("--repo="):
            val = a[7:]
        elif short:
            val = a[short.end():].lstrip("=") or after
        if val is not None and not re.fullmatch(r"[\w.-]+/[\w.-]+", val):
            return "-R takes OWNER/REPO on github.com"
        if ADDRESS.match(a) and not GITHUB_URL.fullmatch(a):
            return f"only github.com here, not {a}"
    for a in argv[1:]:
        if a.split("=", 1)[0] in REFUSED_FLAGS or CLUSTER_W.match(a):
            return f"{a} is not available here"
    if cmd not in READ:
        return f"gh {cmd} is not available here (read-only: {', '.join(sorted(READ) + ['api GET'])})"
    subs = READ[cmd]
    if subs:
        sub, i = "", 1
        while i < len(argv):
            if argv[i] in REPO_FLAGS:
                i += 2
            elif argv[i].startswith("--repo="):
                i += 1
            else:
                sub = argv[i] if not argv[i].startswith("-") else ""
                break
        if sub not in subs:
            return f"gh {cmd} {sub} is not available here (read-only: {', '.join(sorted(subs))})"
        # Which argument is the repository depends on the flags around it, so every one is checked but a `--flag=value`,
        # which after `--` would be the repository too.
        # gh reads a host only from exactly three non-empty parts, so jq's `.a // .b` passes.
        if (cmd, sub) == ("repo", "view") and any(
                len(parts := a.split("/")) == 3 and all(parts) and ("--" in argv or not re.match(r"--[a-z]+=", a))
                and not (GITHUB_URL.fullmatch(a) or GITHUB_REPO.fullmatch(a)) for a in argv[1:]):
            return "repo view takes OWNER/REPO on github.com (write another value with slashes as --flag=value)"
    return None


def capture(argv, env, cwd):
    """Read both pipes concurrently, stopping gh as soon as either stream exceeds its byte budget."""
    out, err = bytearray(), bytearray()
    with subprocess.Popen(["gh", *argv], env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        end = time.monotonic() + TIMEOUT
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(p.stdout, selectors.EVENT_READ, out)
                sel.register(p.stderr, selectors.EVENT_READ, err)
                while sel.get_map():
                    left = end - time.monotonic()
                    if left <= 0:
                        raise subprocess.TimeoutExpired("gh", TIMEOUT)
                    for key, _ in sel.select(left):
                        room = MAX_OUT - len(key.data)
                        chunk = os.read(key.fd, min(room + 1, 65536))
                        if not chunk:
                            sel.unregister(key.fileobj)
                        elif len(chunk) > room:
                            key.data.extend(chunk[:room])
                            return 1, out, err, True
                        else:
                            key.data.extend(chunk)
            return p.wait(timeout=max(0, end - time.monotonic())), out, err, False
        finally:
            if p.returncode is None:
                p.kill()


def handle(argv, env, cwd):
    why = check(argv)
    if why:
        return {"rc": 2, "out": "", "err": f"gh (delegate): {why}\n"}
    try:
        rc, out, err, cut = capture(argv, env, cwd)
    except subprocess.TimeoutExpired:
        return {"rc": 124, "out": "", "err": "gh (delegate): timed out\n"}
    reply = {"rc": rc, "out": out.decode("utf-8", "replace"), "err": err.decode("utf-8", "replace")}
    if cut:  # a cut diff or log must not pass for the whole one
        reply["err"] += f"\ngh (delegate): output cut at {MAX_OUT} bytes\n"
    return reply


def read_request(dfd, name):
    """The argv in a request file, read without following a link or blocking on a pipe; None when it is not a plain
    small file."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            return None
        with os.fdopen(os.dup(fd)) as f:
            return json.load(f)
    finally:
        os.close(fd)


def write_reply(dfd, rid, reply):
    """Write the reply to a fresh file only this process created, then rename it into place: a link or directory the
    child planted under any name is never written through."""
    tmp = f".rsp.{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
    with os.fdopen(fd, "w") as f:
        json.dump(reply, f)
    try:
        os.rename(tmp, f"rsp.{rid}.json", src_dir_fd=dfd, dst_dir_fd=dfd)
    except OSError:
        os.unlink(tmp, dir_fd=dfd)


def spool_is(path, dfd):
    try:
        return os.path.samestat(os.lstat(path), os.fstat(dfd))
    except OSError:
        return False


def serve(spool):
    """A request is a file req.ID.json in the spool directory (a directory the child may write: a socket is not
    something every sandbox lets a child connect to); the reply is rsp.ID.json."""
    os.closerange(3, 1024)  # nothing inherited from delegate-cli (an account lock, say) stays open here
    # (jq in gh can print the environment it runs in: it gets no more than gh needs, and check() refuses jq's env.)
    keep = re.compile(r"(PATH|HOME|USER|LOGNAME|LANG|LC_[A-Z]+|TERM|TZ|XDG_[A-Z_]+|DBUS_SESSION_BUS_ADDRESS|GH_TOKEN|"
                      r"GITHUB_TOKEN|GH_CONFIG_DIR|SSL_CERT_FILE|SSL_CERT_DIR|[a-zA-Z]+_proxy|[A-Z]+_PROXY|NO_PROXY)")
    env = {k: v for k, v in os.environ.items() if keep.fullmatch(k)}
    env["GH_PROMPT_DISABLED"] = "1"
    env["GH_NO_UPDATE_NOTIFIER"] = "1"
    # In the caller's own directory, so `gh pr view 5` finds its repository (gh only reads its git config); else nowhere.
    cwd = os.environ.get("DELEGATE_GH_CWD", "")
    cwd = cwd if cwd and os.path.isdir(cwd) else tempfile.gettempdir()
    # Opened once: a child that swaps the directory for a link later leaves this one untouched.
    dfd = os.open(spool, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stuck = set()  # requests that could not be removed (a directory named like one): answered once, then left
    served = 0
    while spool_is(spool, dfd):  # the run has removed (or someone replaced) its spool: nothing left to serve
        for name in sorted(os.listdir(dfd)):
            m = re.fullmatch(r"req\.([0-9a-f]{8,32})\.json", name)
            if not m or name in stuck:
                continue
            served += 1
            try:
                if served > MAX_COMMANDS:
                    reply = {"rc": 2, "out": "", "err": f"gh (delegate): more than {MAX_COMMANDS} commands in one run\n"}
                else:
                    reply = handle(read_request(dfd, name), env, cwd)
            except Exception as e:  # a bad request never stops the server
                reply = {"rc": 2, "out": "", "err": f"gh (delegate): {type(e).__name__}\n"}
            try:
                os.unlink(name, dir_fd=dfd)
            except OSError:
                stuck.add(name)
            try:
                write_reply(dfd, m.group(1), reply)
            except OSError:
                pass
        time.sleep(0.2)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--check":  # for tests: print the verdict for a JSON argv
        print(check(json.loads(sys.argv[2])) or "ok")
    elif len(sys.argv) == 2:
        serve(sys.argv[1])
    else:
        sys.exit("usage: ghbroker.py SPOOL_DIR")
