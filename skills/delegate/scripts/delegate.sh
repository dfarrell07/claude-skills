#!/usr/bin/env bash
# Run one prompt on one agent CLI under one account; write the final answer to a file.
# Usage: delegate.sh <tool>:<account> <prompt-file> [out-file]
#   tool:    agy | codex | claude
#   account: work | personal | personal2
# Prints only the output path and size, so callers never pay for the answer
# until they choose to read it. On failure prints FAIL, leaves no out-file and
# keeps the tool's stderr in <out-file>.err.
# Optional env:
#   DELEGATE_MODEL, DELEGATE_EFFORT (low|medium|high|xhigh|max). Unset: per-target defaults
#     below, trying fallback models in order. Setting DELEGATE_MODEL uses only that model.
#   DELEGATE_SHARED_OK=1   set only by `delegate run` after it checks a shared account's headroom (claude:personal2)
#   DELEGATE_MAX_USD   spend cap for a shared-account run (default and maximum 1; shared runs ignore model, and effort above medium)
#                      and a claude:work run (default and maximum 3)
#   DELEGATE_WRITE=1   allow edits (default read-only; agy always runs with edits allowed)
#   DELEGATE_TIMEOUT   seconds before the run is killed (default 1800; agy 3000, since high effort takes ~17 min); a
#                      timeout ends the run (no fallback model gets a fresh full timeout), and a tool that ignores the
#                      TERM is KILLed DELEGATE_KILL_GRACE seconds later (default 30)
set -Eeuo pipefail
umask 077

target=${1:?target: <agy|codex|claude>:<work|personal|personal2>}
prompt_file=${2:?prompt file}
[[ $target == *:* ]] || { echo "target must be <tool>:<account>" >&2; exit 2; }
[[ -r $prompt_file ]] || { echo "cannot read $prompt_file" >&2; exit 2; }
kind=${target%%:*} account=${target#*:}
tool=${kind%%-*}  # agy-claude runs on agy
# A delegated agent never delegates again: depth is passed down, and children also find a refusing `delegate` first
# on PATH in case their CLI drops the variable.
((${DELEGATE_DEPTH:-0} < 1)) || { echo "refusing: already inside a delegated run" >&2; exit 2; }
# The personal2 accounts belong to another person and exist only on personal machines: laptop-setup records the
# machine's profile, and anything but a readable "personal" counts as a work machine.
if [[ $account == personal2 ]] && ! python3 -I -c '
import json, os, sys
try:
    p = json.load(open(os.path.expanduser("~/.local/share/laptop-setup/machine.json"))).get("profile")
except Exception:
    p = None
sys.exit(p != "personal")' 2>/dev/null; then
  echo "refusing $target: another person's account, used only on personal machines (this one is not; profile in" \
    "$HOME/.local/share/laptop-setup/machine.json)" >&2
  exit 2
fi
# claude:personal2 is another person's own account: only `delegate run` may start it, after its owner-first checks.
shared=''; [[ $target == claude:personal2 ]] && shared=1
[[ -z $shared || ${DELEGATE_SHARED_OK:-} == 1 ]] || {
  echo "refusing $target: a shared account is started only by \`delegate run\`, which checks its owner's headroom" >&2; exit 2; }
[[ $target != *:personal2 || -z ${DELEGATE_WRITE:-} ]] || {
  echo "refusing $target: another person's account runs read-only" >&2; exit 2; }
out=${3:-$(mktemp "${TMPDIR:-/tmp}/delegate-${tool}-${account}-XXXXXX.md")}
err="$out.err"
mkdir -p "$(dirname "$out")"
[[ ! -L $out && ! -L $err ]] || { echo "refusing symlink out-file" >&2; exit 2; }
rm -f "$out" "$err"

prompt=$(<"$prompt_file")
[[ $prompt == *[![:space:]]* ]] || { echo "empty prompt" >&2; exit 2; }
((${#prompt} < 100000)) || { echo "prompt too large; reference file paths instead" >&2; exit 2; }

model=${DELEGATE_MODEL:-} effort=${DELEGATE_EFFORT:-} write=${DELEGATE_WRITE:-}
[[ -z $shared ]] || model=''  # a shared account always runs its default model
[[ -z $shared || ! $effort =~ ^(high|xhigh|max)$ ]] || effort=medium  # and no more than medium effort
[[ -z $effort || $effort =~ ^(low|medium|high|xhigh|max)$ ]] || { echo "bad DELEGATE_EFFORT: $effort" >&2; exit 2; }
unsupported() { echo "unsupported: $target ($1)" >&2; exit 2; }
# The install itself is broken (not this account): delegate-cli must not move to another account or hold this one.
install_fault() { echo "FAIL $target: local install fault: $1" >&2; exit 2; }
need_dir() { [[ -d $1 ]] || unsupported "$1 missing; log in there first"; }

# Defaults per target (see references/models.md for what each account can use).
case $kind:$account in
# These lists are fallbacks: models.py picks the newest models each account lists (Claude: aliases that track releases).
  agy-claude:*) dmodels="claude-opus-5-5 claude-sonnet-5-5" deffort=medium; dtimeout=3000 ;;  # agy's Claude/GPT pools
  agy:*)       dmodels="gemini-4-neon gemini-4-hydrogen" deffort=medium; dtimeout=3000 ;;  # both draw on the Gemini pools
  codex:work)  dmodels="gpt-6.2-astra gpt-5.6-luna" deffort=medium ;;  # org-billed: --effort high for audits
  codex:*)     dmodels="gpt-6-luna"               deffort=medium ;;  # personal quota is scarce
  claude:work) dmodels="haiku"                    deffort=high ;;
  claude:personal2) dmodels="sonnet"              deffort=medium; dtimeout=900 ;;  # shared: short and capped
  claude:*)    dmodels="sonnet opus"              deffort=medium ;;  # opus: a panel's second Claude slot (DELEGATE_RUNG)
  *)           unsupported "unknown tool" ;;
