#!/usr/bin/env bash
# delegate.sh and budget.py must name CLAUDE_CONFIG_DIR for every Claude account: on macOS an unset one is a
# separate Keychain login from the explicit ~/.claude that cper uses. A stub `claude` records what it was given.
set -Eeuo pipefail
unset DELEGATE_DEPTH  # the tests may themselves run inside a delegated run
unset "${!DELEGATE_LIMIT_@}"
export DELEGATE_LIMITS_FILE=/dev/null  # this machine's limits do not change the test
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/home/.local/share/laptop-setup"
# A personal machine, where the personal2 accounts exist (test_cli.py covers the work-machine refusal).
echo '{"profile": "personal"}' >"$tmp/home/.local/share/laptop-setup/machine.json"
cat >"$tmp/bin/claude" <<'STUB'
#!/usr/bin/env bash
echo "${CLAUDE_CONFIG_DIR-UNSET}" >>"$STUB_LOG"
echo '{"type":"rate_limit_event","rate_limit_info":{"unifiedWindows":{"seven_day":{"utilization":0.08,"resetsAt":1795510800}}}}'
STUB
chmod +x "$tmp/bin/claude"
export STUB_LOG=$tmp/log PATH=$tmp/bin:$PATH HOME=$tmp/home CLAUDE_CONFIG_DIR=/parent/session/dir
echo hi >"$tmp/prompt"
fail=0
expect() {  # <what> <want>; each check reads only the call just made (the log is cleared before it)
  local got; got=$(tail -n1 "$STUB_LOG" 2>/dev/null); got=${got:-NOT CALLED}
  if [[ $got == "$2" ]]; then echo "ok   $1"; else echo "FAIL $1: CLAUDE_CONFIG_DIR=$got, want $2"; fail=1; fi
}
for acct in personal personal2; do
  want=$HOME/.claude; [[ $acct == personal2 ]] && want=$HOME/.claude-per2
  : >"$STUB_LOG"
  DELEGATE_SHARED_OK=1 bash "$root/skills/delegate/scripts/delegate.sh" "claude:$acct" "$tmp/prompt" "$tmp/out-$acct" >/dev/null || true
  expect "delegate claude:$acct run" "$want"
  : >"$STUB_LOG"
  python3 -I "$root/skills/delegate/scripts/budget.py" --fresh "claude:$acct" >/dev/null
  # budget never reads a shared account (each read is a request on its owner's account); a run's own check does.
  [[ $acct == personal2 ]] && want="NOT CALLED"
  expect "budget claude:$acct" "$want"
