#!/bin/bash
# Who authored, and who changes, the GitHub Actions workflows in a set of
# repositories: sourced, reproducible evidence of CI ownership.
#
# Usage: workflow-authorship.sh <github-login> <owner/repo>...
#
# Reads the whole history of each .yml/.yaml workflow on the default branch.
# oldest_path_author counts workflows whose oldest recorded author on the current
# path is the person; a rename credits the renamer, so confirm creation before
# claiming it. *_file_changes count file changes, so a commit that touches two
# workflows counts twice. Bots (logins ending in [bot], plus BOTS, a
# space-separated list) and commits with no linked GitHub account are left out of
# the human totals; the unlinked ones are reported.
set -euo pipefail
[[ $# -ge 2 ]] || { echo "usage: $0 <github-login> <owner/repo>..." >&2; exit 2; }
user=$(tr '[:upper:]' '[:lower:]' <<<"$1"); shift
bots=$(tr '[:upper:]' '[:lower:]' <<<"${BOTS:-}")
totals=(0 0 0 0 0)
err=$(mktemp)
trap 'rm -f "$err"' EXIT
for repo in "$@"; do
    if ! paths=$(gh api "repos/$repo/contents/.github/workflows" \
        --jq '.[] | select(.type == "file" and (.name | test("\\.ya?ml$"))) | .path' 2>"$err"); then
        # A repository without .github/workflows answers 404: it has no workflows.
        if grep -q 'HTTP 404' "$err" && gh api "repos/$repo" --silent 2>/dev/null; then
            paths=
        else
            cat "$err" >&2
            echo "error: cannot list workflows in $repo" >&2
            exit 1
        fi
    fi
    files=0 first=0 human=0 mine=0 unlinked=0
    while IFS= read -r path; do
        [[ -n $path ]] || continue
        # Of the authors, newest first: is the oldest the person, and how many are human, the person, unlinked
        counts=$(gh api --paginate -X GET "repos/$repo/commits" -f path="$path" -f per_page=100 \
            --jq '[.[] | .author.login // "?"]' | jq -rs --arg user "$user" --arg bots "$bots" '
            (add // []) | map(ascii_downcase)
            | [(if last == $user then 1 else 0 end),
               (map(select(endswith("[bot]") | not)) - ($bots | split(" ")) - ["?"] | length),
               (map(select(. == $user)) | length),
               (map(select(. == "?")) | length)] | join(" ")')
        read -r is_first humans own missing <<<"$counts"
        files=$((files + 1)) first=$((first + is_first)) human=$((human + humans))
        mine=$((mine + own)) unlinked=$((unlinked + missing))
    done <<<"$paths"
    echo "$repo workflows=$files oldest_path_author=$first human_file_changes=$human user_file_changes=$mine unlinked=$unlinked"
    totals=($((totals[0] + files)) $((totals[1] + first)) $((totals[2] + human)) $((totals[3] + mine)) $((totals[4] + unlinked)))
done
echo "total workflows=${totals[0]} oldest_path_author=${totals[1]} human_file_changes=${totals[2]} user_file_changes=${totals[3]} unlinked=${totals[4]}"