esac
timeout_s=${DELEGATE_TIMEOUT:-${dtimeout:-1800}}
[[ $timeout_s =~ ^[1-9][0-9]*$ ]] || { echo "bad DELEGATE_TIMEOUT: $timeout_s (whole seconds, at least 1)" >&2; exit 2; }
kill_grace=${DELEGATE_KILL_GRACE:-30}
[[ $kill_grace =~ ^[1-9][0-9]*$ ]] || kill_grace=30  # not whole seconds: the default
max_usd=''
if [[ -n $shared || $target == claude:work ]]; then
  # The cap can only go down: at most $1 on another person's account, $3 on the org's.
  [[ -n $shared ]] && cap=1 || cap=3
  [[ -z $shared ]] || ((timeout_s <= ${dtimeout})) || timeout_s=$dtimeout
  max_usd=$cap usd=${DELEGATE_MAX_USD:-$cap}
  [[ $usd =~ ^[0-9]*\.?[0-9]+$ ]] && awk -v v="$usd" -v c="$cap" 'BEGIN { exit !(v > 0 && v <= c) }' && max_usd=$usd
fi

# Nothing of the caller's session reaches the child (budget.py STRIP is the same list): Claude Code's messaging socket
# and token, session ids, account and backend; Anthropic, OpenAI/Codex and agy credentials and session markers, which
# would switch the account a CLI bills; the SSH agent and GitHub tokens. gh gets an empty config, so no stored login
# either (nor git's gh credential helper): children never push or comment. The claude branch sets what its own
# account needs.
vertex_project=${ANTHROPIC_VERTEX_PROJECT_ID:-} vertex_region=${CLOUD_ML_REGION:-} vertex_adc=${GOOGLE_APPLICATION_CREDENTIALS:-}
while IFS= read -r v; do unset "$v"; done < <(compgen -e | grep -E '^(CLAUDE|ANTHROPIC_|ANTIGRAVITY_|AGY_|OPENAI_|CODEX_|CLOUD_ML_REGION$|GOOGLE_APPLICATION_CREDENTIALS$|GOOGLE_CLOUD_PROJECT$|GOOGLE_CLOUD_QUOTA_PROJECT$|GEMINI_API_KEY$|GOOGLE_API_KEY$|SSH_AUTH_SOCK$|GH_TOKEN$|GITHUB_TOKEN$|GH_ENTERPRISE_TOKEN$|GITHUB_ENTERPRISE_TOKEN$|GITHUB_PERSONAL_ACCESS_TOKEN$|GITLAB_TOKEN$|GL_TOKEN$)' || true)
nogh=$HOME/.cache/delegate/no-gh
mkdir -p "$nogh" && chmod 700 "$nogh"
export GH_CONFIG_DIR=$nogh GIT_TERMINAL_PROMPT=0
# Agents commit and tag unsigned: no one is there to touch a signing key.
export GIT_CONFIG_PARAMETERS="'commit.gpgsign=false' 'tag.gpgsign=false'"
here=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null && pwd)
[[ -x $here/nodelegate/delegate ]] || install_fault "$here/nodelegate/delegate missing or not executable"
export DELEGATE_DEPTH=1 PATH=$here/nodelegate:$PATH
unset DELEGATE_SHARED_OK
# A CLI that is not installed is not a failed run of it: say so (delegate-cli then tries another target, and the
# account is not held as logged out).
command -v "$tool" >/dev/null || { echo "FAIL $target: $tool is not installed (not on PATH)" >&2; exit 127; }
if [[ -z $model && -z $shared && $tool != claude ]]; then
  # The newest models the account lists, then the static list; models refused this week left out (models.py).
  # shellcheck disable=SC2086  # the static list is space-separated words
  found=$(python3 -I "$here/models.py" "$target" $dmodels 2>/dev/null) || found=''
  [[ -z $found ]] || dmodels=$found
