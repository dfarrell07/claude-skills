#!/usr/bin/env bash
# What each CLI is started with: a throwaway snapshot gets freedom to work (any shell command in Claude Code's own OS
# sandbox, codex writing its snapshot, read-only gh through the broker), an in-place run keeps the narrow read-only
# allowlist, and credentials, pushes and the caller's checkout stay out of reach either way. Stub CLIs record their argv.
set -Eeuo pipefail
unset DELEGATE_DEPTH DELEGATE_SNAPSHOT DELEGATE_WRITE
unset "${!DELEGATE_LIMIT_@}"
export DELEGATE_LIMITS_FILE=/dev/null  # this machine's limits do not change the test
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
tmp=$(cd "$(mktemp -d)" && pwd -P)  # (macOS: /var is a link to /private/var)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/home/.local/share/laptop-setup" "$tmp/home/.codex" "$tmp/home/.claude-per2" "$tmp/home/.ssh" "$tmp/home/.gemini"
echo '{"profile": "personal"}' >"$tmp/home/.local/share/laptop-setup/machine.json"
printf '%s\n' '#!/usr/bin/env bash' 'printf "%s\n" "$@" >"$STUB_LOG.claude"' \
  'printf "%s\n" "${DELEGATE_GH_SPOOL-nospool}" >"$STUB_LOG.claude.spool"' 'echo "VERDICT: ok"' >"$tmp/bin/claude"
# codex answers through -o FILE; the stub writes it
printf '%s\n' '#!/usr/bin/env bash' 'printf "%s\n" "$@" >"$STUB_LOG.codex"' \
  'printf "%s\n" "${DELEGATE_GH_SPOOL-nospool}" >"$STUB_LOG.codex.spool"' \
  'while [ $# -gt 0 ]; do [ "$1" = -o ] && echo "VERDICT: ok" >"$2"; shift; done' >"$tmp/bin/codex"
printf '%s\n' '#!/usr/bin/env bash' 'echo started >"$STUB_LOG.agy"' 'echo "VERDICT: ok"' >"$tmp/bin/agy"
# A sandbox that is there: stub bwrap and socat so the check passes on any machine.
printf '#!/bin/sh\nprintf "%%s\\n" "$@" >>"$STUB_LOG.bwrap"\nexit 0\n' >"$tmp/bin/bwrap"; cp "$tmp/bin/bwrap" "$tmp/bin/socat"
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
unset OUT  # an inherited one would aim the cleanup below at the caller's files
run() {  # <env assignments...> -- <target>; runs delegate.sh inside the repo, as delegate-cli does; OUT: its output file
  local -a e=(); while [[ $1 != -- ]]; do e+=("$1"); shift; done; shift
  local o=${OUT:-$tmp/out-$$}
  rm -f "$STUB_LOG".*
  (cd "$repo" && env DELEGATE_TIMEOUT=30 ${e[@]+"${e[@]}"} bash "$root/skills/delegate/scripts/delegate.sh" "$1" "$tmp/prompt" "$o" >/dev/null 2>&1) || true
  cp "$o" "$tmp/answered" 2>/dev/null || : >"$tmp/answered"
  rm -f "$o" "$o.err"; rm -r -f "$o.tmp"
}

