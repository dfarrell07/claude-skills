#!/usr/bin/env bash
# Run one prompt on one agent CLI under one account; write the final answer to a file.
# Usage: delegate.sh <tool>:<account> <prompt-file> [out-file]
#   tool:    agy | agy-claude | codex | claude
#   account: work | personal | personal2
# Prints the model used, then the output path and size, so callers never pay for
# the answer until they choose to read it. On failure prints FAIL, leaves no out-file and
# keeps the tool's stderr in <out-file>.err.
# Optional env:
#   DELEGATE_TIER (cheap|balanced|top), set by `delegate run --kind`: the models.py chain for that tier, best first.
#   DELEGATE_MODEL, DELEGATE_EFFORT (low|medium|high|xhigh|max). Unset: per-target defaults
#     below, trying fallback models in order. Setting DELEGATE_MODEL uses only that model.
#   DELEGATE_SHARED_OK=1   set only by `delegate run` after it checks a shared account's headroom (claude:personal2, codex:personal2)
#   DELEGATE_MAX_USD   spend cap for a shared-account run (default and maximum 1, or 5 in a lapse; shared runs ignore model, and effort
#                      above medium outside a lapse) and a claude:work run (default and maximum 3)
#   DELEGATE_WRITE=1   allow edits (default read-only; agy always runs with edits allowed)
#   DELEGATE_CONFINE=1 `run --confine` (confine.py): the model's tools read only the system, the run's folders and those in
#     DELEGATE_ALLOW_READ and DELEGATE_ALLOW_WRITE (real directories, one per line); read-only, snapshot runs only
#   DELEGATE_TIMEOUT   seconds before the run is killed (default 1800; agy 3000, since high effort takes ~17 min); a
#                      timeout ends the run (a fallback model gets only what is left of it), and a tool that ignores the
#                      TERM is KILLed DELEGATE_KILL_GRACE seconds later (default 30)
set -Eeuo pipefail
umask 077

