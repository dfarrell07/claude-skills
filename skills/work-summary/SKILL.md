---
name: work-summary
description: Show recent work: git commits and GitHub activity (PRs, issues)
version: 1.0.0
argument-hint: "[days]"
user-invocable: true
allowed-tools: Bash, Read
---

# Work Summary

```bash
/work-summary           # Last 7 days (default)
/work-summary 14        # Last 14 days
```

**Arguments:** $ARGUMENTS

---

## Step 0: Collect Work Data

```bash
SCRIPT_DIR="$(dirname "${BASH_SOURCE[0]}")"

# Parse days argument (default: 7)
DAYS="$ARGUMENTS"
[[ -z "$DAYS" || ! "$DAYS" =~ ^[0-9]+$ ]] && DAYS=7

# Run collection script, save JSON for Step 1
JSON_OUTPUT=$(bash "$SCRIPT_DIR/scripts/work-summary.sh" "$DAYS")
echo "$JSON_OUTPUT" > /tmp/work-summary-data.json
cat /tmp/work-summary-data.json
```

---

## Step 1: Format Report from JSON

**IMPORTANT: This is a data formatting task. Output the markdown template below filled with data from `/tmp/work-summary-data.json`. Do NOT summarize. Do NOT write prose. Output the COMPLETE markdown with EVERY item listed.**

Read `/tmp/work-summary-data.json` and output this markdown structure:

```markdown
# Work Summary: Last {metadata.days} Days ({metadata.since_date} to {metadata.to_date})

## Executive Summary

### Key Accomplishments

{For each theme in merged/closed items, write ONE bullet:}
- **Theme Name**: Brief description ([repo#num](url), [repo#num](url), ...)

### In Progress

{For EACH open PR/issue, write ONE bullet:}
- Brief description ([repo#num](url))

### Activity Stats

- {count PRs} PRs ({count merged} merged, {count open} open) | {count issues} issues | {count commits} commits across {repos_with_commits} repos
- Period: {since_date} to {to_date}

---

## Detailed Work Log

### GitHub Activity

#### Pull Requests ({count} total)

{For EVERY PR in github.prs:}
- [{repo}#{number}]({url}) {title} ({state})

#### Issues ({count} total)

{If github.issues is empty:}
No issues created or updated in this period.
{Else for EVERY issue:}
- [{repo}#{number}]({url}) {title} ({state})

### Git Commits

**Searched {repos_searched} repositories, found commits in {repos_with_commits}**

{For EVERY repo in commits object:}
#### {repo-name}

{For EVERY commit in this repo:}
{hash} {message}
```

Output the above markdown with actual data. List EVERY PR, issue, and commit with links.
