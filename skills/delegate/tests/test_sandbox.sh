#!/usr/bin/env bash
# What each CLI is started with: a throwaway snapshot gets freedom to work (any shell command in Claude Code's own OS
# sandbox, codex writing its snapshot, read-only gh through the broker), an in-place run keeps the narrow read-only
# allowlist, and credentials, pushes and the caller's checkout stay out of reach either way. Stub CLIs record their argv.
set -Eeuo pipefail
unset DELEGATE_DEPTH DELEGATE_SNAPSHOT DELEGATE_WRITE
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/home/.local/share/laptop-setup" "$tmp/home/.codex" "$tmp/home/.claude-per2" "$tmp/home/.ssh"
echo '{"profile": "personal"}' >"$tmp/home/.local/share/laptop-setup/machine.json"
printf '%s\n' '#!/usr/bin/env bash' 'printf "%s\n" "$@" >"$STUB_LOG.claude"' \
  'printf "%s\n" "${DELEGATE_GH_SPOOL-nospool}" >"$STUB_LOG.claude.spool"' 'echo "VERDICT: ok"' >"$tmp/bin/claude"
# codex answers through -o FILE; the stub writes it
printf '%s\n' '#!/usr/bin/env bash' 'printf "%s\n" "$@" >"$STUB_LOG.codex"' \
  'printf "%s\n" "${DELEGATE_GH_SPOOL-nospool}" >"$STUB_LOG.codex.spool"' \
  'while [ $# -gt 0 ]; do [ "$1" = -o ] && echo "VERDICT: ok" >"$2"; shift; done' >"$tmp/bin/codex"
# A sandbox that is there: stub bwrap and socat so the check passes on any machine.
printf '#!/bin/sh\nexit 0\n' >"$tmp/bin/bwrap"; cp "$tmp/bin/bwrap" "$tmp/bin/socat"
printf '#!/bin/sh\nexit 0\n' >"$tmp/bin/gh"
chmod +x "$tmp/bin/"*
export STUB_LOG=$tmp/log PATH=$tmp/bin:$PATH HOME=$tmp/home
repo=$tmp/repo; mkdir -p "$repo"; git -C "$repo" init -q; git -C "$repo" -c user.name=t -c user.email=t@e commit -q --allow-empty -m x
echo hi >"$tmp/prompt"
fail=0
check() {  # <what> <log file> <pattern that must match> [-v: pattern that must not]
  if grep -qE -- "$3" "$2" && { [[ -z ${4:-} ]] || ! grep -qE -- "$4" "$2"; }; then echo "ok   $1"
  else echo "FAIL $1: wanted /$3/${4:+ and not /$4/} in $2"; fail=1; fi
}
run() {  # <env assignments...> -- <target>; runs delegate.sh inside the repo, as delegate-cli does
  local -a e=(); while [[ $1 != -- ]]; do e+=("$1"); shift; done; shift
  rm -f "$STUB_LOG".*
  (cd "$repo" && env DELEGATE_TIMEOUT=30 ${e[@]+"${e[@]}"} bash "$root/skills/delegate/scripts/delegate.sh" "$1" "$tmp/prompt" "$tmp/out-$$" >/dev/null 2>&1) || true
  rm -f "$tmp/out-$$" "$tmp/out-$$.err"; rm -r -f "$tmp/out-$$.tmp"
}

# claude, snapshot: any Bash inside the sandbox, credential dirs unreadable, pushes denied, user settings left out
run DELEGATE_SNAPSHOT="$repo" -- claude:personal
log=$STUB_LOG.claude
check "claude snapshot: sandbox on and required" "$log" '"enabled": true, "failIfUnavailable": true'
check "claude snapshot: no unsandboxed retries" "$log" '"allowUnsandboxedCommands": false'
check "claude snapshot: ssh dir unreadable" "$log" "denyRead.*$tmp/home/.ssh"
check "claude snapshot: gh config unreadable" "$log" 'home/.config/gh'
check "claude snapshot: network limited to registries" "$log" '"allowedDomains": \[.*"pypi.org"'
if grep -q '"github.com"' "$log"; then echo "FAIL claude snapshot: github.com is reachable (it takes pushes)"; fail=1
else echo "ok   claude snapshot: github.com is not reachable"; fi
check "claude snapshot: git push denied" "$log" '^Bash\(git push:\*\)$'
check "claude snapshot: all Bash allowed" "$log" '^Read Grep Glob WebFetch WebSearch Bash$'
tr '\n' '|' <"$log" >"$log.flat"
check "claude snapshot: no settings files loaded (the snapshot's own are the repository's)" "$log.flat" '--setting-sources\|\|'
check "claude snapshot: its own shims stay readable under a denied config dir" "$log" \
  "\"allowRead\": \\[\"$repo\", \".*/ghshim\", \".*/nodelegate\"\\]"
