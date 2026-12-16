#!/usr/bin/env bash
# The macOS box agy runs in (scripts/seatbelt.py under sandbox-exec), run for real: what a confined process can and cannot
# reach. Only on macOS; elsewhere there is nothing to run and it says so.
set -Eeuo pipefail
[[ $(uname -s) == Darwin ]] || { echo "skip seatbelt (not macOS)"; exit 0; }
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
base=$(mktemp -d "$HOME/.sbxtest.XXXXXX"); base=$(cd "$base" && pwd -P)
trap 'rm -rf "$base"' EXIT
fh=$base/home snap=$fh/snap scratch=$fh/scratch login=$fh/.gemini-per2
mkdir -p "$fh/.ssh" "$fh/.gemini" "$snap" "$scratch" "$login" "$fh/other"
echo secret >"$fh/.ssh/id"; echo personal >"$fh/.gemini/token"; echo mine >"$login/token"; echo x >"$fh/other/f"
profile=$(HOME=$fh python3 -I "$root/skills/delegate/scripts/seatbelt.py" "$snap" "$scratch" "$login" "$root/skills/delegate/scripts" \
  "$fh/.ssh" "$fh/.gemini" "$login")
inbox() { sandbox-exec -p "$profile" "$@"; }
fail=0
expect() {  # <what> <ok|no> <command...>: the command must succeed (ok) or fail (no) inside the box
  local what=$1 want=$2; shift 2
  local rc=0; inbox "$@" >/dev/null 2>&1 || rc=$?
  if { [[ $want == ok ]] && ((rc == 0)); } || { [[ $want == no ]] && ((rc != 0)); }; then echo "ok   $what"
  else echo "FAIL $what (rc=$rc, wanted $want)"; fail=1; fi
}
expect "the box runs a command and the system is readable" ok /bin/ls /usr/bin
expect "credential dir unreadable" no /bin/cat "$fh/.ssh/id"
expect "another login dir unreadable" no /bin/cat "$fh/.gemini/token"
expect "its own login dir, under a denied glob, readable again" ok /bin/cat "$login/token"
expect "its own login dir writable" ok /usr/bin/touch "$login/new"
expect "snapshot writable" ok /usr/bin/touch "$snap/new"
expect "scratch writable" ok /usr/bin/touch "$scratch/new"
expect "the rest of the home is read-only" no /usr/bin/touch "$fh/other/escape"
expect "a new file in the home is refused" no /usr/bin/touch "$fh/escape"
touch "$fh/control" && /usr/bin/touch "$fh/other/control" && echo "ok   (control: the same writes work outside the box)" ||
  { echo "FAIL control writes fail outside the box"; fail=1; }
expect "the system is read-only" no /usr/bin/touch /usr/local/escape
expect "launchctl (a way to start a job outside the box) does not run" no /bin/launchctl list
# a copy of launchctl is not on the exec deny list: it must not start a job (which launchd runs outside the box) either
cp /bin/launchctl "$scratch/lc"; label=sbxtest.$$
inbox "$scratch/lc" submit -l "$label" -- /usr/bin/touch "$fh/escaped" >/dev/null 2>&1 || true
for _ in 1 2 3 4 5 6 7 8 9 10; do [[ -e $fh/escaped ]] && break; sleep 0.5; done
launchctl remove "$label" >/dev/null 2>&1 || true
if [[ -e $fh/escaped ]]; then echo "FAIL a copied launchctl started a job outside the box"; fail=1
else echo "ok   a copied launchctl starts no job outside the box"; fi
expect "open (LaunchServices) does not run" no /usr/bin/open -a Finder
expect "osascript (Apple Events) does not run" no /usr/bin/osascript -e 'return 1'
expect "an https request works inside the box (TLS and DNS)" ok /usr/bin/curl -sS -m 20 -o /dev/null https://github.com
expect "/dev/null still works" ok /bin/sh -c 'echo x >/dev/null'
sock() {  # <dir>: connect to a unix socket listening there (the listener runs outside the box)
  python3 -I - "$1" <<'EOF' &
import os, socket, sys
p = os.path.join(sys.argv[1], "s")
s = socket.socket(socket.AF_UNIX); s.bind(p); s.listen(1); s.settimeout(20)
try:
    s.accept()
except OSError:
    pass
EOF
  local lp=$! rc=0
  for _ in 1 2 3 4 5 6 7 8 9 10; do [[ -S $1/s ]] && break; sleep 0.3; done
  inbox /usr/bin/python3 -I -c 'import socket,sys; c=socket.socket(socket.AF_UNIX); c.settimeout(5); c.connect(sys.argv[1])' "$1/s" \
    >/dev/null 2>&1 || rc=$?
  kill "$lp" 2>/dev/null || true; wait "$lp" 2>/dev/null || true; rm -f "$1/s"
  return "$rc"
}
if sock "$fh/other"; then echo "FAIL a unix socket under the home is reachable"; fail=1; else echo "ok   a unix socket under the home is refused"; fi
if sock "$scratch"; then echo "ok   a unix socket in the scratch dir is reachable"; else echo "FAIL a unix socket in scratch is refused"; fail=1; fi
expect "the network is open (a local TCP connection)" ok /usr/bin/python3 -I -c '
import socket
a = socket.socket(); a.bind(("127.0.0.1", 0)); a.listen(1)
socket.create_connection(a.getsockname(), timeout=5).close()'
exit "$fail"