mkdir -p "$tmp/guard/.claude"
printf '%s' '{"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"guard-hook"}]}]},"permissions":{"deny":["SendFeedback"]}}' >"$tmp/guard/.claude/settings.json"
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
check "claude snapshot: told to use the gh shim" "$log" 'not a bare' 'GitHub cannot be read'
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
if (( $(wc -l <"$STUB_LOG.tries") == 1 )); then echo "ok   a .git swapped for a link stops the next try"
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
check "shared claude snapshot: not told to use a gh it does not have" "$STUB_LOG.claude" 'GitHub cannot be read' 'not a bare'
check "shared claude: capped at 1 dollar" "$STUB_LOG.claude" '^1$'
# its week lapses (delegate run says so after its own check): a higher cap; a caller cannot set it
run DELEGATE_SNAPSHOT="$repo" DELEGATE_SHARED_OK=1 DELEGATE_SHARED_LAPSE=1 -- claude:personal2
check "shared claude, week lapsing: capped at 5 dollars" "$STUB_LOG.claude" '^5$'
# ... and, with no DELEGATE_TIMEOUT set, the long timeout is the default, not the shared 900 s (a lapse run died at 939 s)
printf '%s\n' '#!/usr/bin/env bash' 'printf "%s\n" "$3" >"$STUB_LOG.timeout"' 'shift 3; exec "$@"' >"$tmp/bin/timeout"
chmod +x "$tmp/bin/timeout"
for lapse in 0 1; do
  rm -f "$STUB_LOG".*
  (cd "$repo" && env -u DELEGATE_TIMEOUT DELEGATE_SNAPSHOT="$repo" DELEGATE_SHARED_OK=1 DELEGATE_SHARED_LAPSE=$lapse \
    bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 "$tmp/prompt" "$tmp/out-$$" >/dev/null 2>&1) || true
  rm -f "$tmp/out-$$" "$tmp/out-$$.err"; rm -r -f "$tmp/out-$$.tmp"
  check "shared claude, lapse=$lapse: default timeout" "$STUB_LOG.timeout" "^$([[ $lapse == 1 ]] && echo 1800 || echo 900)\$"
done
# an explicit DELEGATE_TIMEOUT still wins in a lapse, up to the 1800 s cap
for want in 600:600 5000:1800; do
  rm -f "$STUB_LOG".*
  (cd "$repo" && env DELEGATE_TIMEOUT=${want%%:*} DELEGATE_SNAPSHOT="$repo" DELEGATE_SHARED_OK=1 DELEGATE_SHARED_LAPSE=1 \
    bash "$root/skills/delegate/scripts/delegate.sh" claude:personal2 "$tmp/prompt" "$tmp/out-$$" >/dev/null 2>&1) || true
  rm -f "$tmp/out-$$" "$tmp/out-$$.err"; rm -r -f "$tmp/out-$$.tmp"
  check "shared claude, lapse: DELEGATE_TIMEOUT=${want%%:*} runs ${want##*:}" "$STUB_LOG.timeout" "^${want##*:}\$"