target=${1:?target: <agy|codex|claude|grok>:<work|personal|personal2>}
prompt_file=${2:?prompt file}
[[ $target == *:* ]] || { echo "target must be <tool>:<account>" >&2; exit 2; }
[[ -r $prompt_file ]] || { echo "cannot read $prompt_file" >&2; exit 2; }
kind=${target%%:*} account=${target#*:}
tool=${kind%%-*}  # agy-claude runs on agy
# A delegated agent never delegates again: depth is passed down, and children also find a refusing `delegate` first
# on PATH in case their CLI drops the variable.
((${DELEGATE_DEPTH:-0} < 1)) || { echo "refusing: already inside a delegated run" >&2; exit 2; }
# Release the inherited account and audit locks even if the supervisor died and the tool left processes behind.
slot_fds=${DELEGATE_SLOT_FD:-}; unset DELEGATE_SLOT_FD
free_slot() {
  [[ -z $slot_fds ]] || python3 -I -c 'import fcntl, sys
for fd in sys.argv[1].split():
    fcntl.flock(int(fd), fcntl.LOCK_UN)' "$slot_fds" 2>/dev/null || true
}
trap free_slot EXIT
# claude:personal2 and codex:personal2 are another person's own accounts: only `delegate run` may start them, after
# their owner-first checks.
shared=''; [[ $target == claude:personal2 || $target == codex:personal2 ]] && shared=1
[[ -z $shared || ${DELEGATE_SHARED_OK:-} == 1 ]] || {
  echo "refusing $target: a shared account is started only by \`delegate run\`, which checks its owner's headroom" >&2; exit 2; }
[[ $target != *:personal2 || -z ${DELEGATE_WRITE:-} ]] || {
  echo "refusing $target: another person's account runs read-only" >&2; exit 2; }
[[ $target != *:personal2 || ${DELEGATE_SCHEDULED:-} != 1 ]] || {  # a timer's call (delegate-cron sets it)
  echo "refusing $target: another person's account: a scheduled run never uses one" >&2; exit 2; }
out=${3:-$(mktemp "${TMPDIR:-/tmp}/delegate-${tool}-${account}-XXXXXX.md")}
err="$out.err"
mkdir -p "$(dirname "$out")"
[[ ! -L $out && ! -L $err ]] || { echo "refusing symlink out-file" >&2; exit 2; }
rm -f "$out" "$err"

prompt=$(<"$prompt_file")
[[ $prompt == *[![:space:]]* ]] || { echo "empty prompt" >&2; exit 2; }
((${#prompt} < 100000)) || { echo "prompt too large; reference file paths instead" >&2; exit 2; }

model=${DELEGATE_MODEL:-} effort=${DELEGATE_EFFORT:-} write=${DELEGATE_WRITE:-} snap=${DELEGATE_SNAPSHOT:-}
tier=${DELEGATE_TIER:-}
web=${DELEGATE_WEB:-} guard=${DELEGATE_GUARD:-}  # `run --web off`, `run --guard DIR` (fence.py)
unset DELEGATE_WEB DELEGATE_GUARD
[[ -z $web || $web == off ]] || { echo "bad DELEGATE_WEB: $web" >&2; exit 2; }
confine=${DELEGATE_CONFINE:-} allow_read=${DELEGATE_ALLOW_READ:-} allow_write=${DELEGATE_ALLOW_WRITE:-}
unset DELEGATE_CONFINE DELEGATE_ALLOW_READ DELEGATE_ALLOW_WRITE
stmp=''  # the short temp folder of a confined macOS run; never one inherited from the caller, which would be opened
fenced=$web$guard$confine
[[ -z $tier || $tier =~ ^(cheap|balanced|top)$ ]] || { echo "bad DELEGATE_TIER: $tier" >&2; exit 2; }
# A throwaway snapshot: DELEGATE_SNAPSHOT is the snapshot's root directory, set by delegate-cli, and the working directory
# is inside it. Every writable root below comes from this path, never from asking git in a tree the child can change.
if [[ -n $snap ]]; then
  snap=$(cd -- "$snap" 2>/dev/null && pwd -P) && [[ $(pwd -P) == "$snap" || $(pwd -P) == "$snap"/* ]] &&
    [[ $snap != *[\"\\]* && ! -L $snap/.git ]] ||
    { echo "refusing: DELEGATE_SNAPSHOT is not the directory this run works in" >&2; exit 2; }
fi
unset DELEGATE_SNAPSHOT
[[ -z $shared ]] || model=''  # a shared account always runs its default model
lapse=''; [[ -z $shared || ${DELEGATE_SHARED_LAPSE:-} != 1 ]] || lapse=1  # set by delegate run when its week lapses
[[ -z $shared || -n $lapse || ! $effort =~ ^(high|xhigh|max)$ ]] || effort=medium  # and no more than medium effort
[[ -z $effort || $effort =~ ^(low|medium|high|xhigh|max)$ ]] || { echo "bad DELEGATE_EFFORT: $effort" >&2; exit 2; }
unsupported() { echo "unsupported: $target ($1)" >&2; exit 2; }
# The install itself is broken (not this account): delegate-cli must not move to another account or hold this one.
install_fault() { echo "FAIL $target: local install fault: $1" >&2; exit 2; }
need_dir() { [[ -d $1 ]] || unsupported "$1 missing; log in there first"; }
[[ -z $confine || ( -n $snap && -z $write ) ]] || unsupported "--confine is for read-only runs in delegate's own folder"
[[ -z $confine || $tool != agy ]] || unsupported "agy's file tools run inside agy itself: they cannot be kept from its login"
# (its login is in reach of its shell, and macOS has no second box to nest its profile in: not verified, so refused)
[[ -z $confine || $tool != codex || $(uname -s) != Darwin ]] || unsupported "a confined codex run is not supported on macOS"
[[ -z $fenced || -z $write ]] || unsupported "--web off and --guard are for read-only runs"
[[ -z $fenced || $tool != agy ]] || unsupported "agy has no hooks and no web switch"
[[ -z $guard || $tool != codex ]] || unsupported "Codex cannot run a guard's hooks or deny rules"
[[ $tool != grok || ( -z $confine$guard && $web != off ) ]] || unsupported "grok takes no --confine, --web off or --guard run"
[[ $tool != grok || -z $write ]] || unsupported "grok takes no --write run"

# Timeouts and caps: limits.py holds the defaults and any change (`delegate limits list`). If it can't run, these stand.
LIMIT_TIMEOUT_DEFAULT=1800 LIMIT_TIMEOUT_AGY=3000 LIMIT_TIMEOUT_SHARED=900 LIMIT_TIMEOUT_LAPSE=1800 LIMIT_KILL_GRACE=30
LIMIT_MAX_USD_WORK=3 LIMIT_MAX_USD_SHARED=1 LIMIT_MAX_USD_LAPSE=5
eval "$(python3 "$(dirname -- "${BASH_SOURCE[0]}")/limits.py" shell 2>/dev/null)" || true

# Defaults per target (see references/models.md for what each account can use).
case $kind:$account in
# These lists are fallbacks: models.py picks the newest models each account lists (Claude: aliases that track releases).
  agy-claude:personal2) dmodels="claude-sonnet-5-5" deffort=medium; dtimeout=$LIMIT_TIMEOUT_AGY ;;
  agy-claude:*) dmodels="claude-opus-5-5 claude-sonnet-5-5" deffort=medium; dtimeout=$LIMIT_TIMEOUT_AGY ;;  # agy's Claude/GPT pools
  agy:*)       dmodels="gemini-4-neon gemini-4-hydrogen" deffort=medium; dtimeout=$LIMIT_TIMEOUT_AGY ;;  # both draw on the Gemini pools
  codex:work)  dmodels="gpt-6.2-astra gpt-5.6-luna" deffort=medium ;;  # org-billed
  codex:personal2) dmodels="gpt-6.2-sol gpt-6-luna" deffort=medium; dtimeout=$LIMIT_TIMEOUT_SHARED  # shared: short and capped
               [[ $tier != cheap ]] || dmodels="gpt-6-luna gpt-6.2-sol" ;;  # (its list is not read: a lookup's order is fixed here)
  codex:personal) dmodels="gpt-6.2-sol gpt-6-luna"    deffort=medium ;;
  grok:*)      dmodels="grok-4.6 grok-4.5"         deffort=medium ;;
  codex:*)     dmodels="gpt-6-luna"               deffort=medium ;;  # quota unknown: the cheapest
  claude:work) dmodels="sonnet haiku"             deffort=medium ;;  # monthly quota: haiku alone once it is spent
  claude:personal2) dmodels="sonnet"              deffort=medium; dtimeout=$LIMIT_TIMEOUT_SHARED ;;  # shared: short and capped
  claude:*)    dmodels="sonnet opus"              deffort=medium ;;
  *)           unsupported "unknown tool" ;;
esac
[[ -z $lapse ]] || dtimeout=$LIMIT_TIMEOUT_LAPSE  # a lapsing shared week gets the long timeout by default
timeout_s=${DELEGATE_TIMEOUT:-${dtimeout:-$LIMIT_TIMEOUT_DEFAULT}}
[[ $timeout_s =~ ^[1-9][0-9]*$ ]] || { echo "bad DELEGATE_TIMEOUT: $timeout_s (whole seconds, at least 1)" >&2; exit 2; }
kill_grace=${DELEGATE_KILL_GRACE:-$LIMIT_KILL_GRACE}
[[ $kill_grace =~ ^[1-9][0-9]*$ ]] || kill_grace=$LIMIT_KILL_GRACE  # not whole seconds: the default
[[ -z $shared ]] || ((kill_grace <= LIMIT_KILL_GRACE)) || kill_grace=$LIMIT_KILL_GRACE  # it runs past the time cap
max_usd=''
if [[ -n $shared || $target == claude:work ]]; then
  # DELEGATE_MAX_USD can only lower the cap: by default $1 on another person's account ($5 in a lapse), $3 on the org's.
  cap=$LIMIT_MAX_USD_WORK; [[ -z $shared ]] || cap=$LIMIT_MAX_USD_SHARED
  [[ -z $lapse ]] || cap=$LIMIT_MAX_USD_LAPSE
  if [[ -n $shared ]]; then limit_s=$dtimeout; ((timeout_s <= limit_s)) || timeout_s=$limit_s; fi
  max_usd=$cap usd=${DELEGATE_MAX_USD:-$cap}
  [[ $usd =~ ^[0-9]*\.?[0-9]+$ ]] && awk -v v="$usd" -v c="$cap" 'BEGIN { exit !(v > 0 && v <= c) }' && max_usd=$usd
fi

# A throwaway snapshot gets read-only `gh` (pull requests, issues, runs, `gh api` GET) through a broker that keeps the login
# out of the child: ghbroker.py runs here with the caller's environment and only answers calls it judges read-only.
# Another person's account never gets it.
ghsock=''
if [[ -n $snap && $account != personal2 && -z $fenced ]] && command -v gh >/dev/null; then
  ghsock=$out.tmp/gh  # inside the run's scratch dir, which delegate-cli removes; a child can write there
  mkdir -p "$ghsock"
  # gh runs in the caller's own repository (DELEGATE_GH_CWD, from delegate-cli) so `gh pr view 5` finds its remote.
  python3 -I "$(dirname -- "${BASH_SOURCE[0]}")/ghbroker.py" "$ghsock" </dev/null >/dev/null 2>&1 &
  ghpid=$!
  trap '{ [[ -z ${ghpid:-} ]] || { kill "$ghpid" 2>/dev/null; wait "$ghpid" 2>/dev/null; }; rm -r -f "$ghsock"; free_slot; } || true' EXIT
fi
unset DELEGATE_GH_CWD
# Nothing of the caller's session reaches the child (budget.py STRIP is the same list): Claude Code's messaging socket
# and token, session ids, account and backend; Anthropic, OpenAI/Codex and agy credentials and session markers, which
# would switch the account a CLI bills; the SSH agent and GitHub tokens. gh gets an empty config, so no stored login
# either (nor git's gh credential helper): children never push or comment. The claude branch sets what its own
# account needs.
vertex_project=${ANTHROPIC_VERTEX_PROJECT_ID:-} vertex_region=${CLOUD_ML_REGION:-} vertex_adc=${GOOGLE_APPLICATION_CREDENTIALS:-}
while IFS= read -r v; do unset "$v"; done < <(compgen -e | grep -E '^(CLAUDE|ANTHROPIC_|ANTIGRAVITY_|AGY_|OPENAI_|CODEX_|GROK_|XAI_|CLOUD_ML_REGION$|GOOGLE_APPLICATION_CREDENTIALS$|GOOGLE_CLOUD_PROJECT$|GOOGLE_CLOUD_QUOTA_PROJECT$|GEMINI_API_KEY$|GOOGLE_API_KEY$|SSH_AUTH_SOCK$|GH_TOKEN$|GITHUB_TOKEN$|GH_ENTERPRISE_TOKEN$|GITHUB_ENTERPRISE_TOKEN$|GITHUB_PERSONAL_ACCESS_TOKEN$|GITLAB_TOKEN$|GL_TOKEN$|NPM_TOKEN$|NODE_AUTH_TOKEN$|YARN_NPM_AUTH_TOKEN$|CARGO_REGISTRY_TOKEN$|GEM_HOST_API_KEY$|TWINE_|PYPI_TOKEN$|HF_TOKEN$|HUGGING_FACE_HUB_TOKEN$|[Nn][Pp][Mm]_[Cc][Oo][Nn][Ff][Ii][Gg]_.*[Aa][Uu][Tt][Hh]|CARGO_REGISTRIES_.*_TOKEN$|POETRY_PYPI_TOKEN_|UV_PUBLISH_TOKEN$|REGISTRY_AUTH_FILE$)' || true)
nogh=$HOME/.cache/delegate/no-gh
mkdir -p "$nogh" && chmod 700 "$nogh"
export GH_CONFIG_DIR=$nogh GIT_TERMINAL_PROMPT=0
# Agents commit and tag unsigned: no one is there to touch a signing key.
export GIT_CONFIG_PARAMETERS="'commit.gpgsign=false' 'tag.gpgsign=false'"
# A confined run's shell inherits the CLI's environment, so only what a CLI needs to start is passed on (no list of secret
# names is complete). The rest stays in this script, unexported; the account's own settings are exported below. `clean`
# drops at launch what bash hands on without listing as a variable: odd names and exported functions.
clean=()
if [[ -n $confine ]]; then
  while IFS= read -r -d '' v; do
    v=${v%%=*}
    [[ $v =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || clean+=(-u "$v")
  done < <(env -0)
  ((${#clean[@]} == 0)) || clean=(env "${clean[@]}")
  while IFS= read -r v; do
    case $v in
      HOME | USER | LOGNAME | PATH | SHELL | LANG | LANGUAGE | LC_* | TZ | TERM | TMPDIR | XDG_*_HOME | XDG_RUNTIME_DIR) ;;
      DELEGATE_* | GH_CONFIG_DIR | GIT_TERMINAL_PROMPT | GIT_CONFIG_PARAMETERS | __CF_USER_TEXT_ENCODING) ;;
      HTTP_PROXY | HTTPS_PROXY | NO_PROXY | http_proxy | https_proxy | no_proxy) ;;
      SSL_CERT_FILE | SSL_CERT_DIR | NODE_EXTRA_CA_CERTS) ;;
      *) export -n "${v?}" ;;
    esac
  done < <(compgen -e)
fi
here=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null && pwd)
[[ -x $here/nodelegate/delegate ]] || install_fault "$here/nodelegate/delegate missing or not executable"
# A hidden home shows no link on the way to a folder (a linked ~/.cache or CLI home): a confined run names real paths.
if [[ -n $confine ]]; then
  here=$(cd -- "$here" && pwd -P) && out=$(cd -- "$(dirname -- "$out")" && pwd -P)/${out##*/} ||
    install_fault "a confined run's folders cannot be resolved"
fi
fence=''  # the guard project's hooks and deny rules, for a Claude child
if [[ -n $guard ]]; then fence=$(python3 -I "$here/fence.py" "$guard") || { echo "FAIL $target: the guard cannot be applied" >&2; exit 2; }; fi
ghnote="Use \`$here/ghshim/gh\`, not a bare \`gh\`, for GitHub reads (pr view/diff/list/checks, issue view/list, run view/list, api GET)."
[[ -n $ghsock ]] || ghnote="GitHub cannot be read from this run."  # no broker: fenced, another person's account, or no gh here
# GNU timeout bounds every run. Stock macOS has none, and Homebrew's coreutils names it gtimeout unless its gnubin is on
# PATH (a scheduled job's PATH often lacks it). Without either no target can run here.
timeout_bin=$(command -v timeout || command -v gtimeout) ||
  install_fault "GNU timeout is not on PATH (on macOS: brew install coreutils, which provides gtimeout)"
export DELEGATE_DEPTH=1 PATH=$here/nodelegate:$PATH
[[ -z $ghsock ]] || export DELEGATE_GH_SPOOL=$ghsock PATH=$here/ghshim:$PATH
[[ -z $fenced ]] || unset DELEGATE_GH_SPOOL  # nor the caller's own broker
unset DELEGATE_SHARED_OK DELEGATE_TIER
# A CLI that is not installed is not a failed run of it: say so (delegate-cli then tries another target, and the
# account is not held as logged out).
command -v "$tool" >/dev/null || { echo "FAIL $target: $tool is not installed (not on PATH)" >&2; exit 127; }
# A shared account's own lists are never read; Claude's are static aliases, so a tier resolves there (capped by models.py).
if [[ -z $model && ( -z $shared || ( $tool == claude && -n $tier ) ) && ( $tool != claude || -n $tier ) ]]; then
  # The tier's model and the tiers below it, or the newest models the account lists; then the static list. Models the
  # account refused are left out (models.py: a week; claude:work, until its monthly quota resets).
  # shellcheck disable=SC2086  # the static list is space-separated words
  if [[ -n $tier ]]; then found=$(python3 -I "$here/models.py" --tier "$tier" "$target" $dmodels 2>/dev/null) || found=''
  else found=$(python3 -I "$here/models.py" "$target" $dmodels 2>/dev/null) || found=''; fi
  if [[ -z $found && $target == codex:personal && $tier == balanced ]]; then
    echo "FAIL $target: no lower model available for a review on hold" >&2
    exit 1
  fi
  [[ -z $found ]] || dmodels=$found
fi
unset DELEGATE_SHARED_LAPSE  # (taken into $lapse above; the model CLI is not told)
if [[ -n $model ]]; then models=("$model"); else read -ra models <<<"$dmodels"; effort=${effort:-${deffort:-}}; fi
# Another person's Claude pool in agy takes no Opus, whatever chose the models (a list, the static one, DELEGATE_MODEL).
if [[ $target == agy-claude:personal2 ]]; then
  capped=(); for m in "${models[@]}"; do [[ $m == *opus* ]] || capped+=("$m"); done
  models=("${capped[@]:-claude-sonnet-5-5}")
fi
# The shared work budget's phase may limit a work account's model tier (budget.work_tier_cap). Whatever chose the models
# (the tier chain, the static list, DELEGATE_MODEL), any above the limit are dropped: nothing left fails the run, and a
# dearer model is never tried. When the phase cannot be read the run fails too.
workcap=''
if [[ $target == *:work ]]; then
  workcap=$(python3 -I "$here/models.py" --work-cap "$target" 2>/dev/null) || { echo "FAIL $target: cannot read the work budget phase" >&2; exit 1; }
  if [[ -n $workcap ]]; then
    allowed=$(python3 -I "$here/models.py" --work-allow "$target" "${models[@]}" 2>/dev/null) || allowed=''
    read -ra models <<<"$allowed"
    [[ ${#models[@]} -gt 0 ]] || { echo "FAIL $target: no model within the work budget's $workcap tier limit" >&2; exit 1; }
  fi
fi
# An audit on claude:work (monthly quota) never falls to Haiku, spent or not: a cheap model is no audit. Without a
# better model left, the run fails and says why, and `delegate run` keeps the account out of audits (models.py). The
# budget's lowest-tier phase overrides that: both work accounts then run Haiku only, whatever the kind.
if [[ $target == claude:work && $tier == top && -z $model && $workcap != cheap ]]; then
  better=(); for m in "${models[@]}"; do [[ $m == haiku ]] || better+=("$m"); done
  [[ ${#better[@]} -gt 0 ]] || { echo "FAIL $target: its monthly quota is spent: no model fit for an audit is left" >&2; exit 1; }
  models=("${better[@]}")
fi
exec 3>&2 # the trap can fire while the tool's own stderr redirect is still active
# limit_note: the CLI's own limit error line (never the child's answer), set where the run fails; delegate-cli reads a
# limit's reset time from it alone.
limit_note=''
trap 'trap - ERR; echo "FAIL $target: ${limit_note:+limit reached [$limit_note] }...$({ tail -c 300 "$err"; head -c 300 "$out"; } 2>/dev/null | tr -s "[:space:]" " ")" >&3 || true; rm -f "$out"' ERR

# The tool runs in the background so a TERM (the supervisor stopping) can be passed on: `timeout` puts the tool in a
# process group of its own, which a TERM to this script's group would miss.
tpid=''
trap '{ [[ -z $tpid ]] || { kill -TERM "$tpid" 2>/dev/null; wait "$tpid"; }; } || true; exit 143' TERM HUP
total_s=$timeout_s run_t0=  # (set by the first run) DELEGATE_TIMEOUT bounds the whole run: a fallback model gets what is left of it
run() {
  local t0=$SECONDS rc=0 lim=$timeout_s left; : "${run_t0:=$SECONDS}"; left=$((total_s - (SECONDS - run_t0)))
  ((left >= lim)) || lim=$left
  ((lim >= 1)) || return 124  # nothing left of the run's time
  "$timeout_bin" -k "$kill_grace" "$lim" "$@" 3>&- & tpid=$!  # (3 is delegate-cli's pipe: a process the tool leaves behind would keep the run open)
  wait "$tpid" || rc=$?
  # `timeout` itself may have been killed: its tool, in its process group, must not go on beside a fallback model or past this run.
  ((rc != 137)) || kill -KILL -- "-$tpid" 2>/dev/null || true
  tpid=''
  # `timeout` exits 124, or 137 when it had to KILL a tool that ignored its TERM: both are a timeout.
  ((rc != 137 || SECONDS - t0 < lim)) || rc=124
  return "$rc"
}

# Claude Code's own OS sandbox (bubblewrap and socat on Linux, Seatbelt on macOS) is there to confine a shell that runs
# anything; without it a child keeps the narrow read-only allowlist.
sandbox_usable() {
  [[ $(uname -s) == Darwin ]] && return 0
  command -v bwrap >/dev/null && command -v socat >/dev/null && bwrap --ro-bind / / --unshare-user true 2>/dev/null
}

# Directories and files a snapshot child must not read: credentials and other tools' logins (sets `deny`).
credential_denies() {
  deny=("$HOME/.ssh" "$HOME/.gnupg" "$HOME/.aws" "$HOME/.netrc" "$HOME/.config/gh" "$HOME/.config/gcloud"
        "$HOME/.config/claude" "$HOME/.local/share/keyrings" "$HOME/.git-credentials" "$HOME/.config/git/credentials"
        "$HOME/.docker" "$HOME/.kube" "$HOME/.config/containers" "$HOME/.npmrc" "$HOME/.pypirc" "$HOME/.cargo/credentials"
        "$HOME/.cargo/credentials.toml" "$HOME/.password-store" "$HOME/.mozilla" "$HOME/.config/google-chrome"
        "$HOME/.config/chromium" "$HOME/.gem/credentials" "$HOME/.local/share/gem/credentials" "$HOME/.yarnrc.yml"
        "$HOME/.m2/settings.xml" "$HOME/.config/pip" "$HOME/.azure" "$HOME/.vault-token" "$HOME/.terraform.d"
        "$HOME/.config/hub" "${XDG_RUNTIME_DIR:-/run/user/$UID}/containers"
        "$HOME/.local/state/agent-start")  # the tmux server that drives the owner's own agent sessions
  [[ $(uname -s) != Darwin ]] || deny+=("$HOME/Library/Application Support/Firefox" "$HOME/Library/Application Support/Google/Chrome"
        "$HOME/Library/Application Support/Chromium" "$HOME/Library/Application Support/Claude" "$HOME/Library/Cookies"
        "$HOME/Library/Safari" "$HOME/Library/Mail" "$HOME/Library/Messages")  # the macOS homes of the browsers' and apps' logins
  for d in "$HOME"/.claude* "$HOME"/.codex* "$HOME"/.gemini* "$HOME"/.grok-*; do [[ ! -e $d ]] || deny+=("$d"); done
  # xAI's installer puts grok's own program in ~/.grok/bin and downloads: those stay readable, the rest of it does not.
  for d in "$HOME"/.grok/* "$HOME"/.grok/.[!.]*; do [[ ! -e $d || $d == */bin || $d == */downloads ]] || deny+=("$d"); done
}

# The folders a confined run may open besides its own (sets `allowed`: r=DIR, w=DIR), checked against the credential list:
# a folder that holds or sits in one, or holds the home, refuses the run.
allowed_folders() {
  local d
  allowed=()
  while IFS= read -r d; do [[ -z $d ]] || allowed+=("r=$d"); done <<<"$allow_read"
  while IFS= read -r d; do [[ -z $d ]] || allowed+=("w=$d"); done <<<"$allow_write"
  credential_denies
  python3 -I "$here/confine.py" check "$HOME" "$guard" ${allowed[@]+"${allowed[@]}"} -- "${deny[@]}" ||
    unsupported "--confine: an allowed folder is refused"
}

# What a child in a throwaway snapshot may do, told to it (the sandboxes enforce it; this saves it trying what fails).
snapnote() {  # $1 scratch dir, $2 what to say about gh, $3 what to say about the network
  printf '%s' "You work in a throwaway copy of the repository: run any shell command you need (git log, diff, show, blame, fetch, branch, commit with -s; builds, tests, rg, find). Keep your writes to the copy and \`$1\` (also \$TMPDIR, for scratch files): the owner's checkout is not yours to touch. $3 If \`git worktree add\` is refused, use \`git clone -q . \$TMPDIR/co\` for a second checkout (it shares the objects). $2 Nothing is sent out: no pushes, no comments or posts, no credentials. Nobody can answer a question or grant permission: do not ask, do what you can and say what you could not check."
}

# A CLI with no sandbox of its own, run with permissions skipped, is boxed here (sets `box`): the system is read-only;
# it writes only the snapshot, the run's scratch directory and its own config dir (its login); other credential
# directories are hidden, as for a Claude child. Call credential_denies first.
os_box() {  # <snapshot> <scratch> <login dir>
  local snap=$1 ctmp=$2 dir=$3 d xrd rdir rhere
  if [[ $(uname -s) == Darwin ]]; then
    # macOS has no bubblewrap: a Seatbelt profile (seatbelt.py) does the same job with sandbox-exec.
    command -v sandbox-exec >/dev/null && sandbox-exec -p '(version 1)(allow default)' true 2>/dev/null ||
      unsupported "$tool in a snapshot needs sandbox-exec (it has no sandbox of its own)"
    box=(sandbox-exec -p "$(python3 -I "$here/seatbelt.py" "$snap" "$ctmp" "$dir" "$here" "${deny[@]}")")
  else
    command -v bwrap >/dev/null && bwrap --ro-bind / / --unshare-user true 2>/dev/null ||
      unsupported "$tool in a snapshot needs bubblewrap (it has no sandbox of its own)"
    # Runtime sockets (D-Bus and the keyring behind it, ssh and gpg agents, tmux, container engines) and /tmp are hidden: a
    # read-only bind does not stop connect(). Hidden first, then what the run needs is bound back over them.
    xrd=${XDG_RUNTIME_DIR:-/run/user/$UID}
    box=(bwrap --ro-bind / / --dev /dev --proc /proc --die-with-parent --new-session --tmpfs /tmp)
    [[ ! -d $xrd ]] || box+=(--tmpfs "$xrd")
    # System sockets that hand out tickets, smartcard access or the VPN: hidden too (abstract sockets, X11 among them, stay)
    for d in /run/.heim_org.h5l.kcm-socket /run/pcscd/pcscd.comm /run/tailscale/tailscaled.sock /run/netbird/sock; do
      [[ ! -S $d ]] || box+=(--ro-bind /dev/null "$d")
    done
    deny+=("$HOME/.Xauthority")
    for d in "${deny[@]}"; do
      [[ -e $d && $d != "$xrd"/* ]] || continue  # (the runtime dir is hidden whole)
      d=$(realpath -- "$d")  # bwrap cannot mount on a symlink
      if [[ -d $d ]]; then box+=(--tmpfs "$d"); else box+=(--ro-bind /dev/null "$d"); fi
    done
    # Its own login dir, the snapshot and scratch (any of which may sit under a hidden dir), and delegate's own shims
    # (gh, nobrowser), which may live under a hidden config dir (the plugin's).
    rdir=$(realpath -- "$dir"); rhere=$(realpath -- "$here")
    box+=(--bind "$snap" "$snap" --bind "$ctmp" "$ctmp" --bind "$rdir" "$rdir" --ro-bind "$rhere" "$rhere")
  fi
}

launch() {
local model=$1 cprompt='' lp=$prompt ctmp='' ans; local -a cenv=()  # each try starts from the task's own prompt
rm -f "$out" "$err"
# A child that failed can have swapped .git for a link before the next try: it is checked again, not trusted from the start.
[[ -z $snap || ! -L $snap/.git ]] || { echo "refusing: $snap/.git became a link" >&2; exit 2; }
case $tool in
  agy)
    # agy has no telemetry or data-sharing switches.
    opts=(--mode=accept-edits --dangerously-skip-permissions --disable-slash-commands
          --print-timeout="${timeout_s}s")
    [[ -n $model ]] && opts+=(--model "$model")
    [[ -n $effort ]] && opts+=(--effort "$effort")
    case $account in
      personal)  dir=$HOME/.gemini ;;
      # No keyring on a null bus, so credentials live in this dir, not the shared default login.
      personal2) dir=$HOME/.gemini-per2; export DBUS_SESSION_BUS_ADDRESS=unix:path=/dev/null
        # On macOS the login is one Keychain item for every dir: a file store keeps it apart from personal's.
        [[ $(uname -s) == Darwin ]] && export AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 ;;
      *) unsupported "no agy $account login configured" ;;
    esac
    need_dir "$dir"
    # Never a browser: a logged-out agy opens a sign-in page on every run (see nobrowser/xdg-open).
    nobrowser=$here/nobrowser
    [[ -x $nobrowser/xdg-open && -x $nobrowser/open ]] || install_fault "$nobrowser shims missing or not executable"
    # Empty, not unset: an unset WAYLAND_DISPLAY makes libwayland fall back to wayland-0 (GNOME's live display).
    unset DISPLAY
    export WAYLAND_DISPLAY='' BROWSER=$nobrowser/xdg-open PATH=$nobrowser:$PATH
    ctmp=${TMPDIR:-/tmp}
    [[ -z $snap || -n $write ]] || { ctmp=$out.tmp; mkdir -p "$ctmp"; }
    [[ -z $snap || -n $write ]] || lp="$(snapnote "$ctmp" "$ghnote" "The network is yours to read from (dependencies, public pages), never to send anything out with.")

$prompt"
    box=()
    if [[ -n $snap && -z $write ]]; then
      credential_denies
      # The box hides the Keychain, and only personal2's login is a file (AGY_CLI_FORCE_FILE_TOKEN_STORAGE above).
      [[ $(uname -s) != Darwin || $account == personal2 ]] ||
        unsupported "agy:$account in a snapshot needs sandbox-exec and a file login (its login is in the Keychain)"
      os_box "$snap" "$ctmp" "$dir"
    fi
    TMPDIR=$ctmp GOTMPDIR=$ctmp GOCACHE=$ctmp/go-build run ${box[@]+"${box[@]}"} agy --prompt="$lp" --gemini_dir="$dir" "${opts[@]}" >"$out" 2>"$err" ;;
  grok)
    [[ $account == personal ]] || unsupported "no grok $account login configured"
    dir=$HOME/.grok-personal
    need_dir "$dir"
    # Its own home, never ~/.grok, and no API key (it would bill the API, not the plan). laptop-setup's `grok` wrapper
    # turns off self-update, telemetry, sharing and Claude's and Cursor's folders; here, what it leaves on.
    export GROK_HOME=$dir GROK_DISABLE_API_KEY_AUTH=1 GROK_MANAGED_MCPS_ENABLED=0 GROK_CODEX_MCPS_ENABLED=0 \
      GROK_CODEX_HOOKS_ENABLED=0
    # No login file: nothing is started.
    [[ -f $dir/auth.json ]] || { loggedout=1; return 1; }
    nobrowser=$here/nobrowser
    unset DISPLAY
    export WAYLAND_DISPLAY='' BROWSER=$nobrowser/xdg-open PATH=$nobrowser:$PATH
    opts=(--no-auto-update --always-approve --no-wait-for-background --disallowed-tools Agent --output-format plain)
    [[ -n $model ]] && opts+=(--model "$model")
    if [[ -n $effort ]]; then  # its models stop at xhigh, and grok-4.5 at high
      ans=$effort
      [[ $ans != max ]] || ans=xhigh
      [[ $1 != grok-4.5 || $ans != xhigh ]] || ans=high
      opts+=(--reasoning-effort "$ans")
    fi
    ctmp=$out.tmp; mkdir -p "$ctmp"  # always boxed: with no snapshot it writes only this folder
    [[ -z $snap ]] || lp="$(snapnote "$ctmp" "$ghnote" "The network is yours to read from (dependencies, public pages), never to send anything out with.")

$prompt"
    credential_denies
    os_box "${snap:-$ctmp}" "$ctmp" "$dir"
    TMPDIR=$ctmp GOTMPDIR=$ctmp GOCACHE=$ctmp/go-build run ${box[@]+"${box[@]}"} grok "${opts[@]}" --single="$lp" </dev/null >"$out" 2>"$err" ;;
  codex)
    # No connectors, plugins, browser, memory or analytics (web search stays on).
    opts=(--ephemeral --skip-git-repo-check -c analytics.enabled=false -c feedback.enabled=false)
    for f in apps plugins browser_use computer_use memories; do opts+=(--disable "$f"); done
    # A shared run also skips the account's config and rules: an MCP server there could start agents.
    # --web off: no web search, no network for the shell, and none of the user's config (its MCP servers, exporters) or
    # rules (an allow rule runs its command outside the sandbox).
    [[ $web != off ]] || opts+=(-c 'web_search="disabled"' -c sandbox_workspace_write.network_access=false)
    [[ -z $fenced$shared ]] || opts+=(--ignore-user-config --ignore-rules)
    # A shared run starts no subagents: no run slot or cap of their own, and they may pick a costlier model.
    # (the account's own config can turn multi_agent_v2 on, which agents.enabled does not override)
    [[ -z $shared ]] || opts+=(-c agents.enabled=false --disable multi_agent --disable multi_agent_v2)
    # Writes stay inside the working directory (Codex's own sandbox): a throwaway snapshot lets git, builds and tests
    # write there; an in-place run is read-only unless --write.
    # A confined run has a permission profile instead (below): `--sandbox` would replace it.
    if [[ -z $confine ]]; then
      [[ -n $write || -n $snap ]] && opts+=(--sandbox=workspace-write) || opts+=(--sandbox=read-only)
    fi
    # Codex keeps .git read-only inside its workspace; the snapshot's own git directory is the child's to write, and so is
    # the snapshot root when the run started in a subdirectory of it.
    if [[ -z $confine && -n $snap && -z $write && -d $snap/.git ]]; then
      opts+=(-c "sandbox_workspace_write.writable_roots=[\"$snap\",\"$snap/.git\"]")
    fi
    [[ -n $model ]] && opts+=(-m "$model")
    [[ -n $effort ]] && opts+=(-c "model_reasoning_effort=\"$effort\"")
    case $account in
      work)      dir=$HOME/.codex ;;
      personal)  dir=$HOME/.codex-personal ;;
      personal2) dir=$HOME/.codex-personal2 ;;
      *) unsupported "unknown account" ;;
    esac
    [[ -z $confine || ! -d $dir ]] || dir=$(cd -- "$dir" && pwd -P)
    need_dir "$dir"
    # Its write sandbox puts empty .git, .codex and the like in $TMPDIR and leaves them when killed: not a shared one.
    ctmp=${TMPDIR:-/tmp}
    [[ -z $write && -z $snap ]] || { ctmp=$out.tmp; mkdir -p "$ctmp"; }
    [[ -z $snap || -n $write ]] || lp="$(snapnote "$ctmp" "$ghnote" "The shell has no network: a build that needs to download something fails, so say so rather than skip it.")

$prompt"
    box=() cli=(codex) answer=$out
    if [[ -n $confine ]]; then
      command -v bwrap >/dev/null && bwrap --ro-bind / / --unshare-user true 2>/dev/null ||
        unsupported "a confined codex run needs bubblewrap"
      allowed_folders
      # The box shows the CLI's process only the system, its login and the run's folders; the profile hides the login from
      # the model's shell. codex writes the answer itself, outside that shell's profile, so into a folder the profile hides
      # too: a link planted at the answer's path would otherwise have it write into its login folder.
      rm -rf "$out.ans"; mkdir "$out.ans"
      ans=$(realpath -- "$out.ans")
      while IFS= read -r -d '' a; do box+=("$a"); done < <(python3 -I "$here/confine.py" box "$HOME" "$snap" "$ctmp" "$dir" "$here" \
        codex "w=$ans" ${allowed[@]+"${allowed[@]}"})
      ((${#box[@]} > 2)) || install_fault "confine.py could not build the box"
      cli=("${box[${#box[@]} - 1]}"); unset "box[${#box[@]} - 1]"
      table=$(python3 -I "$here/confine.py" profile "$snap" "$ctmp" "$dir" "$ans" ${allowed[@]+"${allowed[@]}"}) ||
        install_fault "confine.py could not build codex's profile"
      opts+=(-c 'default_permissions="delegate_confined"' -c "permissions.delegate_confined.filesystem=$table"
             -c permissions.delegate_confined.network.enabled=false)
      answer=$ans/answer
    fi
    TMPDIR=$ctmp GOTMPDIR=$ctmp GOCACHE=$ctmp/go-build CODEX_HOME=$dir run ${clean[@]+"${clean[@]}"} ${box[@]+"${box[@]}"} "${cli[@]}" exec "${opts[@]}" \
      -o "$answer" -- "$lp" </dev/null >/dev/null 2>"$err"
    rc=$?
    if [[ $answer != "$out" ]]; then
      [[ ! -f $answer || -L $answer ]] || mv "$answer" "$out"
      rm -rf "$out.ans"
    fi
    (exit "$rc") ;;
  claude)
    # No MCP servers/connectors, user skills, memory writes or telemetry (web tools stay on).
    opts=(--no-session-persistence --strict-mcp-config --disable-slash-commands)
    webtools=(WebFetch WebSearch) webdeny=()
    [[ $web != off ]] || { webtools=(); webdeny=(WebFetch WebSearch); }
    sandboxed='' settings=$fence
    [[ -n $write || -z $snap ]] || ! sandbox_usable || sandboxed=1
    if [[ -n $write ]]; then opts+=(--dangerously-skip-permissions)
    elif [[ -n $confine && -z $sandboxed ]]; then unsupported "a confined claude run needs its sandbox (bubblewrap, socat)"
    elif [[ -n $sandboxed ]]; then
      # A throwaway snapshot: any shell command, inside Claude Code's own OS sandbox. It writes only to the snapshot and
      # this run's scratch dir, cannot read credential dirs, and `git push` is denied (the snapshot has no remote either).
      ctmp=$out.tmp; mkdir -p "$ctmp"
      # delegate's own shims stay readable even when the plugin lives under a denied Claude config dir (~/.claude/plugins)
      credential_denies
      top=$snap
      # A confined run: the home, temp and runtime dirs are unreadable to the shell but for the run's folders and the
      # allowed ones, and the shell is the only file tool, since Read, Grep and Glob run outside the sandbox.
      hid='' more_read='' more_write='' nowrite=''
      if [[ -n $confine ]]; then
        allowed_folders
        hid=$(python3 -I "$here/confine.py" hidden "$HOME") || install_fault "confine.py could not list what to hide"
        nowrite=$(python3 -I "$here/confine.py" shared "$HOME") || install_fault "confine.py could not list what to deny"
        more_read=$ctmp$'\n'$(realpath -- "$(command -v claude)")$'\n'$allow_read$'\n'$allow_write more_write=$allow_write
        # On macOS the shell's $TMPDIR and the file claude tracks its directory in are under CLAUDE_CODE_TMPDIR only when
        # that path is short enough for a socket (the run's folder is not), else under the shared folder denied below.
        if [[ $(uname -s) == Darwin && -z $stmp ]]; then
          trap '[[ -z $stmp ]] || rm -r -f "$stmp" || true; free_slot' EXIT  # first, for a signal; fenced, so no gh trap
          stmp=$(mktemp -d /private/tmp/dl-XXXXXX) || install_fault "no short temp folder for a confined run"
        fi
        [[ -z $stmp ]] || more_read+=$'\n'$stmp more_write+=$'\n'$stmp
      fi
      # A subagent picks its own model and effort and takes no run slot: none on another person's account.
      lent=(); [[ -z $shared ]] || lent=(Agent Workflow)
      rdeny=(); for d in "${deny[@]}"; do rdeny+=("Read(/$d)" "Read(/$d/**)"); done  # the Read tool too, not only the shell
      # Package registries and download hosts only (not github.com: it takes pushes), so builds and tests can fetch their
      # dependencies. The child's web tools reach any page anyway, so this is no new way out for a read secret.
      netallow="pypi.org files.pythonhosted.org registry.npmjs.org registry.yarnpkg.com proxy.golang.org sum.golang.org
                crates.io static.crates.io index.crates.io rubygems.org repo.maven.apache.org repo1.maven.org
                codeload.github.com raw.githubusercontent.com objects.githubusercontent.com"
      # A fenced run's shell reaches no host at all, and a guarded one runs the guard's hooks in place of none.
      [[ -z $fenced ]] || netallow=''
      settings=$(NETALLOW=$netallow FENCE=$fence HIDDEN=$hid MORE_READ=$more_read MORE_WRITE=$more_write NOWRITE=$nowrite python3 -I -c '
import json, os, sys
fence = json.loads(os.environ["FENCE"] or "null")
hid, more_read, more_write, nowrite = (list(filter(None, os.environ[k].split("\n")))
                                       for k in ("HIDDEN", "MORE_READ", "MORE_WRITE", "NOWRITE"))
print(json.dumps({**(fence or {"disableAllHooks": True}), "sandbox": {"enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
                              "allowUnsandboxedCommands": False,
                              "network": {"allowedDomains": os.environ["NETALLOW"].split()},
                              "filesystem": {"allowWrite": sys.argv[1:4] + more_write,
                                             **({"denyWrite": nowrite} if nowrite else {}),
                                             "allowRead": [sys.argv[1], sys.argv[4], sys.argv[5]] + more_read,
                                             "denyRead": hid + sys.argv[6:]}}}))' "$top" "$ctmp" "$top/.git" "$here/ghshim" \
        "$here/nodelegate" "${deny[@]}")
      readtools="Read Grep Glob "
      if [[ -n $confine ]]; then
        readtools=''
        tools="Bash,WebFetch,WebSearch"; [[ $web != off ]] || tools="Bash"
        opts+=(--tools "$tools")
      fi
      opts+=(--permission-mode dontAsk --settings "$settings" --setting-sources ""
             --allowedTools "$readtools${webtools[*]-} Bash"
             --disallowedTools "Bash(git push:*)" ${lent[@]+"${lent[@]}"} ${webdeny[@]+"${webdeny[@]}"}
             "${rdeny[@]}")
      # Package managers cache under $HOME, which is read-only here: point their caches at the run's scratch directory.
      cenv=(TMPDIR="$ctmp" XDG_CACHE_HOME="$ctmp/cache" GOCACHE="$ctmp/go-build" GOTMPDIR="$ctmp" GOPATH="$ctmp/go" GOFLAGS="-modcacherw ${GOFLAGS:-}"
            npm_config_cache="$ctmp/npm" YARN_CACHE_FOLDER="$ctmp/yarn" CARGO_HOME="$ctmp/cargo")
      # claude itself reads a file named as @path in the prompt, outside the shell's sandbox, and hands the model its
      # text: a confined run's prompt names files only for the shell to open.
      # Its shell writes each command's output to a file under claude's temp folder, /tmp by default: hidden here, so on
      # macOS even cat failed on its own stdout. The run's scratch folder (the short one on macOS) is one the shell may read.
      [[ -z $confine ]] || cenv+=(CLAUDE_CODE_DISABLE_FILE_MENTIONS=1 CLAUDE_CODE_DISABLE_ATTACHMENTS=1
                                  CLAUDE_CODE_TMPDIR="${stmp:-$ctmp}")
      netnote="The shell reaches only package registries and download hosts (pypi, npm, Go, crates, Maven, GitHub's raw and archive hosts): any other host fails, so say so rather than skip it."
      [[ -z $fenced ]] || netnote="The shell has no network: a build that needs to download something fails, so say so rather than skip it."
      cprompt="$(snapnote "$ctmp" "$ghnote" "$netnote")

$prompt"
    else  # read-only: Glob and Grep can come back empty, so rgs (ripgrep without its program-running flags) and ls too
      tools="Read,Grep,Glob,Bash,WebFetch,WebSearch"
      [[ $web != off ]] || tools="Read,Grep,Glob,Bash"
      opts+=(--tools "$tools" --permission-mode dontAsk
             --allowedTools "Read Grep Glob ${webtools[*]-} Bash($here/rgs:*) Bash(ls:*)")
      [[ -z ${webdeny[*]-} ]] || opts+=(--disallowedTools "${webdeny[@]}")
      # fenced: none of the user's settings, whose allow rules could widen the shell; the guard's in their place
      if [[ -n $fenced ]]; then opts+=(--setting-sources ""); [[ -z $fence ]] || opts+=(--settings "$fence"); fi
      cprompt="To list and search files, use \`$here/rgs\` (ripgrep: \`rgs --files\`, \`rgs -n PATTERN\`) and \`ls\` through Bash; the Glob and Grep tools can return nothing here. The shell also runs read-only git commands (log, diff, show, blame, status, branch); anything else is denied. Nobody can answer a question or grant permission: do not ask, do what you can and say what you could not check.

$prompt"
    fi
    [[ -n $model ]] && opts+=(--model "$model")
    [[ -n $effort ]] && opts+=(--effort "$effort")
    # Another person's account and the org's are capped in money as well as time.
    [[ -z $max_usd ]] || opts+=(--max-budget-usd "$max_usd")
    export DISABLE_TELEMETRY=1 DISABLE_ERROR_REPORTING=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
           CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY=1
    case $account in
      # The work launchers' own settings (laptop-setup's cwork sources the same file: Vertex project and region, the
      # work home), so any session can delegate to work Claude; without that file, the caller's Vertex settings.
      work)      if [[ -f $HOME/.config/claude/work-env ]]; then
                   set +u; . "$HOME/.config/claude/work-env" || unsupported "sourcing ~/.config/claude/work-env failed"; set -u
                 else
                   [[ -z $vertex_project ]] || export ANTHROPIC_VERTEX_PROJECT_ID=$vertex_project
                   [[ -z $vertex_region ]] || export CLOUD_ML_REGION=$vertex_region
                   [[ -z $vertex_adc ]] || export GOOGLE_APPLICATION_CREDENTIALS=$vertex_adc
                 fi
                 export CLAUDE_CODE_USE_VERTEX=1 ;;
      # Named, not unset: on macOS an unset CLAUDE_CONFIG_DIR is a separate (maybe logged-out) Keychain login.
      personal)  export CLAUDE_CODE_USE_VERTEX=0 CLAUDE_CONFIG_DIR=$HOME/.claude ;;
      personal2) export CLAUDE_CODE_USE_VERTEX=0 CLAUDE_CONFIG_DIR=$HOME/.claude-per2 ;;
      *) unsupported "unknown account" ;;
    esac
    run ${clean[@]+"${clean[@]}"} env ${cenv[@]+"${cenv[@]}"} claude -p "${opts[@]}" -- "${cprompt:-$prompt}" </dev/null >"$out" 2>"$err" ;;
esac || { rc=$?; echo "delegate: $tool ${model:-default} exited $rc" >>"$err"; [[ $rc != 124 ]] || timedout=1
  # grok's signed-out error runs over several lines, so the last ones do not show it
  [[ $tool != grok ]] || ! grep -qs '^Error: Not signed in' "$err" || loggedout=1
  return 1; }
# Some CLIs exit 0 and write API/quota errors to stdout as the "answer"; a signed-out agy prints its login prompt.
# Signed out, agy exits 0 with its login prompt as the whole reply: a short reply that starts with it, never an answer
# that mentions it.
if [[ $tool == agy ]] && { { (($(wc -c <"$out" 2>/dev/null || echo 0) < 2000)) &&
     head -n 1 "$out" 2>/dev/null | grep -q '^Authentication required'; } ||
     grep -qs '^Authentication required' "$err"; }; then loggedout=1; return 1; fi
[[ -s $out ]] && ! head -c 40 "$out" | grep -qE "^(API Error|You've hit your)"
}

# Try each candidate model until one produces an answer; the last failure is reported. A signed-out account fails
# the same way for every model, so stop there; so does a timeout, which another model would only repeat in full.
ok='' loggedout='' timedout=''
# A model codex refuses is remembered for a week (models.py), so a new model costs one refusal, not one per run. Only
# codex's own last `ERROR:` line counts, never the transcript or the prompt, and only phrases about the model (measured:
# "ERROR: The 'x' model is not supported when using Codex with a ChatGPT account."). agy gives the same error for an
# unknown model as for an unsupported effort, so its own model list decides instead (models.py).
denied_re="model is not supported|model_not_found|does not have access to (the )?model|model .{0,60}does not exist"
# claude:work has a monthly quota: Sonnet and Opus work until it is spent, then only Haiku answers. A refusal of a
# better model (a quota or an allow-list answer) is remembered until the month resets (models.py) and a review or lookup
# falls through to Haiku; an audit does not (above). It is remembered only when all three hold, so a transient fault, an
# IAM problem or text a model wrote cannot lock a model out:
#  1. the same model, asked a fixed short prompt (never the task's text), is refused again with quota wording;
#  2. that reply is not a rate limit, an overload or a per-minute quota;
#  3. Haiku then answers (the task, or for an audit a probe), so the account itself works.
quota_re="quota|usage limit|monthly|spend limit|exhaust|hit your|not allowed|not permitted|does not have access|not available"
transient_re="rate.?limit|overload|temporar|try again|timed? ?out|connection|per.?minute|per.?second"
refused_models=()
probe() {  # <model>: ask a fixed short question with no tools; sets probe_out (its answer) and probe_err (the CLI's error)
  local pout=$out.probe perr=$err.probe timeout_s=120  # bounded, and capped in money like the run
  local -a extra=(); [[ -z $max_usd ]] || extra=(--max-budget-usd "$max_usd")
  if [[ -n $fenced ]]; then
    extra+=(--setting-sources "")
    [[ -z $settings ]] || extra+=(--settings "$settings")
  fi
  run claude -p --no-session-persistence --strict-mcp-config --disable-slash-commands --permission-mode dontAsk --tools "" \
    ${extra[@]+"${extra[@]}"} --model "$1" --effort low -- "Reply with exactly: ok" </dev/null >"$pout" 2>"$perr" || true
  probe_out=$(head -n 1 "$pout" 2>/dev/null | head -c 400 || true)
  probe_err=$({ head -n 1 "$pout" 2>/dev/null; tail -n 2 "$perr" 2>/dev/null; } | grep -iE "^API Error|hit your" | head -c 400 || true)
  rm -f "$pout" "$perr"
}
confirm_refusal() {  # <model>: does the CLI refuse this model for a fixed prompt, in the CLI's own words?
  probe "$1"
  grep -qiE "$quota_re" <<<"$probe_err" && ! grep -qiE "$transient_re" <<<"$probe_err"
}
# The spend cap is per CLI call, so another person's Claude account gets one call: a fallback would have a whole cap again.
[[ -z $shared || $tool != claude ]] || models=("${models[0]}")
for m in "${models[@]}"; do
  if launch "$m"; then ok=1; break; fi
  [[ -z $loggedout && -z $timedout ]] || break
  if [[ $target == claude:work && -n $m && $m != haiku && -z $model ]]; then
    # Only a reply that looks like the CLI's own error is worth a probe; the probe decides.
    reply=$({ head -n 1 "$out" 2>/dev/null; tail -n 2 "$err" 2>/dev/null; } | grep -iE "^API Error|hit your" | head -c 400 || true)
    # a rate limit or an overload is not worth a probe; neither is an error that does not speak of a quota
    if grep -qiE "$quota_re" <<<"$reply" && ! grep -qiE "$transient_re" <<<"$reply" && confirm_refusal "$m"; then
      refused_models+=("$m")
    fi
  fi
  if [[ $tool == codex && -n $m && -z $model ]] && grep '^ERROR:' "$err" 2>/dev/null | tail -n 1 | grep -qE "$denied_re"; then
    python3 -I "$here/models.py" --record "$target" "$m" denied 2>/dev/null || true
  fi
done
# An answer shows the account works; an audit never runs Haiku, so a probe stands in when it got none.
works=''
[[ -z $ok ]] || works=1  # any answer shows the account works, so a model it refused is the quota's
if [[ -z $ok && -z $works && $tier == top && ${#refused_models[@]} -gt 0 ]]; then
  probe haiku; [[ $probe_out == [Oo][Kk]* && -z $probe_err ]] && works=1
fi
if [[ -n $works && ${#refused_models[@]} -gt 0 ]]; then
  for r in "${refused_models[@]}"; do python3 -I "$here/models.py" --record "$target" "$r" denied 2>/dev/null || true; done
fi
# An audit left with nothing better: the quota is spent, which is not a sign-in failure whatever status code it carried.
if [[ -z $ok && -n $works && $tier == top && ${#refused_models[@]} -eq ${#models[@]} ]]; then
  rm -f "$out"; echo "FAIL $target: its monthly quota is spent: no model fit for an audit is left" >&2; exit 1
fi
[[ -z $ok || -n $model || -n $shared ]] ||
  python3 -I "$here/models.py" --record "$target" "${m:-}" ok 2>/dev/null || true
if [[ -z $ok ]]; then
  # A sign-in failure, judged only from the CLI's own error line (never the transcript or an echoed prompt), ends with
  # delegate's own marker: `delegate run` then keeps the target out of picks for a while.
  auth_re="\b(401|403|unauthori[sz]ed|unauthenticated|invalid_api_key|incorrect api key|invalid_grant|not logged in|authentication required|reauthenticat[a-z]*)\b"
  # Claude's login replies, matched as whole openings: an answer may start with the same words.
  claude_login="^(Not logged in|Login expired|OAuth token revoked|Invalid API key) · |^Failed to authenticate[.:] "
  # Only when the CLI itself exited non-zero (not a timeout or a signal), and only its final error: for codex the last
  # stderr line before delegate's own "exited" line, for Claude the first line of its reply.
  own_error='' agy_error='' tail2=$(grep -v '^[[:space:]]*$' "$err" 2>/dev/null | tail -n 2 || true)
  cli_rc=$(sed -n 's/^delegate: .* exited \([0-9]*\)$/\1/p' <<<"$tail2" | tail -n 1)
  if [[ -n $cli_rc && $cli_rc != 0 && $cli_rc != 124 && $cli_rc -lt 128 ]]; then
    case $tool in
      codex)  own_error=$(head -n 1 <<<"$tail2" | grep '^ERROR:' || true) ;;
      claude) own_error=$(head -n 1 "$out" 2>/dev/null | grep -E "^(API Error|You've hit your|Claude AI usage limit)|$claude_login" | head -c 300 || true) ;;
      grok)   own_error=$(head -n 1 <<<"$tail2" | grep '^Error: ' | head -c 300 || true) ;;
      agy)    agy_error=$(head -n 1 <<<"$tail2" | grep '^AGY_ERROR: ' | head -c 500 || true) ;;  # (not a sign-in test)
    esac
  fi
  limit_src=${own_error:-$agy_error}
  if [[ -n $limit_src ]] && grep -qiE "usage limit|quota|rate limit|hit your" <<<"$limit_src"; then
    limit_note=$(head -c 500 <<<"$limit_src" | tr -s '[:space:]' ' ' | tr -d '[]')
    limit_note=${limit_note% }
  fi
  if [[ -n $loggedout ]] || grep -qiE "$auth_re|$claude_login" <<<"$own_error"; then
    trap - ERR
    rm -f "$out"  # <out-file>.err stays, as for any failure
    [[ $tool != grok ]] || own_error='run `GROK_HOME=~/.grok-personal grok login`'
    echo "signin failed: $target (${own_error:-login prompt})" | head -c 300 >&2
    echo >&2
    exit 3
  fi
  false
fi
rm -f "$err"
echo "delegate-model: ${m:-default}"
echo "$out $(wc -c <"$out")B"
