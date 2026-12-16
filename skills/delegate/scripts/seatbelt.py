#!/usr/bin/env python3
"""The macOS Seatbelt profile agy runs under in a snapshot: bubblewrap's job on Linux (agy has no sandbox of its own and
runs with permissions skipped). Printed for `sandbox-exec -p`; delegate.sh passes it the run's paths.

    seatbelt.py SNAPSHOT SCRATCH LOGIN_DIR HELPERS_DIR [DENIED_PATH ...]

The system is read-only: writes go only to the snapshot, the run's scratch directory, agy's own login directory, the
per-user temp area system frameworks need, and a few device files. Credential paths are unreadable (re-opened where
they contain what the run needs), unix sockets under the home and the temp dirs are unreachable (ssh and gpg agents,
tmux, container engines) except the run's own scratch, and the keychain, LaunchServices and pasteboard services are not
looked up, Apple Events are not sent, and the programs that reach launchd or other apps (launchctl, open, osascript) do not run.
Everything else stays open (allow default): this is a narrower box than bubblewrap's, for read-only review work. The network stays
open, as for the Linux box. Later rules win in a profile, so what the run needs is allowed back after each deny."""
import os
import sys

# The per-user cache dir system frameworks write (the T dir beside it is the user's own temp, where other sessions keep
# scratch: not writable; this run's TMPDIR is its scratch dir).
CACHE = r'#"^/private/var/folders/[^/]+/[^/]+/C(/|$)"'
NO_EXEC = ("/bin/launchctl", "/usr/bin/open", "/usr/bin/osascript", "/usr/bin/security", "/usr/bin/pbpaste", "/usr/bin/pbcopy",
           "/usr/bin/sandbox-exec")  # ways out of a box that allows everything else: launchd jobs, LaunchServices, Apple Events
LOOKUPS = ("com.apple.SecurityServer", "com.apple.coreservices.launchservicesd", "com.apple.pasteboard.1",
           "com.apple.lsd.mapdb", "com.apple.coreservices.quarantine-resolver", "com.apple.securityd.xpc")
DEVICES = ("/dev/null", "/dev/dtracehelper", "/dev/tty", "/dev/zero", "/dev/ptmx")  # (the profile allows exactly these)
SOCKET_DIRS = ("/private/tmp", "/private/var/folders", "/private/var/run/docker.sock")  # (readable still: Linux hides /tmp, this does not)


def q(path):
    """A profile string literal."""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def real(path):
    return os.path.realpath(path)  # /tmp and /var are links on macOS: a profile matches the resolved path


def profile(snapshot, scratch, login, helpers, denied, home):
    snapshot, scratch, login, helpers = (real(p) for p in (snapshot, scratch, login, helpers))
    rules = ["(version 1)", "(allow default)", "(deny file-write*)"]
    rules.append("(allow file-write* " + " ".join(f"(subpath {q(p)})" for p in (snapshot, scratch, login))
                 + " " + " ".join(f"(literal {q(p)})" for p in DEVICES) + f' (regex #"^/dev/ttys[0-9]+$" #"^/dev/fd/" {CACHE}))')
    for d in denied:
        for p in {d, real(d)}:
            rules.append(f"(deny file-read* (subpath {q(p)}))")
    rules.append(f"(deny file-read* (subpath {q(real(home) + '/Library/Keychains')}))")
    # what the run needs, back over any hidden directory it sits under
    rules.append("(allow file-read* " + " ".join(f"(subpath {q(p)})" for p in (snapshot, scratch, login, helpers)) + ")")
    for d in (real(home),) + SOCKET_DIRS:
        rules.append(f"(deny network-outbound (remote unix-socket (subpath {q(d)})))")
    rules.append(f"(allow network-outbound (remote unix-socket (subpath {q(scratch)})))")
    rules.append("(deny mach-lookup " + " ".join(f"(global-name {q(n)})" for n in LOOKUPS) + ")")  # no Keychain, no LaunchServices
    rules.append("(deny appleevent-send)")  # no driving of other apps
    rules.append("(deny process-exec " + " ".join(f"(literal {q(p)})" for p in NO_EXEC) + ")")
    return "\n".join(rules) + "\n"


def main(argv):
    if len(argv) < 5:
        sys.exit(__doc__)
    sys.stdout.write(profile(argv[1], argv[2], argv[3], argv[4], argv[5:], os.environ.get("HOME", "/")))


if __name__ == "__main__":
    main(sys.argv)