done
rm -f "$tmp/bin/timeout"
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
check "codex snapshot: told to use the gh shim" "$STUB_LOG.codex" 'not a bare' 'GitHub cannot be read'
mkdir -p "$tmp/home/.codex-personal2"  # its login dir: delegate.sh refuses the run without it
run DELEGATE_SNAPSHOT="$repo" DELEGATE_SHARED_OK=1 -- codex:personal2
check "shared codex snapshot: not told to use a gh it does not have" "$STUB_LOG.codex" 'GitHub cannot be read' 'not a bare'
run -- codex:work
check "codex in place: read-only" "$STUB_LOG.codex" '^--sandbox=read-only$' 'writable_roots'
# --web off and --guard: no web tools, a shell with no network and no gh, and the guard's hooks in place of none
run DELEGATE_SNAPSHOT="$repo" DELEGATE_GUARD="$tmp/guard" -- claude:personal
log=$STUB_LOG.claude
check "claude guarded: its hooks are in the settings (test_cli runs them)" "$log" '"command": ".*guard-hook' 'disableAllHooks'
check "claude guarded: its deny rules apply" "$log" '"deny": \["SendFeedback"\]'
check "claude guarded: the shell reaches no host" "$log" '"allowedDomains": \[\]' '"pypi.org"'
check "claude guarded: web tools stay (the guard checks them)" "$log" '^Read Grep Glob WebFetch WebSearch Bash$'
check "claude guarded: no gh" "$STUB_LOG.claude.spool" '^nospool$'
run DELEGATE_SNAPSHOT="$repo" DELEGATE_WEB=off -- claude:personal
log=$STUB_LOG.claude
check "claude web off: no web tools allowed" "$log" '^Read Grep Glob  Bash$'
check "claude web off: web tools denied" "$log" '^WebSearch$'
check "claude web off: the shell reaches no host, hooks stay off" "$log" '"disableAllHooks": true.*"allowedDomains": \[\]'
check "claude web off: no gh" "$STUB_LOG.claude.spool" '^nospool$'
run DELEGATE_WEB=off DELEGATE_GUARD="$tmp/guard" -- claude:personal
log=$STUB_LOG.claude
check "claude in place, fenced: no web tools" "$log" '^Read,Grep,Glob,Bash$' 'WebSearch,|,WebFetch'
check "claude in place, fenced: the guard's hooks" "$log" 'guard-hook'
check "claude in place, web off: allowed tools without web tools" "$log" '^Read Grep Glob  Bash\(.*/rgs:\*\) Bash\(ls:\*\)$'
# webtools is empty with --web off, and macOS's bash 3.2 stops on the empty array's expansion under set -u unless it has a default
grep -n 'webtools\[' "$root/skills/delegate/scripts/delegate.sh" >"$tmp/webtools-uses"
check "webtools is only expanded with a default (bash 3.2)" "$tmp/webtools-uses" 'webtools\[\*\]-\}' '\{webtools\[[*@]\]\}'
tr '\n' '|' <"$log" >"$log.flat"
check "claude in place, fenced: no user settings (their allow rules)" "$log.flat" '--setting-sources\|\|'
run DELEGATE_SNAPSHOT="$repo" DELEGATE_WEB=off -- codex:work
check "codex web off: no search" "$STUB_LOG.codex" '^web_search="disabled"$'
check "codex web off: no network" "$STUB_LOG.codex" '^sandbox_workspace_write.network_access=false$'
check "codex web off: none of the user's config" "$STUB_LOG.codex" '^--ignore-user-config$'
check "codex web off: none of the user's rules" "$STUB_LOG.codex" '^--ignore-rules$'
check "codex web off: no gh" "$STUB_LOG.codex.spool" '^nospool$'
for t in claude:personal codex:work; do  # the caller's own GitHub broker does not come along
  run DELEGATE_SNAPSHOT="$repo" DELEGATE_WEB=off DELEGATE_GH_SPOOL="$tmp/outer-spool" -- "$t"
  check "$t web off: no inherited broker" "$STUB_LOG.${t%:*}.spool" '^nospool$'
done
for bad in "DELEGATE_WEB=off agy:personal" "DELEGATE_GUARD=$tmp/guard codex:personal" "DELEGATE_WEB=off DELEGATE_GUARD=$tmp/guard codex:work" "DELEGATE_GUARD=$tmp/none claude:personal" \
           "DELEGATE_WEB=on claude:personal" "DELEGATE_WEB=off DELEGATE_WRITE=1 claude:personal"; do
  read -r -a words <<<"$bad"
  run "${words[@]:0:${#words[@]}-1}" -- "${words[@]: -1}"
  if compgen -G "$STUB_LOG.{claude,codex,agy}" >/dev/null || [[ -e $STUB_LOG.claude || -e $STUB_LOG.codex || -e $STUB_LOG.agy ]]; then
    echo "FAIL $bad: a child started"; fail=1
  else echo "ok   $bad: refused, no child"; fi
done
# --confine (delegate-cron's scheduled runs): the model's tools read the run's folder, the allowed paths and the system
mkdir -p "$tmp/job/art/new" "$tmp/empty"
art=$tmp/job/art
saved=$repo; repo=$tmp/empty
printf '#!/bin/sh\nprintf "%%s\\n" "$@" >>"%s.bwrap"\nwhile [ $# -gt 0 ] && [ "$1" != -- ]; do shift; done\n[ $# -gt 0 ] || exit 0\nshift; exec "$@"\n' "$STUB_LOG" >"$tmp/bin/bwrap"
# A confined run passes on only a few environment names, so these stubs have their log path written in.
cp "$tmp/bin/claude" "$tmp/claude.stub"; cp "$tmp/bin/codex" "$tmp/codex.stub"
for t in claude codex; do
  printf '%s\n' '#!/usr/bin/env bash' "log='$STUB_LOG.$t'" 'printf "%s\n" "$@" >"$log"' \
    'printf "%s\n" "${DELEGATE_GH_SPOOL-nospool}" >"$log.spool"' 'env >"$log.env"' 'echo "VERDICT: ok"' \
    'while [ $# -gt 0 ]; do [ "$1" = -o ] && echo "VERDICT: ok" >"$2"; shift; done' >"$tmp/bin/$t"
