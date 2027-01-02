"""What keeps a delegated child's data in: `run --web off` and `run --guard DIR`.

A child runs with the caller's hooks off. `--guard DIR` puts back one project's: the PreToolUse and UserPromptSubmit
command hooks and the deny rules of DIR/.claude/settings.json, run with CLAUDE_PROJECT_DIR=DIR. Only a Claude child runs
them, so a guarded run needs a Claude target, whatever its web setting; agy has no web switch either. Everything here
fails closed: a guard that cannot be read, or has a hook that cannot be carried over, refuses the run, and a hook that
fails for any reason blocks what it checks.

`python3 -I fence.py DIR` prints the child's settings as JSON."""

import json
import os
import re
import shlex
import shutil
import stat
import sys

# The directory is written into shell commands, quoted or not by their authors: only plain characters.
PLAIN_DIR = re.compile(r"/[A-Za-z0-9._/@+-]+")
PROJECT_VAR = re.compile(r"\$\{CLAUDE_PROJECT_DIR\}|\$CLAUDE_PROJECT_DIR\b")


class FenceError(Exception):
    pass


def guard_dir(path):
    """-> the guard project's real directory."""
    if not path:
        raise FenceError("--guard needs a directory")
    real = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(real):
        raise FenceError(f"--guard {path}: not a directory")
    if not PLAIN_DIR.fullmatch(real):
        raise FenceError(f"--guard {path}: the path may hold only letters, digits and . _ / @ + -")
    for item in (real, os.path.join(real, ".claude"), os.path.join(real, ".claude", "settings.json")):
        try:
            info = os.lstat(item)  # a link in place of the settings file is refused by the owner check below
        except OSError:
            continue  # a missing settings file is reported by settings()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise FenceError(f"--guard {path}: {item} is not yours alone to write: the guard's hooks run as you, "
                             "outside the child's sandbox")
    return real


DEFAULT_TIMEOUT = 60  # seconds Claude Code gives a hook that names none: written out, so the inner limit can be shorter
MIN_TIMEOUT = 5  # below this the inner limit and the margin before Claude Code's own kill would not fit


def guarded(command, directory, limit=DEFAULT_TIMEOUT, shell="bash"):
    """Run the guard's hook and exit 2 on any failure. Older Claude Code versions ignore onFailure and let a timed-out
    hook through, so GNU timeout kills the hook's group three seconds early. Replace the project variable here because
    the child's own project dir is its empty snapshot."""
    command = PROJECT_VAR.sub(lambda _: directory, command)
    # The status is tested with `[ ... ] ||`, so an `errexit` in the shell that runs this does not turn a failure into its own
    # status; the hook's own `set -e` stays inside `sh -c`. A relative command must find the guard's files, not the
    # reviewed checkout's.
    project = shlex.quote(directory)
    inner = int(limit) - 3
    return (f"export CLAUDE_PROJECT_DIR={project}; cd -- {project} || exit 2\n"
            'T=$(command -v timeout || command -v gtimeout) || exit 2\n'
            # timeout's group is the hook's: killed once the hook has ended, a child it left running holds no pipe of ours
            # stdin is saved on fd 3 first: an async command gets /dev/null for fd 0 in dash, whatever `<&0` says
            f'S=$(command -v {shell}) || exit 2\n'  # the hook's own interpreter (bash unless it says sh), never the wrapper's
            # Scope fd 3 to the launch: Bash 3.2 spins at exit after `command exec 3<&0`.
            f'{{ "$T" -s KILL {inner} "$S" -c {shlex.quote(command)} <&3 3<&- &\n'
            '} 3<&0 || exit 2\n'
            'p=$!; r=0; wait "$p" || r=$?; kill -s KILL -- "-$p" 2>/dev/null || :\n'
            '[ "$r" -eq 0 ] || exit 2')


def carried(entries, source, event, directory):
    """One event's hook entries as the child runs them."""
    out = []
    for entry in entries:
        hooks = []
        for hook in entry["hooks"]:
            command = hook.get("command")
            if hook.get("type") != "command" or not isinstance(command, str) or "args" in hook:
                raise FenceError(f"{source}: a {event} hook is not a plain command: it cannot be carried over")
            limit = hook.get("timeout", DEFAULT_TIMEOUT)
            if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not MIN_TIMEOUT <= limit <= 3600:
                raise FenceError(f"{source}: a {event} hook has a timeout that is not {MIN_TIMEOUT} to 3600 seconds")
            shell = hook.get("shell", "bash")
            if shell not in ("bash", "sh"):
                raise FenceError(f"{source}: a {event} hook runs under {shell!r}: only bash and sh can be carried over")
            hooks.append({"type": "command", "command": guarded(command, directory, limit, shell),
                          "timeout": int(limit), "onFailure": "block"})
        if not hooks:
            raise FenceError(f"{source}: a {event} entry has no hooks")
        out.append({**({"matcher": entry["matcher"]} if "matcher" in entry else {}), "hooks": hooks})
    return out


def settings(path):
    """-> {"hooks": ..., "permissions": {"deny": [...]}} from the guard project's settings."""
    directory = guard_dir(path)
    source = f"{directory}/.claude/settings.json"
    try:
        with open(source, encoding="utf-8") as f:
            data = json.load(f)
        out = {"PreToolUse": carried(data["hooks"]["PreToolUse"], source, "PreToolUse", directory)}
        if "UserPromptSubmit" in data["hooks"]:
            out["UserPromptSubmit"] = carried(data["hooks"]["UserPromptSubmit"], source, "UserPromptSubmit", directory)
        deny = data.get("permissions", {}).get("deny", [])
        if not isinstance(deny, list) or not all(isinstance(x, str) for x in deny):
            raise FenceError(f"{source}: permissions.deny is not a list of strings")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise FenceError(f"{source}: no readable PreToolUse hooks ({type(e).__name__}: {e})") from e
    if not out["PreToolUse"]:
        raise FenceError(f"{source}: no PreToolUse hooks")
    return {"hooks": out, "permissions": {"deny": deny}}


def unfit(tool, web_off, guard, confine=False):
    """-> why this CLI cannot take such a run, else None."""
    if tool == "grok" and (confine or web_off or guard):
        return "grok takes no --confine, --web off or --guard run: its tools are not fenced that way"
    if tool == "agy" and confine:
        return "agy's file tools run inside agy itself: they cannot be kept from its login"
    if tool == "codex" and confine and sys.platform == "darwin":
        return "a confined Codex run is not supported on macOS"
    if confine and sys.platform != "darwin":  # delegate.sh refuses it then, after the run said it started
        gone = [x for x in (("bwrap", "socat") if tool == "claude" else ("bwrap",)) if not shutil.which(x)]
        if gone:
            return f"a confined {tool} run needs its sandbox ({', '.join(gone)} not on PATH)"
    if tool == "agy" and (web_off or guard):
        return "agy has no hooks and no switch for its web access"
    if tool == "codex" and guard:
        return "Codex cannot run a guard's hooks or deny rules"
    return None


if __name__ == "__main__":
    try:
        print(json.dumps(settings(sys.argv[1])))
    except (FenceError, IndexError) as e:
        print(f"fence: {e}", file=sys.stderr)
        sys.exit(2)
