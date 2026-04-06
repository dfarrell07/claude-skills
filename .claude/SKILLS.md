# AI Helpers Skills

## /work-summary

Show recent work: git commits and GitHub activity (PRs, issues).

Bash scripts group work by topic (releases, security, infrastructure, etc.), then AI selects **3-7 key things** and generates copy/paste-ready bullets for 1:1 docs.

```bash
/work-summary              # Last 7 days (default)
/work-summary 14           # Last 14 days
make work-summary          # Last 7 days, detailed report without AI
make work-summary DAYS=14  # Last 14 days, detailed report without AI
```

**Output Format:**
```
Main bullet (includes versions, CVE IDs, etc.)
  Detail/context line
  Another detail if relevant
  https://github.com/org/repo/pull/123
  https://github.com/org/repo/pull/456
```

**How it works:**
1. `work-summary.sh` - Collects raw GitHub and git data
2. `prepare-analysis.sh` - Groups PRs by topic, extracts metadata (versions, CVEs)
3. AI - Selects 3-7 most important topics, adds context, writes formatted output
4. Output displayed (copy/paste ready)

Auto-discovers repos in `~/go/src`, `~/konflux`, `~/projects`, current directory.
