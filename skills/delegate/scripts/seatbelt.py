#!/usr/bin/env python3
"""The macOS Seatbelt profile agy runs under in a snapshot: bubblewrap's job on Linux (agy has no sandbox of its own and
runs with permissions skipped). Printed for `sandbox-exec -p`; delegate.sh passes it the run's paths.

    seatbelt.py SNAPSHOT SCRATCH LOGIN_DIR HELPERS_DIR [DENIED_PATH ...]

The system is read-only: writes go only to the snapshot, the run's scratch directory, agy's own login directory, the
per-user temp area system frameworks need, and a few device files. Credential paths are unreadable (re-opened where
they contain what the run needs), unix sockets under the home and the temp dirs are unreachable (ssh and gpg agents,
tmux, container engines) except the run's own scratch, and the keychain service is not looked up. The network stays
open, as for the Linux box. Later rules win in a profile, so what the run needs is allowed back after each deny."""
import os
import sys

TEMP = ("/private/var/folders",)  # per-user temp and cache dirs that CoreFoundation and friends write
DEVICES = ("/dev/null", "/dev/dtracehelper", "/dev/tty", "/dev/zero")  # (the profile allows exactly these)
SOCKET_DIRS = ("/private/tmp", "/private/var/folders", "/private/var/run/docker.sock")


def q(path):
    """A profile string literal."""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def real(path):
    return os.path.realpath(path)  # /tmp and /var are links on macOS: a profile matches the resolved path


def profile(snapshot, scratch, login, helpers, denied, home):
    snapshot, scratch, login, helpers = (real(p) for p in (snapshot, scratch, login, helpers))
    rules = ["(version 1)", "(allow default)", "(deny file-write*)"]
    rules.append("(allow file-write* " + " ".join(f"(subpath {q(p)})" for p in (snapshot, scratch, login) + TEMP)
                 + " " + " ".join(f"(literal {q(p)})" for p in DEVICES) + ' (regex #"^/dev/ttys[0-9]+$"))')
    for d in denied:
        for p in {d, real(d)}:
            rules.append(f"(deny file-read* (subpath {q(p)}))")
    rules.append(f"(deny file-read* (subpath {q(real(home) + '/Library/Keychains')}))")
    # what the run needs, back over any hidden directory it sits under
    rules.append("(allow file-read* " + " ".join(f"(subpath {q(p)})" for p in (snapshot, scratch, login, helpers)) + ")")
    for d in (real(home),) + SOCKET_DIRS:
        rules.append(f"(deny network-outbound (remote unix-socket (subpath {q(d)})))")
    rules.append(f"(allow network-outbound (remote unix-socket (subpath {q(scratch)})))")
    rules.append('(deny mach-lookup (global-name "com.apple.SecurityServer"))')  # no Keychain items for a prompt-injected run
    return "\n".join(rules) + "\n"


def main(argv):
    if len(argv) < 5:
        sys.exit(__doc__)
    sys.stdout.write(profile(argv[1], argv[2], argv[3], argv[4], argv[5:], os.environ.get("HOME", "/")))


if __name__ == "__main__":
    main(sys.argv)