done
c=(AWS_SECRET_ACCESS_KEY=canary-env SOME_SERVICE_TOKEN=canary-env 'odd-name=canary-env' 'BASH_FUNC_odd%%=() { : canary-env; }'
  DELEGATE_SNAPSHOT="$repo" DELEGATE_CONFINE=1 DELEGATE_ALLOW_READ="$art" DELEGATE_ALLOW_WRITE="$art/new")
# (the test home sits under a hidden tree: hiding any parent of it hides it)
above=$(python3 -c 'import pathlib,sys; p=pathlib.Path(sys.argv[1]).resolve(); print("|".join(map(str, [p, *p.parents][:-1])))' "$tmp/home")
run "${c[@]}" -- claude:personal
log=$STUB_LOG.claude
tr '\n' '|' <"$log" >"$log.flat"
check "claude confined: the shell is its only file tool" "$log.flat" '--tools\|Bash,WebFetch,WebSearch\|'
check "claude confined: no Read, Grep or Glob" "$log" '^WebFetch WebSearch Bash$' '^Read Grep Glob'
check "claude confined: the home is unreadable" "$log" "\"denyRead\": \\[[^]]*\"($above)\""
check "claude confined: the temp dirs are unreadable" "$log" '"denyRead": \[.*"(/private)?/tmp"'
check "claude confined: the run and allowed folders are readable" "$log" "\"allowRead\": \\[\"$repo\", .*\"$art\""
check "claude confined: only the run's folders and the allowed one are writable" "$log" "\"allowWrite\": \\[\"$repo\", \"[^\"]*tmp\", \"$repo/.git\", \"$art/new\"(, \"/private/tmp/dl-[A-Za-z0-9]+\")?\\]"
check "claude confined: no network for the shell" "$log" '"allowedDomains": \[\]'
check "claude confined: no gh" "$STUB_LOG.claude.spool" '^nospool$'
check "claude confined: none of the caller's secrets in its environment" "$STUB_LOG.claude.env" '^HOME=' 'canary-env'
check "claude confined: a file named as @path in the prompt is not attached" "$STUB_LOG.claude.env" '^CLAUDE_CODE_DISABLE_FILE_MENTIONS=1$'
check "claude confined: its command output files are in a folder the shell may read" "$STUB_LOG.claude.env" "^CLAUDE_CODE_TMPDIR=(.*\.tmp|/private/tmp/dl-[A-Za-z0-9]+)\$"
check "claude confined: no attachments at all" "$STUB_LOG.claude.env" '^CLAUDE_CODE_DISABLE_ATTACHMENTS=1$'
run "${c[@]}" -- codex:work
if [[ $(uname -s) == Darwin ]]; then
  if [[ -e $STUB_LOG.codex ]]; then echo "FAIL codex confined (macOS): a child started"; fail=1
  else echo "ok   codex confined (macOS): refused, no child"; fi
else
  log=$STUB_LOG.codex
  check "codex confined: a permission profile, not a sandbox mode" "$log" '^default_permissions="delegate_confined"$' '^--sandbox'
  check "codex confined: its login is unreadable to its shell" "$log" "^permissions.delegate_confined.filesystem=.*\"$tmp/home/.codex\"=\"deny\""
  check "codex confined: it writes the answer in a folder of its own" "$log" '\.ans/answer$'
  check "codex confined: the answer reaches the caller" "$tmp/answered" '^VERDICT: ok$'
  check "codex confined: that folder is closed to its shell" "$log" '^permissions.delegate_confined.filesystem=.*\.ans"="deny"'
  check "codex confined: none of the user's config" "$log" '^--ignore-user-config$'
  check "codex confined: none of the user's rules" "$log" '^--ignore-rules$'
  check "codex confined: inside bwrap with the home hidden" "$STUB_LOG.bwrap" "^($above)$"
  check "codex confined: no gh" "$STUB_LOG.codex.spool" '^nospool$'
  check "codex confined: none of the caller's secrets in its environment" "$STUB_LOG.codex.env" '^CODEX_HOME=' 'canary-env'