fi
if [[ -n $model ]]; then models=("$model"); else read -ra models <<<"$dmodels"; effort=${effort:-${deffort:-}}; fi
# A panel's repeat of a family (DELEGATE_RUNG=n, set by `delegate run`) starts at the list's n-th model, so two slots
# on one account still give two models' views; the others follow as fallbacks.
rung=${DELEGATE_RUNG:-0}
if [[ -z $model && $rung =~ ^[1-9][0-9]*$ && ${#models[@]} -gt 1 ]]; then
  i=$((rung % ${#models[@]}))
  models=("${models[$i]}" "${models[@]:0:$i}" "${models[@]:$((i + 1))}")
fi
# Models whose own limit (a pool for one model only) is tight (DELEGATE_AVOID_MODELS, from `delegate run`) go last.
if [[ -z $model && -n ${DELEGATE_AVOID_MODELS:-} && ${#models[@]} -gt 1 ]]; then
  front=() back=()
  for m in "${models[@]}"; do
    hit='' lm=$(tr '[:upper:]' '[:lower:]' <<<"$m")
    while IFS= read -r a; do  # one name per line; exact, or a family prefix
      [[ -n $a && ( $lm == "$a" || $lm == "$a"-* ) ]] && hit=1
    done < <(tr '[:upper:]' '[:lower:]' <<<"$DELEGATE_AVOID_MODELS")
    if [[ -n $hit ]]; then back+=("$m"); else front+=("$m"); fi
  done
  models=(${front[@]+"${front[@]}"} ${back[@]+"${back[@]}"})
fi
exec 3>&2 # the trap can fire while the tool's own stderr redirect is still active
trap 'trap - ERR; echo "FAIL $target: ...$({ tail -c 300 "$err"; head -c 300 "$out"; } 2>/dev/null | tr -s "[:space:]" " ")" >&3 || true; rm -f "$out"' ERR

# The tool runs in the background so a TERM (the supervisor stopping) can be passed on: `timeout` puts the tool in a
# process group of its own, which a TERM to this script's group would miss.
tpid=''
trap '{ [[ -z $tpid ]] || { kill -TERM "$tpid" 2>/dev/null; wait "$tpid"; }; } || true; exit 143' TERM HUP
run() {
  local t0=$SECONDS rc=0
  timeout -k "$kill_grace" "$timeout_s" "$@" & tpid=$!
  wait "$tpid" || rc=$?; tpid=''
  # `timeout` exits 124, or 137 when it had to KILL a tool that ignored its TERM: both are a timeout.
  ((rc != 137 || SECONDS - t0 < timeout_s)) || rc=124
  return "$rc"
}

launch() {
local model=$1 cprompt=''  # each try starts from the task's own prompt
rm -f "$out" "$err"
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
      personal2) dir=$HOME/.gemini-per2; export DBUS_SESSION_BUS_ADDRESS=unix:path=/dev/null ;;
      *) unsupported "no agy $account login configured" ;;
    esac
    need_dir "$dir"
    # Never a browser: a logged-out agy opens a sign-in page on every run (see nobrowser/xdg-open).
    nobrowser=$here/nobrowser
    [[ -x $nobrowser/xdg-open && -x $nobrowser/open ]] || install_fault "$nobrowser shims missing or not executable"
    # Empty, not unset: an unset WAYLAND_DISPLAY makes libwayland fall back to wayland-0 (GNOME's live display).
    unset DISPLAY
    export WAYLAND_DISPLAY='' BROWSER=$nobrowser/xdg-open PATH=$nobrowser:$PATH
    run agy --prompt="$prompt" --gemini_dir="$dir" "${opts[@]}" >"$out" 2>"$err" ;;
  codex)
    # No connectors, plugins, browser, memory or analytics (web search stays on).
    opts=(--ephemeral --skip-git-repo-check -c analytics.enabled=false -c feedback.enabled=false)
    for f in apps plugins browser_use computer_use memories; do opts+=(--disable "$f"); done
    # Writes stay inside the working directory (Codex's own sandbox); read-only otherwise.
    [[ -n $write ]] && opts+=(--sandbox=workspace-write) || opts+=(--sandbox=read-only)
    [[ -n $model ]] && opts+=(-m "$model")
    [[ -n $effort ]] && opts+=(-c "model_reasoning_effort=\"$effort\"")
    case $account in
      work)      dir=$HOME/.codex ;;
      personal)  dir=$HOME/.codex-personal ;;
      personal2) dir=$HOME/.codex-personal2 ;;
      *) unsupported "unknown account" ;;
    esac
    need_dir "$dir"
    # Its write sandbox puts empty .git, .codex and the like in $TMPDIR and leaves them when killed: not a shared one.
    local ctmp=${TMPDIR:-/tmp}
    [[ -z $write ]] || { ctmp=$out.tmp; mkdir -p "$ctmp"; }
    TMPDIR=$ctmp CODEX_HOME=$dir run codex exec "${opts[@]}" -o "$out" -- "$prompt" </dev/null >/dev/null 2>"$err" ;;
  claude)
    # No MCP servers/connectors, user skills, memory writes or telemetry (web tools stay on).
    opts=(--no-session-persistence --strict-mcp-config --disable-slash-commands)
    if [[ -n $write ]]; then opts+=(--dangerously-skip-permissions)
    else  # read-only: Glob and Grep can come back empty, so rgs (ripgrep without its program-running flags) and ls too
      opts+=(--tools "Read,Grep,Glob,Bash,WebFetch,WebSearch" --permission-mode dontAsk
             --allowedTools "Read Grep Glob WebFetch WebSearch Bash($here/rgs:*) Bash(ls:*)")
      cprompt="To list and search files, use \`$here/rgs\` (ripgrep: \`rgs --files\`, \`rgs -n PATTERN\`) and \`ls\` through Bash; the Glob and Grep tools can return nothing here. The shell also runs some read-only commands such as git show; anything else is denied. Nobody can answer a question or grant permission: do not ask, do what you can and say what you could not check.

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
    run claude -p "${opts[@]}" -- "${cprompt:-$prompt}" </dev/null >"$out" 2>"$err" ;;
esac || { rc=$?; echo "delegate: $tool ${model:-default} exited $rc" >>"$err"; [[ $rc != 124 ]] || timedout=1; return 1; }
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
for m in "${models[@]}"; do
  if launch "$m"; then ok=1; break; fi
  [[ -z $loggedout && -z $timedout ]] || break
  if [[ $tool == codex && -n $m && -z $model ]] && grep '^ERROR:' "$err" 2>/dev/null | tail -n 1 | grep -qE "$denied_re"; then
    python3 -I "$here/models.py" --record "$target" "$m" denied 2>/dev/null || true
  fi
done
[[ -z $ok || -n $model || -n $shared || $tool == claude ]] ||
  python3 -I "$here/models.py" --record "$target" "${m:-}" ok 2>/dev/null || true
if [[ -z $ok ]]; then
  # A sign-in failure, judged only from the CLI's own error line (never the transcript or an echoed prompt), ends with
  # delegate's own marker: `delegate run` then keeps the target out of picks for a while.
  auth_re="\b(401|403|unauthori[sz]ed|unauthenticated|invalid_api_key|incorrect api key|invalid_grant|not logged in|authentication required|reauthenticat[a-z]*)\b"
  # Only when the CLI itself exited non-zero (not a timeout or a signal), and only its final error: for codex the last
  # stderr line before delegate's own "exited" line, for Claude the first line of its reply.
  own_error='' tail2=$(grep -v '^[[:space:]]*$' "$err" 2>/dev/null | tail -n 2 || true)
  cli_rc=$(sed -n 's/^delegate: .* exited \([0-9]*\)$/\1/p' <<<"$tail2" | tail -n 1)
  if [[ -n $cli_rc && $cli_rc != 0 && $cli_rc != 124 && $cli_rc -lt 128 ]]; then
    case $tool in
      codex)  own_error=$(head -n 1 <<<"$tail2" | grep '^ERROR:' || true) ;;
      claude) own_error=$(head -n 1 "$out" 2>/dev/null | grep -E '^API Error' | head -c 300 || true) ;;
    esac
  fi
  if [[ -n $loggedout ]] || grep -qiE "$auth_re" <<<"$own_error"; then
    trap - ERR
    rm -f "$out"  # <out-file>.err stays, as for any failure
    echo "signin failed: $target (${own_error:-login prompt})" | head -c 300 >&2
    echo >&2
    exit 3
  fi
  false
fi
rm -f "$err"
echo "delegate-model: ${m:-default}"
echo "$out $(wc -c <"$out")B"