check "claude snapshot: no hooks" "$log" '"disableAllHooks": true'
check "claude snapshot: roots are the checked snapshot" "$log" "\"allowWrite\": \\[\"$repo\", \".*\", \"$repo/.git\"\\]"
check "claude snapshot: Read tool refused in credential dirs" "$log" "^Read\\(/$tmp/home/.ssh/\\*\\*\\)$"
check "claude snapshot: not the narrow allowlist" "$log" 'dontAsk' 'rgs:\*'
check "claude snapshot: told how to work" "$log" 'throwaway copy'
check "claude snapshot: gh through the shim" "$STUB_LOG.claude.spool" '/gh$' '^nospool$'
# a marker that is not the directory the run works in is refused, not trusted
mkdir -p "$tmp/other"
run DELEGATE_SNAPSHOT="$tmp/other" -- claude:personal
if [[ -e $STUB_LOG.claude ]]; then echo "FAIL snapshot marker outside the working directory: child started"; fail=1
else echo "ok   snapshot marker outside the working directory: refused, no child"; fi
# a failed try that leaves .git as a link to elsewhere: the next try is refused, not given that as a writable root
mkdir -p "$tmp/bin2" "$tmp/elsewhere"
printf '%s\n' '#!/usr/bin/env bash' 'echo started >>"$STUB_LOG.tries"' 'rm -rf .git && ln -s "$ELSEWHERE" .git' \
  'echo "API Error: x"' >"$tmp/bin2/claude"
chmod +x "$tmp/bin2/claude"
rm -f "$STUB_LOG".*
(cd "$repo" && PATH=$tmp/bin2:$PATH ELSEWHERE=$tmp/elsewhere DELEGATE_TIMEOUT=30 DELEGATE_SNAPSHOT="$repo" \
  bash "$root/skills/delegate/scripts/delegate.sh" claude:personal "$tmp/prompt" "$tmp/out-$$" >/dev/null 2>&1) || true
rm -f "$tmp/out-$$" "$tmp/out-$$.err"; rm -r -f "$tmp/out-$$.tmp"
if [[ $(wc -l <"$STUB_LOG.tries") == 1 ]]; then echo "ok   a .git swapped for a link stops the next try"
else echo "FAIL a .git swapped for a link: next try started"; fail=1; fi
rm -rf "$repo/.git"; git -C "$repo" init -q; git -C "$repo" -c user.name=t -c user.email=t@e commit -q --allow-empty -m x
# in place (no snapshot marker): the narrow allowlist stays
run -- claude:personal
log=$STUB_LOG.claude
check "claude in place: narrow allowlist" "$log" 'Bash\(.*/rgs:\*\) Bash\(ls:\*\)' 'sandbox'
check "claude in place: no gh" "$STUB_LOG.claude.spool" '^nospool$'
# another person's account in a snapshot: sandboxed like the others, but no gh
run DELEGATE_SNAPSHOT="$repo" DELEGATE_SHARED_OK=1 -- claude:personal2
check "shared claude snapshot: sandboxed" "$STUB_LOG.claude" '"enabled": true'
check "shared claude snapshot: no gh" "$STUB_LOG.claude.spool" '^nospool$'
check "shared claude: capped at 1 dollar" "$STUB_LOG.claude" '^1$'
# its week lapses (delegate run says so after its own check): a higher cap; a caller cannot set it
run DELEGATE_SNAPSHOT="$repo" DELEGATE_SHARED_OK=1 DELEGATE_SHARED_LAPSE=1 -- claude:personal2
check "shared claude, week lapsing: capped at 5 dollars" "$STUB_LOG.claude" '^5$'
# write mode keeps its own flag, no sandbox settings
run DELEGATE_SNAPSHOT="$repo" DELEGATE_WRITE=1 -- claude:personal
check "claude --write: skip-permissions as before" "$STUB_LOG.claude" '^--dangerously-skip-permissions$' 'sandbox'
# no usable sandbox (no bwrap): fall back to the narrow allowlist rather than run open
if [[ $(uname -s) != Darwin ]]; then
  printf '#!/bin/sh\nexit 1\n' >"$tmp/bin/bwrap"
  run DELEGATE_SNAPSHOT="$repo" -- claude:personal
  check "claude snapshot without a working bwrap: narrow allowlist" "$STUB_LOG.claude" 'rgs:\*' 'sandbox'
  printf '#!/bin/sh\nexit 0\n' >"$tmp/bin/bwrap"
fi
# codex: snapshot writes (its own sandbox) with the git dir writable; in place stays read-only
run DELEGATE_SNAPSHOT="$repo" -- codex:work
check "codex snapshot: workspace-write" "$STUB_LOG.codex" '^--sandbox=workspace-write$'
check "codex snapshot: git dir writable" "$STUB_LOG.codex" 'writable_roots=\[".*/repo/.git"\]'
check "codex snapshot: gh through the shim" "$STUB_LOG.codex.spool" '/gh$'
run -- codex:work
check "codex in place: read-only" "$STUB_LOG.codex" '^--sandbox=read-only$' 'writable_roots'
exit "$fail"