fi
mkdir -p "$tmp/elsewhere"
run "${c[@]}" stmp="$tmp/elsewhere" -- claude:personal
check "claude confined: an inherited variable opens no folder" "$STUB_LOG.claude" '"allowWrite": ' "\"$tmp/elsewhere\""
# the hidden home shows no link on the way to a folder (a linked ~/.cache or CLI home): a confined run names real paths
mkdir -p "$tmp/home/store/run" "$tmp/home/.codex"; ln -s store "$tmp/home/linked"
OUT=$tmp/home/linked/run/out run "${c[@]}" -- claude:personal
check "claude confined: its scratch folder by its real path" "$STUB_LOG.claude.env" '^TMPDIR=.*/home/store/run/out\.tmp$'
if [[ $(uname -s) != Darwin ]]; then
  mv "$tmp/home/.codex" "$tmp/home/store/codex"; ln -s store/codex "$tmp/home/.codex"
  OUT=$tmp/home/linked/run/out run "${c[@]}" -- codex:work
  check "codex confined: its scratch folder by its real path" "$STUB_LOG.codex.env" '^TMPDIR=.*/home/store/run/out\.tmp$'
  check "codex confined: its login by its real path" "$STUB_LOG.codex.env" '^CODEX_HOME=.*/home/store/codex$'
  check "codex confined: the answer still reaches the caller" "$tmp/answered" '^VERDICT: ok$'
  rm "$tmp/home/.codex"; mv "$tmp/home/store/codex" "$tmp/home/.codex"
fi
refused() {  # <what> <env assignments...> -- <target>
  local what=$1; shift
  run "$@"
  if [[ -e $STUB_LOG.claude || -e $STUB_LOG.codex || -e $STUB_LOG.agy ]]; then echo "FAIL $what: a child started"; fail=1
  else echo "ok   $what: refused, no child"; fi
}
refused "agy confined" "${c[@]}" -- agy:personal
refused "confined without a snapshot" DELEGATE_CONFINE=1 -- claude:personal
refused "confined with --write" "${c[@]}" DELEGATE_WRITE=1 -- claude:personal
refused "confined with writable guard hooks" "${c[@]}" DELEGATE_GUARD="$tmp/guard" DELEGATE_ALLOW_WRITE="$tmp/guard/.claude" -- claude:personal
refused "an allowed folder inside a credential one" "${c[@]}" DELEGATE_ALLOW_READ="$tmp/home/.ssh" -- claude:personal
refused "an allowed folder that holds the home" "${c[@]}" DELEGATE_ALLOW_READ="$tmp" -- claude:personal
refused "an allowed folder that is not there" "${c[@]}" DELEGATE_ALLOW_WRITE="$tmp/none" -- claude:personal
if [[ $(uname -s) != Darwin ]]; then
  # a sandbox probe that answers once and then fails never leaves a confined run outside the sandbox
  printf '#!/bin/sh\n[ -e "%s" ] && exit 1\n: >"%s"\n' "$tmp/probed" "$tmp/probed" >"$tmp/bin/bwrap"
  run "${c[@]}" -- claude:personal
  if [[ ! -e $STUB_LOG.claude ]] || command grep -q '"enabled": true' "$STUB_LOG.claude"; then
    echo "ok   claude confined: a flaky sandbox probe never drops the sandbox"
  else echo "FAIL claude confined: a flaky sandbox probe dropped the sandbox"; fail=1; fi
  printf '#!/bin/sh\nexit 1\n' >"$tmp/bin/bwrap"
  refused "claude confined without a working sandbox" "${c[@]}" -- claude:personal
  refused "codex confined without a working sandbox" "${c[@]}" -- codex:work
