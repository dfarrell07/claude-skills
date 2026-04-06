---
name: work-summary
description: Show recent work: git commits and GitHub activity (PRs, issues)
version: 1.0.0
argument-hint: "[days]"
user-invocable: true
allowed-tools: Bash, Read, Write
---

# Work Summary

Generate **3-7 key bullet points** in copy/paste-ready format for 1:1 docs.

```bash
/work-summary           # Last 7 days (default)
/work-summary 14        # Last 14 days
```

**Arguments:** $ARGUMENTS

---

```bash
SCRIPT_DIR="$(dirname "${BASH_SOURCE[0]}")"

# Parse days argument (default: 7)
DAYS="$ARGUMENTS"
[[ -z "$DAYS" || ! "$DAYS" =~ ^[0-9]+$ ]] && DAYS=7

# Collect raw data
bash "$SCRIPT_DIR/scripts/work-summary.sh" "$DAYS" > /tmp/work-summary-data.json

# Group by topics and extract metadata
bash "$SCRIPT_DIR/scripts/prepare-analysis.sh"

echo "Data collected and analyzed for last $DAYS days"
```

---

Read `/tmp/work-summary-topics.json` and create a 1:1 summary with **3-7 key bullet points**.

**Your task:**
1. Select the 3-7 most important topics from the grouped data
2. For each topic, write a bullet in this format:
   - Main point (one clear sentence, include extracted metadata like version numbers or CVE IDs)
   - Details (1-3 indented lines with context - why it matters, what's happening, any issues)
   - Links (indented URLs from the topic's PRs)
3. Use conversational tone (you're telling your manager)
4. Be honest about blockers/issues (e.g., "needs attention", "waiting on QE")

**Output format:**
```
Main bullet point
  Detail line with context
  Another detail if relevant
  https://github.com/org/repo/pull/123
  https://github.com/org/repo/pull/456

Next main bullet point
  Detail line
  https://github.com/org/repo/pull/789
```

**CRITICAL:** Use the Write tool to create `/tmp/work-summary-output.txt` with the formatted bullets. Do NOT output text directly.

---

```bash
cat /tmp/work-summary-output.txt
```