done
# Unknown tools fail fast with `unsupported` (exit 2).
rc=0; err=$(bash "$root/skills/delegate/scripts/delegate.sh" foo:work "$tmp/prompt" "$tmp/out-foo" 2>&1) || rc=$?
if [[ $rc == 2 && $err == "unsupported: foo:work"* ]]; then echo "ok   unknown tool unsupported"; else echo "FAIL unknown tool: rc=$rc $err"; fail=1; fi
# A failing tool gives exactly one FAIL line (both fallback models fail), leaves no out-file and terminates.
mkdir -p "$tmp/home/.codex"
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho call >>"$STUB_LOG.codex"; echo "line one\nYou have hit your limit" >&2; exit 1\n' >"$tmp/bin/codex"
chmod +x "$tmp/bin/codex"
rc=0; err=$(timeout 30 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-codex" 2>&1) || rc=$?
# Both of codex:work's models are tried: a failing tool must not end the script before the fallback.
if [[ $rc == 1 && $(grep -c . <<<"$err") == 1 && $err == "FAIL codex:work: "*"hit your limit"* && ! -e $tmp/out-codex &&
      $(grep -c call "$STUB_LOG.codex") == 2 ]]; then
  echo "ok   failed run prints one FAIL line"; else echo "FAIL failed run: rc=$rc $err"; fail=1; fi
# A timeout ends the run: the fallback model is not started with a fresh full timeout, and the failure is exit 124. A
# tool that ignores the TERM is KILLed after the grace period (here 1 s) instead of hanging the run for good.
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho call >>"$STUB_LOG.codex"; sleep 30\n' >"$tmp/bin/codex"
: >"$STUB_LOG.codex"
rc=0; err=$(DELEGATE_TIMEOUT=1 timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-to" 2>&1) || rc=$?
if [[ $rc == 1 && $(grep -c call "$STUB_LOG.codex") == 1 && $err == "FAIL codex:work: "*"exited 124"* && ! -e $tmp/out-to ]]; then
  echo "ok   a timeout does not try the next model"; else echo "FAIL timeout cascade: rc=$rc calls=$(grep -c call "$STUB_LOG.codex") $err"; fail=1; fi
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho call >>"$STUB_LOG.codex"; trap "" TERM; while :; do sleep 0.2; done\n' >"$tmp/bin/codex"
: >"$STUB_LOG.codex"
rc=0; err=$(DELEGATE_TIMEOUT=1 DELEGATE_KILL_GRACE=1 timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-to" 2>&1) || rc=$?
if [[ $rc == 1 && $(grep -c call "$STUB_LOG.codex") == 1 && $err == "FAIL codex:work: "*"exited 124"* ]]; then
  echo "ok   a tool that ignores TERM is killed"; else echo "FAIL TERM ignored: rc=$rc calls=$(grep -c call "$STUB_LOG.codex") $err"; fail=1; fi
# A DELEGATE_KILL_GRACE that is not whole seconds falls back to the default instead of breaking the run.
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho "VERDICT: ok" >"$(echo "$@" | sed "s/.*-o \\([^ ]*\\) .*/\\1/")"\n' >"$tmp/bin/codex"
rc=0; err=$(DELEGATE_KILL_GRACE=soon timeout 30 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-kg" 2>&1) || rc=$?
if [[ $rc == 0 && -s $tmp/out-kg ]]; then echo "ok   a bad kill grace falls back to the default"; else echo "FAIL bad kill grace: rc=$rc $err"; fail=1; fi
# A sign-in failure is judged from codex's own ERROR: line only and ends with delegate's marker (exit 3); the same
# words echoed from a prompt or a reviewed file are not a sign-in failure.
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho "ERROR: unexpected status 401 Unauthorized: Incorrect API key" >&2; exit 1\n' >"$tmp/bin/codex"
rc=0; err=$(timeout 30 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-auth" 2>&1) || rc=$?
if [[ $rc == 3 && $(tail -n1 <<<"$err") == "signin failed: codex:work (ERROR: unexpected status 401"* &&
      ! -e $tmp/out-auth ]]; then
  echo "ok   sign-in failure marked"; else echo "FAIL sign-in failure: rc=$rc $err"; fail=1; fi
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho "> check the 401 unauthorized path; not logged in users"; echo "ERROR: stream disconnected" >&2; exit 1\n' >"$tmp/bin/codex"
rc=0; err=$(timeout 30 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-auth2" 2>&1) || rc=$?
if [[ $rc == 1 && $err != *"signin failed"* ]]; then echo "ok   echoed words are not a sign-in failure"
else echo "FAIL echoed words marked: rc=$rc $err"; fail=1; fi
# A limit the CLI itself reports (its own ERROR: line) is marked "limit reached [...]" in the FAIL line, for delegate-cli
# to read the reset from; the same words in the child's answer are not.
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho "ERROR: You hit your usage limit, or try again at Dec 30th, 2026 4:46 AM." >&2; exit 1\n' >"$tmp/bin/codex"
rc=0; err=$(timeout 30 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-lim" 2>&1) || rc=$?
if [[ $rc == 1 && $err == "FAIL codex:work: limit reached [ERROR: You hit your usage limit, or try again at Dec 30th, 2026 4:46 AM.] ..."* ]]; then
  echo "ok   a limit the CLI reports is marked with its reset"; else echo "FAIL limit marker: rc=$rc $err"; fail=1; fi
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho "> the usage limit resets: try again at Jan 20th, 2027 4:46 AM"; echo "ERROR: stream disconnected" >&2; exit 1\n' >"$tmp/bin/codex"
rc=0; err=$(timeout 30 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-lim2" 2>&1) || rc=$?
if [[ $rc == 1 && $err != *"limit reached ["* ]]; then echo "ok   a child's words about a limit are not marked"
else echo "FAIL child words marked: rc=$rc $err"; fail=1; fi
# A CLI that is not installed is named as that (exit 127, no sign-in marker), not reported as a failed run. PATH has
# only the tools delegate.sh needs before it starts the CLI.
mkdir -p "$tmp/sys"
for c in bash env dirname mkdir chmod rm grep python3 cat sed tr mktemp head tail awk cut sort timeout; do
  ln -sf "$(command -v "$c")" "$tmp/sys/$c"
done
rc=0; err=$(PATH=$tmp/sys timeout 30 "$tmp/sys/bash" "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-nobin" 2>&1) || rc=$?
if [[ $rc == 127 && $err == "FAIL codex:work: codex is not installed (not on PATH)" && ! -e $tmp/out-nobin ]]; then
  echo "ok   a missing CLI is named, not a failed run"; else echo "FAIL missing CLI: rc=$rc $err"; fail=1; fi
# Stock macOS has no `timeout`: Homebrew's `gtimeout` serves, and with neither the run is a local install fault (no
# other account would fare better), not a failed run of the CLI.
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho call >>"$STUB_LOG.codex"; exit 1\n' >"$tmp/sys/codex"
chmod +x "$tmp/sys/codex"
# A wrapper, not a symlink: Rust coreutils (uutils) rejects being invoked through argv[0]=gtimeout.
rm "$tmp/sys/timeout"
printf '#!/bin/sh\nexec "%s" "$@"\n' "$(command -v timeout)" >"$tmp/sys/gtimeout"
chmod +x "$tmp/sys/gtimeout"
: >"$STUB_LOG.codex"
rc=0; err=$(timeout 30 env PATH="$tmp/sys" "$tmp/sys/bash" "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-gto" 2>&1) || rc=$?
if [[ $rc == 1 && $(grep -c call "$STUB_LOG.codex") -ge 1 && $err != *"command not found"* ]]; then
  echo "ok   gtimeout stands in for a missing timeout"; else echo "FAIL gtimeout: rc=$rc $err"; fail=1; fi
rm "$tmp/sys/gtimeout"
: >"$STUB_LOG.codex"
rc=0; err=$(timeout 30 env PATH="$tmp/sys" "$tmp/sys/bash" "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-noto" 2>&1) || rc=$?
if [[ $rc == 2 && $err == "FAIL codex:work: local install fault: GNU timeout is not on PATH"* && ! -s $STUB_LOG.codex &&
      ! -e $tmp/out-noto ]]; then
  echo "ok   no timeout at all is an install fault"; else echo "FAIL no timeout: rc=$rc $err"; fail=1; fi
rm "$tmp/sys/codex"
# Nothing of the caller's session reaches a child (messaging token, session ids, account, backend, markers), the
# child cannot delegate again, and a shared account is never started outside `delegate run`.
cat >"$tmp/bin/codex" <<'STUB'
#!/usr/bin/env bash
out=; while (($#)); do [[ $1 == -o ]] && out=$2; shift; done
{ env | cut -d= -f1; echo "delegate=$(command -v delegate)"
  echo "sign=$(git config --get commit.gpgsign),$(git config --get tag.gpgsign)"; } >"$out"
STUB
chmod +x "$tmp/bin/codex"
mkdir -p "$tmp/home/.codex-personal"
CLAUDECODE=1 CLAUDE_CODE_MESSAGING_TOKEN=secret CLAUDE_CODE_SESSION_ID=s ANTHROPIC_VERTEX_PROJECT_ID=p \
  CODEX_THREAD_ID=t ANTIGRAVITY_AGENT=1 DELEGATE_SHARED_OK=1 OPENAI_API_KEY=k CODEX_API_KEY=k SSH_AUTH_SOCK=/s \
  GH_TOKEN=g GITHUB_TOKEN=g GITHUB_PERSONAL_ACCESS_TOKEN=g GITLAB_TOKEN=g \
  bash "$root/skills/delegate/scripts/delegate.sh" codex:personal "$tmp/prompt" "$tmp/out-env" >/dev/null
leaked=$(grep -E '^(CLAUDE|ANTHROPIC_|ANTIGRAVITY_|OPENAI_)|^(CODEX_THREAD_ID|DELEGATE_SHARED_OK|CODEX_API_KEY|SSH_AUTH_SOCK|GH_TOKEN|GITHUB_TOKEN|GITHUB_PERSONAL_ACCESS_TOKEN|GITLAB_TOKEN)$' "$tmp/out-env" || true)
if [[ -z $leaked ]] && grep -qx DELEGATE_DEPTH "$tmp/out-env" && grep -qx GH_CONFIG_DIR "$tmp/out-env" &&
   grep -q '^delegate=.*/nodelegate/delegate$' "$tmp/out-env"
then echo "ok   child env carries no session and cannot delegate"; else echo "FAIL child env: ${leaked//$'\n'/ }"; fail=1; fi
# No one can touch a signing key for a child: its commits and tags are unsigned, whatever the user's git config says.
if grep -qx 'sign=false,false' "$tmp/out-env"; then echo "ok   a child commits unsigned"
else echo "FAIL child signing: $(grep '^sign=' "$tmp/out-env")"; fail=1; fi

# A codex write sandbox leaves empty .git and .codex dirs in $TMPDIR when killed: a --write run gets its own.
printf '#!/usr/bin/env bash\nout=; while (($#)); do [[ $1 == -o ]] && out=$2; shift; done\necho "$TMPDIR" >"$out"\n' >"$tmp/bin/codex"
TMPDIR=$tmp DELEGATE_WRITE=1 bash "$root/skills/delegate/scripts/delegate.sh" codex:personal "$tmp/prompt" "$tmp/out-w" >/dev/null
TMPDIR=$tmp bash "$root/skills/delegate/scripts/delegate.sh" codex:personal "$tmp/prompt" "$tmp/out-ro" >/dev/null
if [[ $(<"$tmp/out-w") == "$tmp/out-w.tmp" && -d $tmp/out-w.tmp && $(<"$tmp/out-ro") == "$tmp" ]]
then echo "ok   a codex write run has its own temp dir"
else echo "FAIL codex temp dir: write $(<"$tmp/out-w"), read-only $(<"$tmp/out-ro")"; fail=1; fi
rc=0; err=$(DELEGATE_DEPTH=1 bash "$root/skills/delegate/scripts/delegate.sh" codex:personal "$tmp/prompt" 2>&1) || rc=$?
if [[ $rc == 2 && $err == *"inside a delegated run"* ]]; then echo "ok   no delegation at depth 1"; else echo "FAIL depth: rc=$rc $err"; fail=1; fi
rc=0; err=$(bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 "$tmp/prompt" 2>&1) || rc=$?
if [[ $rc == 2 && $err == *"shared account"* ]]; then echo "ok   shared account needs delegate run"; else echo "FAIL shared: rc=$rc $err"; fail=1; fi
rc=0; err=$(DELEGATE_SHARED_OK=1 DELEGATE_WRITE=1 bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 "$tmp/prompt" 2>&1) || rc=$?
if [[ $rc == 2 && $err == *"read-only"* ]]; then echo "ok   shared account is read-only"; else echo "FAIL shared write: rc=$rc $err"; fail=1; fi
for reply in "Not logged in ·" "Login expired ·" "OAuth token revoked ·" "Invalid API key ·" "Failed to authenticate:"; do
  printf '#!/bin/sh\necho "%s Please run /login"; exit 1\n' "$reply" >"$tmp/bin/claude"; chmod +x "$tmp/bin/claude"
  rc=0; err=$(bash "$root/skills/delegate/scripts/delegate.sh" claude:personal "$tmp/prompt" "$tmp/out-nl" 2>&1) || rc=$?
  if [[ $rc == 3 && $err == *"signin failed: claude:personal ($reply"* ]]; then echo "ok   claude: $reply is marked"
  else echo "FAIL claude $reply: rc=$rc $err"; fail=1; fi
done
printf '#!/bin/sh\necho "Not logged in users can still view billing."; exit 1\n' >"$tmp/bin/claude"
rc=0; err=$(bash "$root/skills/delegate/scripts/delegate.sh" claude:personal "$tmp/prompt" "$tmp/out-nl" 2>&1) || rc=$?
if [[ $rc == 1 && $err != *"signin failed"* ]]; then echo "ok   claude: an answer opening like a login reply is not marked"
else echo "FAIL claude answer marked: rc=$rc $err"; fail=1; fi
# The caller's environment cannot loosen a shared account's caps: model, effort, spend and time are clamped.
cat >"$tmp/bin/claude" <<'STUB'
#!/usr/bin/env bash
echo "$*" >"$STUB_LOG.args"
echo ok
STUB
chmod +x "$tmp/bin/claude"
DELEGATE_SHARED_OK=1 DELEGATE_MODEL=opus DELEGATE_EFFORT=max DELEGATE_MAX_USD=50 DELEGATE_TIMEOUT=99999 \
  bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 "$tmp/prompt" "$tmp/out-shared" >/dev/null
args=$(cat "$STUB_LOG.args")
if [[ $args == *"--max-budget-usd 1 "* && $args == *"--model sonnet "* && $args == *"--effort medium "* &&
      $args != *opus* && $args == *"--tools Read,Grep,Glob,Bash,WebFetch,WebSearch"* &&
      $args == *"Bash(ls:*)"* && $args == *"/rgs:*)"* && $args != *dangerously* && $args != *" Bash "* ]]
then echo "ok   shared caps cannot be raised"; else echo "FAIL shared caps: $args"; fail=1; fi
DELEGATE_SHARED_OK=1 DELEGATE_MAX_USD=0.25 bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 \
  "$tmp/prompt" "$tmp/out-shared" >/dev/null
if [[ $(cat "$STUB_LOG.args") == *"--max-budget-usd 0.25 "* ]]; then echo "ok   shared cap can be lowered"
else echo "FAIL shared cap lower: $(cat "$STUB_LOG.args")"; fail=1; fi
rc=0; err=$(DELEGATE_TIMEOUT=0 bash "$root/skills/delegate/scripts/delegate.sh" codex:personal "$tmp/prompt" 2>&1) || rc=$?
if [[ $rc == 2 && $err == *"bad DELEGATE_TIMEOUT"* ]]; then echo "ok   timeout 0 refused"; else echo "FAIL timeout 0: rc=$rc $err"; fail=1; fi
mkdir -p "$tmp/repo" && git -C "$tmp/repo" init -q && echo x >"$tmp/repo/f" && git -C "$tmp/repo" add f &&
  git -C "$tmp/repo" -c user.name=t -c user.email=t@t -c commit.gpgsign=false commit -qm i
printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\necho "$*" >"$STUB_LOG.args"\n' >"$tmp/bin/codex"
: >"$STUB_LOG.args"; mkdir -p "$tmp/home/.codex-personal2"
DELEGATE_SHARED_OK=1 bash "$root/skills/delegate/scripts/delegate.sh" codex:personal2 "$tmp/prompt" "$tmp/out-shared" >/dev/null 2>"$tmp/err-shared" || true
if [[ $(cat "$STUB_LOG.args") == *"-c agents.enabled=false --disable multi_agent --disable multi_agent_v2"* && $(cat "$STUB_LOG.args") == *"--ignore-user-config --ignore-rules"* ]]; then echo "ok   a shared Codex run starts no subagents"
else echo "FAIL shared codex agents: $(head -c 600 "$STUB_LOG.args" "$tmp/err-shared")"; fail=1; fi
# Another person's account gets one model try (each would get the whole spend cap), no subagents and the set kill grace.
printf '#!/usr/bin/env bash\necho x >>"$STUB_LOG.calls"\nexit 1\n' >"$tmp/bin/claude"
: >"$STUB_LOG.calls"
DELEGATE_SHARED_OK=1 DELEGATE_SHARED_LAPSE=1 DELEGATE_TIER=top \
  bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 "$tmp/prompt" "$tmp/out-shared" >/dev/null 2>&1 || true
if [[ $(wc -l <"$STUB_LOG.calls") -eq 1 ]]; then echo "ok   a shared run tries one model"
else echo "FAIL shared tries: $(wc -l <"$STUB_LOG.calls")"; fail=1; fi
printf '#!/usr/bin/env bash\necho "$*" >"$STUB_LOG.args"\necho ok\n' >"$tmp/bin/claude"
(cd "$tmp/repo" && DELEGATE_SHARED_OK=1 DELEGATE_SNAPSHOT=$(pwd -P) \
  bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 "$tmp/prompt" "$tmp/out-shared" >/dev/null)
# (without a sandbox the run gets the read-only --tools list, which has none either)
args=$(cat "$STUB_LOG.args")
if [[ $args == *"--disallowedTools Bash(git push:*) Agent Workflow"* || $args == *"--tools Read,Grep,Glob,Bash,WebFetch,WebSearch "* ]]
then
  if [[ $args == *--disallowedTools* ]]; then echo "ok   a shared snapshot run starts no subagents"
  else echo "skip a shared snapshot run starts no subagents (no Claude sandbox here)"; fi
else echo "FAIL shared agents: $(head -c 600 "$STUB_LOG.args")"; fail=1; fi
printf '#!/usr/bin/env bash\ntrap "" TERM\nsleep 20 & wait\nsleep 20\n' >"$tmp/bin/claude"
t0=$SECONDS
DELEGATE_SHARED_OK=1 DELEGATE_TIMEOUT=1 DELEGATE_KILL_GRACE=15 DELEGATE_LIMIT_KILL_GRACE=1 \
  bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 "$tmp/prompt" "$tmp/out-shared" >/dev/null 2>&1 || true
if ((SECONDS - t0 < 10)); then echo "ok   a shared run's kill grace cannot be raised"
else echo "FAIL shared grace: $((SECONDS - t0))s"; fail=1; fi
# A run that fails before it starts (a repository with no commit) leaves no run directory behind.
mkdir -p "$tmp/empty" && git -C "$tmp/empty" init -q
before=$(find "$tmp/home/.cache/delegate/runs" -mindepth 1 -maxdepth 1 2>/dev/null | wc -l || true)
rc=0; err=$(cd "$tmp/empty" && python3 -I "$root/skills/delegate/scripts/delegate-cli" run --group personal --kind review \
  --target codex:personal --prompt "VERDICT: x" 2>&1) || rc=$?
after=$(find "$tmp/home/.cache/delegate/runs" -mindepth 1 -maxdepth 1 2>/dev/null | wc -l || true)
if [[ $rc != 0 && $err == *"no commit yet"* && $before == "$after" ]]; then echo "ok   a failed start leaves no run directory"
else echo "FAIL failed start: rc=$rc before=$before after=$after $err"; fail=1; fi
# A codex --write run's own temp dir (delegate.sh) is removed once the child exits, not left for the 7-day sweep.
printf '#!/usr/bin/env bash\nout=; while (($#)); do [[ $1 == -o ]] && out=$2; shift; done\nmkdir -p "$TMPDIR/clone" && echo x >"$TMPDIR/clone/f"\necho "VERDICT: ok" >"$out"\n' >"$tmp/bin/codex"
run=$(cd "$tmp/repo" && python3 -I "$root/skills/delegate/scripts/delegate-cli" run --group personal --kind review \
  --target codex:personal --write --in-place --prompt "VERDICT: x" | head -1)
rc=0; out=$(python3 -I "$root/skills/delegate/scripts/delegate-cli" wait "$run" --timeout 30) || rc=$?
if [[ $rc == 0 && -s $run/1.md && -z $(ls -d "$run"/*.tmp 2>/dev/null) ]]; then echo "ok   a codex write run's temp dir is removed"
else echo "FAIL codex temp dir kept: rc=$rc $out $(ls "$run")"; fail=1; fi
# A killed run finishes: the child is stopped, every target reads FAIL, the snapshot is removed, and wait returns.
printf '#!/bin/sh\nsleep 60\n' >"$tmp/bin/codex"; chmod +x "$tmp/bin/codex"
run=$(cd "$tmp/repo" && python3 -I "$root/skills/delegate/scripts/delegate-cli" run --group personal --kind review \
  --target codex:personal --prompt "VERDICT: x" | head -1)
sleep 2
pid=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' "$run/plan.json")
kill "$pid"
rc=0; out=$(python3 -I "$root/skills/delegate/scripts/delegate-cli" wait "$run" --timeout 20) || rc=$?
if [[ $rc == 1 && $out == *"FAIL codex:personal"* && ! -e $run/src ]] && ! pgrep -f "$tmp/bin/codex" >/dev/null
then echo "ok   killed run finishes and cleans up"; else echo "FAIL killed run: rc=$rc $out $(ls "$run")"; fail=1; fi
# A supervisor killed outright (SIGKILL, OOM) leaves its child running: the next `wait` stops it. The patch base
# died with the supervisor, so the snapshot is kept for recovery, not diffed or removed.
run=$(cd "$tmp/repo" && python3 -I "$root/skills/delegate/scripts/delegate-cli" run --group personal --kind review \
  --target codex:personal --prompt "VERDICT: x" | head -1)
sleep 2
pid=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' "$run/plan.json")
kill -KILL "$pid"
sleep 1
rc=0; out=$(python3 -I "$root/skills/delegate/scripts/delegate-cli" wait "$run" --timeout 5) || rc=$?
sleep 1
if [[ $rc == 1 && $out == *"the run was killed"* && $out == *"recover the edits"* && -d $run/src ]] && ! pgrep -f "$tmp/bin/codex" >/dev/null
then echo "ok   SIGKILLed run is stopped and its snapshot kept"; else echo "FAIL SIGKILLed run: rc=$rc $out"; fail=1; fi
# A logged-out agy opens a sign-in page through xdg-open or $BROWSER on every call; no agy run may reach a browser.
mkdir -p "$tmp/home/.gemini" "$tmp/home/.gemini-per2"
# Recorders stand in for every opener, and the displays are fake, so even a regression opens nothing real.
for opener in xdg-open open sensible-browser x-www-browser www-browser gnome-open kde-open; do
  printf '#!/bin/sh\necho "$*" >>"%s"\n' "$tmp/opened" >"$tmp/bin/$opener"; chmod +x "$tmp/bin/$opener"
done
cat >"$tmp/bin/agy" <<'STUB'
#!/bin/sh
[ "$1" = models ] || echo run >>"$STUB_LOG.runs"  # model listings (models.py) are not runs, but must not open one either
for o in xdg-open open sensible-browser x-www-browser www-browser gnome-open kde-open; do $o https://example.invalid/login; done
"${BROWSER:-xdg-open}" https://example.invalid/login
# WAYLAND_DISPLAY must be set and empty: unset, libwayland falls back to wayland-0.
[ -z "${DISPLAY-}" ] && [ "${WAYLAND_DISPLAY-unset}" = "" ] || echo "display: ${DISPLAY-} ${WAYLAND_DISPLAY-unset}" >>"$STUB_LOG"
echo "Authentication required"
STUB
chmod +x "$tmp/bin/agy"
for acct in personal personal2; do
  : >"$STUB_LOG"; : >"$STUB_LOG.runs"
  rc=0; err=$(DISPLAY=:99 WAYLAND_DISPLAY=delegate-test BROWSER=$tmp/bin/xdg-open DELEGATE_TIMEOUT=20 \
    timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" "agy:$acct" "$tmp/prompt" "$tmp/out-agy-$acct" 2>&1) || rc=$?
  # A signed-out reply is a failure, not an answer, and the fallback model is not tried (same login).
  if [[ $rc == 3 && $(tail -n1 <<<"$err") == "signin failed: agy:$acct (login prompt)" && ! -e $tmp/out-agy-$acct &&
        $(grep -c . "$STUB_LOG.runs") == 1 ]]
  then echo "ok   agy:$acct signed out fails once"; else echo "FAIL agy:$acct signed out: rc=$rc runs=$(grep -c . "$STUB_LOG.runs") $err"; fail=1; fi
  out=$(DISPLAY=:99 WAYLAND_DISPLAY=delegate-test BROWSER=$tmp/bin/xdg-open \
    timeout 60 python3 -I "$root/skills/delegate/scripts/budget.py" --fresh "agy:$acct") || true
  [[ $out == *"logged out: run"* ]] || { echo "FAIL agy:$acct budget does not say logged out: $out"; fail=1; }
  if [[ ! -e $tmp/opened && ! -s $STUB_LOG ]]; then echo "ok   agy:$acct never opens a browser"
  else echo "FAIL agy:$acct reached a browser: $(cat "$tmp/opened" "$STUB_LOG" 2>/dev/null)"; fail=1; fi
done
# A copy that lost the shims' exec bits must refuse to run agy rather than fall through to a real opener.
cp -R "$root/skills/delegate/scripts" "$tmp/copy"; chmod -x "$tmp/copy/nobrowser/xdg-open"
rc=0; err=$(DELEGATE_TIMEOUT=20 timeout 60 bash "$tmp/copy/delegate.sh" agy:personal "$tmp/prompt" "$tmp/out-copy" 2>&1) || rc=$?
out=$(timeout 60 python3 -I "$tmp/copy/budget.py" --fresh agy:personal) || true
if [[ $rc == 2 && $err == "FAIL agy:personal: local install fault: "*shims* && $out == *"error: RuntimeError"* && ! -e $tmp/opened ]]; then
  echo "ok   missing shims refuse agy"; else echo "FAIL missing shims: rc=$rc $err | $out"; fail=1; fi
# Model choice: codex lists gpt-new first; it is refused (remembered for a week), gpt-mid hits a quota error whose
# transcript quotes refusal phrases (not remembered), and the static fallback answers.
cat >"$tmp/bin/codex" <<'STUB'
#!/bin/sh
if [ "$1" = debug ]; then
  echo '{"models":[{"slug":"gpt-new","visibility":"list","priority":1},{"slug":"gpt-mid","visibility":"list","priority":2},{"slug":"gpt-5.6-luna","visibility":"list","priority":3}]}'
  exit 0
fi
m=''; prev=''; out=''
for a in "$@"; do [ "$prev" = -m ] && m=$a; [ "$prev" = -o ] && out=$a; prev=$a; done
echo "$m" >>"$STUB_LOG.models"
case $m in
  gpt-new) echo "ERROR: The 'gpt-new' model is not supported when using Codex with a ChatGPT account." >&2; exit 1 ;;
  gpt-mid) printf 'user: does the model is not supported text matter? model_not_found\nERROR: You have hit your usage limit\n' >&2; exit 1 ;;
  *) echo "VERDICT: ok" >"$out" ;;
esac
STUB
chmod +x "$tmp/bin/codex"; : >"$STUB_LOG.models"
state=$tmp/home/.cache/delegate/models.json
: >"$state"  # forget the failed listing the earlier codex stub left cached
rc=0; err=$(timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-models" 2>&1) || rc=$?
if [[ $rc == 0 && $(tr '\n' ' ' <"$STUB_LOG.models") == "gpt-new gpt-mid gpt-5.6-luna " ]] &&
   jq -e '.denied["codex:work"] | has("gpt-new") and (has("gpt-mid") | not)' "$state" >/dev/null &&
   jq -e '.good["codex:work"] == "gpt-5.6-luna"' "$state" >/dev/null; then
  : >"$STUB_LOG.models"
  timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$tmp/prompt" "$tmp/out-models2" >/dev/null 2>&1 || true
  if [[ $(tr '\n' ' ' <"$STUB_LOG.models") == "gpt-mid gpt-5.6-luna " ]]; then echo "ok   newest models first, a refusal remembered"
  else echo "FAIL refused model retried: $(cat "$STUB_LOG.models")"; fail=1; fi
else echo "FAIL model choice: rc=$rc tried=$(tr '\n' ' ' <"$STUB_LOG.models") $err $(cat "$state" 2>/dev/null)"; fail=1; fi
# Sign-in failures only from the CLI's own final error on its own non-zero exit; never from an answer, an echoed line,
# a timeout, or an earlier error line.
signin() {  # <name> <tool:account> <want marked: yes|no>
  local rc=0 err; err=$(timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" "$2" "$tmp/prompt" "$tmp/out-si" 2>&1) || rc=$?
  local got=no; [[ $(tail -n1 <<<"$err") == "signin failed: $2"* ]] && got=yes
  if [[ $got == "$3" ]]; then echo "ok   $1"; else echo "FAIL $1: rc=$rc marked=$got $err"; fail=1; fi
}
stub() { printf '#!/bin/sh\n[ "$1" = debug ] && exit 1\n[ "$1" = models ] && exit 1\n%s\n' "$2" >"$tmp/bin/$1"; chmod +x "$tmp/bin/$1"; }
stub codex 'echo "ERROR: unexpected status 401 Unauthorized" >&2; echo "ERROR: stream disconnected" >&2; exit 1'
signin "codex: an earlier 401 line is not codex's final error" codex:work no
stub codex 'echo "ERROR: unexpected status 401 Unauthorized" >&2; exit 124'
signin "codex: a timeout after a 401 line is not a sign-in failure" codex:work no
stub codex 'echo "ERROR: unexpected status 401 Unauthorized" >&2; exit 1'
signin "codex: its own final 401 is" codex:work yes
mkdir -p "$tmp/home/.claude"
stub claude 'echo "API Error: 401 OAuth token has expired"; exit 0'
signin "claude: an API Error reply with exit 0 is not" claude:personal no
stub claude 'echo "Here is the review."; echo "API Error: 401 OAuth token has expired"; exit 1'
signin "claude: API Error past the first line is not" claude:personal no
stub claude 'echo "API Error: 401 OAuth token has expired"; exit 1'
signin "claude: its own API Error 401 on exit 1 is" claude:personal yes
[[ -e $tmp/out-si.err ]] && echo "ok   the .err file is kept" || { echo "FAIL the .err file is gone"; fail=1; }
stub agy 'echo "The answer: the header reads"; echo "Authentication required for /admin"'
signin "agy: an answer mentioning the phrase is not" agy:personal no
# The model that answered is reported on stdout.
stub claude 'for a in "$@"; do [ "$prev" = --model ] && echo "$a" >>"$STUB_LOG.model"; prev=$a; done; echo "VERDICT: ok"'
first_model() {  # <what> <want> [VAR=value ...]
  local what=$1 want=$2 got out; shift 2
  : >"$STUB_LOG.model"
  out=$(env "$@" bash "$root/skills/delegate/scripts/delegate.sh" claude:personal "$tmp/prompt" "$tmp/out-rung" 2>/dev/null) || true
  got=$(head -n1 "$STUB_LOG.model")
  if [[ $got == "$want" && $out == *"delegate-model: $want"* ]]; then echo "ok   $what"; else echo "FAIL $what: ran $got, said: $out"; fail=1; fi
}
first_model "a single run starts at the account's first model" sonnet
first_model "DELEGATE_MODEL names the model" haiku DELEGATE_MODEL=haiku
# A fallback model gets the task's own prompt, not one with the read-only preamble added twice.
stub claude 'for a in "$@"; do [ "$prev" = --model ] && m=$a; prev=$a; done; [ "$m" = sonnet ] && exit 1; for a in "$@"; do last=$a; done; printf "%s" "$last" | grep -c "To list and search files"'
out=$(bash "$root/skills/delegate/scripts/delegate.sh" claude:personal "$tmp/prompt" "$tmp/out-dup" 2>/dev/null) || true
if [[ $(cat "$tmp/out-dup" 2>/dev/null) == 1 ]]; then echo "ok   the fallback model's prompt has one preamble"
else echo "FAIL fallback prompt: $(cat "$tmp/out-dup" 2>/dev/null) $out"; fail=1; fi
# claude:work's monthly quota. A review tries Sonnet, then Haiku: a quota refusal of Sonnet is remembered (until the month
# resets) and the run falls through to Haiku; a rate limit or an overload is not remembered. An audit never runs Haiku.
state=$tmp/home/.cache/delegate/models.json
rm -f "$state"
QUOTA="API Error: 403 the organization's monthly quota is exhausted"
denied_has() { jq -e --arg m "$1" '.denied["claude:work"] | has($m)' "$state" >/dev/null 2>&1; }
no_denied() { ! jq -e '.denied["claude:work"]' "$state" >/dev/null 2>&1; }
# The stub needs the snapshot settings even on hosts without a usable bubblewrap.
stub bwrap 'exit 0'
stub socat 'exit 0'
work_models() {  # <tier> <stub reply for sonnet and opus> -> the models tried, in order
  : >"$STUB_LOG.w"
  : >"$STUB_LOG.unsafe"
  stub claude 'for a in "$@"; do
  [ "$prev" = --model ] && m=$a
  [ "$prev" = --setting-sources ] && [ -z "$a" ] && isolated=1
  [ "$prev" = --tools ] && [ -z "$a" ] && no_tools=1
  [ "$prev" = --settings ] && [ -n "$a" ] && settings=1
  prev=$a; last=$a
done
[ "$isolated" = 1 ] && [ "$settings" = 1 ] && { [ "$last" != "Reply with exactly: ok" ] || [ "$no_tools" = 1 ]; } || echo "$m" >>"$STUB_LOG.unsafe"
echo "$m" >>"$STUB_LOG.w"
[ "$m" = haiku ] && { [ "$last" = "Reply with exactly: ok" ] && echo ok || echo "the answer"; exit 0; }; echo "'"$2"'"; exit 1'
  local wrc=0
  (cd "$tmp/repo" && DELEGATE_WEB=off DELEGATE_SNAPSHOT="$tmp/repo" DELEGATE_TIER=$1 timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" claude:work "$tmp/prompt" "$tmp/out-w" >/dev/null 2>"$STUB_LOG.werr") || wrc=$?
  echo $wrc >"$STUB_LOG.wrc"
  tr '\n' ' ' <"$STUB_LOG.w"
}
check() {  # <name> <ok: 0|1>
  if [[ $2 == 0 ]]; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi
}
got=$(work_models balanced "API Error: 429 rate limit exceeded, overloaded")
rc=0; [[ $got == "sonnet haiku " ]] && no_denied || rc=1; check "claude:work: a rate limit is not probed and not remembered ($got)" $rc
got=$(work_models balanced "$QUOTA")
rc=0; [[ $got == "sonnet sonnet haiku " ]] && denied_has sonnet && ! denied_has haiku || rc=1; check "claude:work: a quota refusal is probed, remembered, and haiku answers ($got)" $rc
rc=0; [[ -s $STUB_LOG.w && ! -s $STUB_LOG.unsafe ]] || rc=1; check "claude:work: fenced quota retries isolate settings and probes have no tools" $rc
got=$(work_models balanced "$QUOTA")
rc=0; [[ $got == "haiku " ]] || rc=1; check "claude:work: after the refusal, straight to haiku ($got)" $rc
# A reply that merely reads like a refusal (text a prompt steered the model to write) is not remembered: the fixed
# probe is answered, so there is no refusal.
rm -f "$state"
stub claude 'for a in "$@"; do [ "$prev" = --model ] && m=$a; prev=$a; last=$a; done
[ "$last" = "Reply with exactly: ok" ] && { echo ok; exit 0; }
[ "$m" = haiku ] && { echo "the answer"; exit 0; }; echo "API Error: 403 the monthly quota is exhausted"; exit 1'
DELEGATE_TIER=balanced timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" claude:work "$tmp/prompt" "$tmp/out-w" >/dev/null 2>&1 || true
rc=0; no_denied || rc=1; check "claude:work: a refusal the probe does not repeat is not remembered" $rc
# An IAM or account-wide fault that haiku cannot get past either remembers nothing.
rm -f "$state"
stub claude 'echo "API Error: 403 the monthly quota is exhausted"; exit 1'
DELEGATE_TIER=balanced timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" claude:work "$tmp/prompt" "$tmp/out-w" >/dev/null 2>&1 || true
rc=0; no_denied || rc=1; check "claude:work: nothing is remembered when haiku fails too" $rc
rm -f "$state"
got=$(work_models balanced "API Error: 429 Quota exceeded for online_prediction_input_tokens_per_minute (RESOURCE_EXHAUSTED)")
rc=0; [[ $got == "sonnet haiku " ]] && no_denied || rc=1; check "claude:work: a per-minute quota is not the monthly one ($got)" $rc
# An audit never falls to haiku: with the better models refused it fails, and a haiku probe shows the account works.
rm -f "$state" "$tmp/out-w"
got=$(work_models top "$QUOTA")
rc=0; [[ $got == "opus opus sonnet sonnet haiku " && ! -s $tmp/out-w ]] && denied_has opus && denied_has sonnet || rc=1; check "claude:work: an audit fails rather than run haiku, and remembers ($got)" $rc
last=$(tail -n1 "$STUB_LOG.werr"); rc=0; [[ $last == "FAIL claude:work: its monthly quota is spent"* && $(cat "$STUB_LOG.wrc") == 1 ]] || rc=1
check "claude:work: a failed audit says the quota is spent (exit 1, not a sign-in failure): $last" $rc
got=$(work_models top "$QUOTA")
rc=0; [[ -z $got && ! -s $tmp/out-w ]] || rc=1; check "claude:work: after the refusal an audit tries nothing ($got)" $rc
# Only Opus refused: the audit runs on Sonnet, and the Opus refusal is remembered (the answer shows the account works).
rm -f "$state" "$tmp/out-w"
stub claude 'for a in "$@"; do [ "$prev" = --model ] && m=$a; prev=$a; last=$a; done; echo "$m" >>"$STUB_LOG.w"
[ "$last" = "Reply with exactly: ok" ] && [ "$m" != opus ] && { echo ok; exit 0; }
[ "$m" = opus ] && { echo "API Error: 403 the monthly quota is exhausted"; exit 1; }; echo "the answer"; exit 0'
: >"$STUB_LOG.w"
DELEGATE_TIER=top timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" claude:work "$tmp/prompt" "$tmp/out-w" >/dev/null 2>&1 || true
got=$(tr '\n' ' ' <"$STUB_LOG.w")
rc=0; [[ $got == "opus opus sonnet " && -s $tmp/out-w ]] && denied_has opus && ! denied_has sonnet || rc=1
check "claude:work: an audit falls from a refused Opus to Sonnet and remembers Opus ($got)" $rc
# Opus refused, then Sonnet fails for another reason: that is not a spent quota.
rm -f "$state" "$tmp/out-w"
stub claude 'for a in "$@"; do [ "$prev" = --model ] && m=$a; prev=$a; last=$a; done
[ "$last" = "Reply with exactly: ok" ] && { echo ok; exit 0; }
[ "$m" = opus ] && { echo "API Error: 403 the monthly quota is exhausted"; exit 1; }; echo "API Error: 500 internal"; exit 1'
DELEGATE_TIER=top timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" claude:work "$tmp/prompt" "$tmp/out-w" >/dev/null 2>"$STUB_LOG.werr" || true
last=$(tail -n1 "$STUB_LOG.werr"); rc=0; [[ $last != *"quota is spent"* ]] || rc=1
check "claude:work: an audit that fails for another reason is not called a spent quota ($last)" $rc
rm -f "$state"
stub claude 'echo "API Error: 403 the monthly quota is exhausted"; exit 1'
DELEGATE_TIER=top timeout 60 bash "$root/skills/delegate/scripts/delegate.sh" claude:work "$tmp/prompt" "$tmp/out-w" >/dev/null 2>&1 || true
rc=0; no_denied || rc=1; check "claude:work: an audit remembers nothing when the haiku probe fails too" $rc
got=$(work_models cheap "x")
rc=0; [[ $got == "haiku " ]] || rc=1; check "claude:work: a lookup runs haiku ($got)" $rc
exit $fail