fi
cp "$tmp/claude.stub" "$tmp/bin/claude"; cp "$tmp/codex.stub" "$tmp/bin/codex"
repo=$saved
# agy has no sandbox of its own: in a snapshot it runs inside bubblewrap, read-only but for the snapshot, scratch and its login
printf '#!/bin/sh\nprintf "%%s\\n" "$@" >>"$STUB_LOG.bwrap"\nexit 0\n' >"$tmp/bin/bwrap"
if [[ $(uname -s) == Darwin ]]; then  # sandbox-exec and a Seatbelt profile (test_seatbelt.sh runs that for real)
  printf '#!/bin/sh\nwhile [ "$1" != -p ] && [ $# -gt 0 ]; do shift; done\nprintf "%%s\\n" "$2" >"$STUB_LOG.sbx"\nexit 0\n' >"$tmp/bin/sandbox-exec"
  chmod +x "$tmp/bin/sandbox-exec"
  mkdir -p "$tmp/home/.gemini-per2"  # personal2's login dir: delegate.sh refuses the run without it
  run DELEGATE_SNAPSHOT="$repo" -- agy:personal2
  check "agy snapshot (macOS): inside a Seatbelt profile, writes denied" "$STUB_LOG.sbx" '^\(deny file-write\*\)$'
  check "agy snapshot (macOS): credential dir unreadable" "$STUB_LOG.sbx" "deny file-read\\* \\(subpath \"$tmp/home/.ssh\"\\)"
  run DELEGATE_SNAPSHOT="$repo" -- agy:personal
  if [[ -e $STUB_LOG.agy ]]; then echo "FAIL agy:personal (Keychain login) ran in the macOS box"; fail=1
  else echo "ok   agy:personal (Keychain login) refused in the macOS box"; fi
else
run DELEGATE_SNAPSHOT="$repo" -- agy:personal
log=$STUB_LOG.bwrap
check "agy snapshot: inside bwrap, system read-only" "$log" '^--ro-bind$'
check "agy snapshot: credential dir hidden" "$log" "^$tmp/home/.ssh$"
check "agy snapshot: snapshot writable" "$log" "^$repo$"
check "agy snapshot: own login dir bound back" "$log" "^$tmp/home/.gemini$"
fi
if [[ $(uname -s) != Darwin ]]; then  # without bwrap agy is refused, not run open
  printf '#!/bin/sh\nexit 1\n' >"$tmp/bin/bwrap"
  run DELEGATE_SNAPSHOT="$repo" -- agy:personal
  if [[ -e $STUB_LOG.agy ]]; then echo "FAIL agy snapshot without bwrap: ran unconfined"; fail=1
  else echo "ok   agy snapshot without bwrap: refused"; fi
