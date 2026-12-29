#!/bin/bash
# Jira helper script — wraps acli commands with retry logic
set -euo pipefail

run_with_retry() {
  local OUTPUT
  for ATTEMPT in 1 2; do
    # Every caller asks for JSON. We assume acli prints [] for no matches, so no output at all is a failed read.
    if OUTPUT=$("$@" </dev/null) && [[ -n "$OUTPUT" ]]; then
      echo "$OUTPUT"
      return 0
    fi
    if [[ "$ATTEMPT" -eq 1 ]]; then
      echo "Jira query failed, retrying..." >&2
      sleep 2
    fi
  done
  echo "ERROR: Jira command failed after 2 attempts" >&2
  echo "Command: $*" >&2
  return 1
}

cmd_my_issues() {
  run_with_retry acli jira workitem search \
    --jql 'assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC' \
    --json --paginate
}

cmd_search() {
  local jql="$1"
  run_with_retry acli jira workitem search \
    --jql "$jql" \
    --json --limit 25
}

VIEW_FIELDS='summary,status,assignee,reporter,priority,issuetype,description,comment,labels,components,fixVersions,issuelinks,updated,created,resolution,security'

cmd_view() {
  local key="$1"
  local output labels
  # The security label checks need jq; without it they would pass silently.
  if ! command -v jq > /dev/null 2>&1; then
    echo "ERROR: view needs jq to check the issue's security labels" >&2
    return 1
  fi
  output=$(run_with_retry acli jira workitem view "$key" \
    --fields "$VIEW_FIELDS" \
    --json)

  # A reply without a labels array cannot show the issue is clear: treat it as unchecked.
  labels=$(printf '%s\n' "$output" | jq -r '
    if (.fields.labels | type) != "array" then "unknown"
    elif ([.fields.labels[]? | select(test("^CVE-"; "i"))] | length > 0) and .fields.resolution == null then "cve"
    elif ([.fields.labels[]? | select(test("^security"; "i"))] | length > 0) or .fields.security != null then "security"
    else "none" end' 2> /dev/null) || labels=unknown
  case "$labels" in
    cve)
      echo "WARNING: Unresolved CVE — this issue may be under embargo. Do not share details externally." >&2
      ;;
    security)
      echo "WARNING: This issue has security labels or a security level. Data may be restricted — review before sharing." >&2
      ;;
    none)
      ;;
    *)
      echo "WARNING: Could not check this issue's security labels. Treat it as restricted — review before sharing." >&2
      ;;
  esac

  echo "$output"
}

usage() {
  cat <<'EOF'
Usage: jira.sh <command> [args]

Commands:
  my-issues              List open issues assigned to current user
  search <JQL>           Search issues with JQL query
  view <issue-key>       View full issue details
EOF
}

COMMAND="${1:-my-issues}"
shift || true

case "$COMMAND" in
  my-issues)
    cmd_my_issues
    ;;
  search)
    if [[ $# -lt 1 || -z "${1//[[:space:]]/}" ]]; then
      echo "ERROR: search requires a JQL query argument" >&2
      exit 1
    fi
    cmd_search "$1"
    ;;
  view)
    if [[ $# -lt 1 || -z "${1//[[:space:]]/}" ]]; then
      echo "ERROR: view requires an issue key argument" >&2
      exit 1
    fi
    cmd_view "$1"
    ;;
  help|--help|-h)
    usage
    ;;
  *)
    echo "ERROR: Unknown command '$COMMAND'" >&2
    usage >&2
    exit 1
    ;;
esac