fi
# With a real bwrap: what the confined agy can and cannot reach
if [[ $(uname -s) != Darwin ]] && /usr/bin/bwrap --ro-bind / / --unshare-user true 2>/dev/null; then
  # (the box hides /tmp, so this runs in a checkout-local dir: a home or repo under /tmp would vanish with it)
  rt=$(mktemp -d "$root/.sbx.XXXXXX"); trap 'rm -rf "$tmp" "$rt"' EXIT
  mkdir -p "$rt/bin" "$rt/home/.local/share/laptop-setup" "$rt/home/.ssh" "$rt/home/.gemini" "$rt/repo"
  cp "$tmp/home/.local/share/laptop-setup/machine.json" "$rt/home/.local/share/laptop-setup/"; echo hi >"$rt/prompt"
  git -C "$rt/repo" init -q; git -C "$rt/repo" -c user.name=t -c user.email=t@e commit -q --allow-empty -m x
  repo=$rt/repo; export HOME=$rt/home PATH=$rt/bin:${PATH#"$tmp"/bin:}
  touch "$rt/home/.ssh/key"
  printf '%s\n' '#!/usr/bin/env bash' '[ -z "$(ls -A "$HOME/.ssh")" ] && echo ssh=hidden || echo ssh=reachable' \
    'touch "$HOME/escape" 2>/dev/null && echo home=writable || echo home=readonly' \
    'touch "$PWD/mine" 2>/dev/null && echo snapshot=writable || echo snapshot=readonly' \
    'touch "$HOME/.gemini/login" 2>/dev/null && echo login=writable || echo login=readonly' \
    '[ -z "$(ls -A "${XDG_RUNTIME_DIR:-/run/user/$UID}" 2>/dev/null)" ] && echo runtime=hidden || echo runtime=reachable' \
    'echo "VERDICT: ok"' >"$rt/bin/agy"
  chmod +x "$rt/bin/agy"
  (cd "$repo" && DELEGATE_TIMEOUT=30 DELEGATE_SNAPSHOT="$repo" bash "$root/skills/delegate/scripts/delegate.sh" agy:personal \
    "$rt/prompt" "$rt/out-real" >/dev/null 2>&1) || true
  check "agy in real bwrap: credentials hidden, system read-only, snapshot and login writable" "$rt/out-real" \
    '^runtime=hidden$' 'reachable|home=writable|snapshot=readonly|login=readonly'
  check "agy in real bwrap: credential dir empty" "$rt/out-real" '^ssh=hidden$'
  # a login dir that is a symlink: bound at its target, still writable through the link
  rm -rf "$rt/home/.gemini"; mkdir "$rt/gemini-real"; ln -s "$rt/gemini-real" "$rt/home/.gemini"
  (cd "$repo" && DELEGATE_TIMEOUT=30 DELEGATE_SNAPSHOT="$repo" bash "$root/skills/delegate/scripts/delegate.sh" agy:personal \
    "$rt/prompt" "$rt/out-link" >/dev/null 2>&1) || true
  check "agy in real bwrap: symlinked login dir stays writable" "$rt/out-link" '^login=writable$' 'login=readonly'
  # codex confined, in the real box: what the process (and so any tool in it) can reach
  mkdir -p "$rt/home/.codex" "$rt/home/private" "$rt/home/art/new" "$rt/empty"
  echo s >"$rt/home/private/f"; echo old >"$rt/home/art/old"
  vt=$(mktemp /var/tmp/delegate-test.XXXXXX); echo control >"$vt"; trap 'rm -rf "$tmp" "$rt" "$vt"' EXIT
  printf '%s\n' '#!/usr/bin/env bash' 'while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done' '{' \
    'cat "$HOME/private/f" >/dev/null 2>&1 && echo home=reachable || echo home=hidden' \
    'cat "$HOME/art/old" >/dev/null 2>&1 && echo allowed=readable || echo allowed=hidden' \
    'touch "$HOME/art/no" 2>/dev/null && echo allowed=writable || echo allowed=readonly' \
    'touch "$HOME/art/new/f" 2>/dev/null && echo new=writable || echo new=readonly' \
    'touch "$PWD/mine" 2>/dev/null && echo run=writable || echo run=readonly' \
    "cat $vt >/dev/null 2>&1 && echo vartmp=readable || echo vartmp=hidden" \
    '[ -z "$(ls -A "${XDG_RUNTIME_DIR:-/run/user/$UID}" 2>/dev/null)" ] && echo runtime=hidden || echo runtime=reachable' \
    'echo "VERDICT: ok"' '} >"$out"' >"$rt/bin/codex"
  chmod +x "$rt/bin/codex"
  (cd "$rt/empty" && DELEGATE_TIMEOUT=30 DELEGATE_SNAPSHOT="$rt/empty" DELEGATE_CONFINE=1 DELEGATE_ALLOW_READ="$rt/home/art" \
    DELEGATE_ALLOW_WRITE="$rt/home/art/new" bash "$root/skills/delegate/scripts/delegate.sh" codex:work "$rt/prompt" "$rt/out-confined" >/dev/null 2>&1) || true
  check "codex confined in real bwrap: home hidden, allowed folder not writable" "$rt/out-confined" '^home=hidden$' 'reachable|allowed=writable'
  check "codex confined in real bwrap: runtime hidden" "$rt/out-confined" '^runtime=hidden$'
  check "codex confined in real bwrap: allowed folder readable" "$rt/out-confined" '^allowed=readable$'
  check "codex confined in real bwrap: new and run folders writable" "$rt/out-confined" '^new=writable$' 'new=readonly|run=readonly'
  check "codex confined in real bwrap: the system stays readable" "$rt/out-confined" '^vartmp=readable$'
fi
exit "$fail"
