# Claude Skills

Claude Code skills for work summaries, Jira, notes, CVE triage, delegation to
other agent CLIs, and finding other Claude sessions.

## Installation

```text
/plugin marketplace add dfarrell07/claude-skills
/plugin install claude-skills@claude-skills
```

Each skill's `SKILL.md` is the full reference. `make test` runs the linters and
every offline test. `make hooks` installs a commit-msg hook that drops AI
attribution lines (tool `Co-authored-by`, `Assisted-by`, "Generated with")
from commit messages.

Personal data a skill keeps is never committed in plain text: it travels
between computers only as YubiKey ciphertext, through `make private-sync`; see
[private/README.md](private/README.md).

## /work-summary

Draft a ranked, link-selective list of recent work for a 1:1, or a quarterly
accomplishment briefing. Uses whatever is available: Python 3.10+ with Git
2.37+, authenticated `gh` and `acli`, GitHub/Jira connectors, or supplied notes;
missing sources reduce coverage instead of blocking the rest. Read-only; writes
only a private run directory. Local collection scans your home and current
directories; paths given after the day count replace them.

```text
/work-summary
/work-summary 14
/work-summary quarterly
make work-summary [DAYS=14]   # conservative fallback list, no agent analysis
```

## /jira

Query, view and update Jira issues via `acli`. Every update is shown and
confirmed before it is written.

```text
/jira [my-issues]                  # My open issues
/jira search <JQL>                 # First 25 matches
/jira view <issue-key>
/jira update <issue-key> transition <status> | comment <text> | assign <user>
```

`assign` takes an email, an account ID or `@me`, not a display name.

## /notes

Persistent markdown notes by topic in `~/notes-ai/<topic>/`. Saving a note
commits it locally there and never pushes.

```text
/notes <topic> <what to note>
/notes <topic> list | view [N] | search <query>
/notes [list]
```

## /delegate

Hand a self-contained task to agents on other models and accounts (agy/Gemini,
codex/GPT, other Claude accounts), picked from live quota, from any agent:
the `delegate` command works in Claude, Codex and agy sessions. Runs start in
the background in a snapshot of the repository (no git-ignored files, no edits
to your tree) and print a run directory; results stay in files. `--content
personal|internal|open` is the one data rule (personal data never runs on a
work account, internal work data only on one; default open), `--diverse N`
asks N model families at once, and a shared account is used only while its
owner has room.

```text
delegate budget                       # who has room now and when each pool resets
delegate run --content open --kind review --diverse 3 --prompt "Review plans/x.md ..."
delegate wait <run dir>
/delegate [--kind lookup|review|audit] [--content personal|internal|open] [--diverse N | --target T ...] [--chain] <task>    # in Claude Code
```

## /peers

Find and message live Claude Code sessions in any `~/.claude*` profile,
including ones `ListAgents` does not show. Lists each session's `uds:` address
for `SendMessage`.

```text
/peers [session name]
```

## /personal-jira-triage

Audit assigned Jira work against related PRs and current evidence, then
propose minimal updates with adversarial review. It never updates Jira, PRs or
assignments; it writes only a private run directory and stops at a summary and
a first batch of drafts for review.

```text
/personal-jira-triage
/personal-jira-triage PROJECT-123       # Triage only this issue
/personal-jira-triage first batch of 2
```

## /cve-agent

Submariner security agent: discovers, triages, verifies and audits CVE
trackers across active branches. Designed to run under `/loop`, for example
`/loop 1h /cve-agent --auto`. It comments
on, transitions and reassigns Jira issues (approval-gated unless `--auto`),
and commits its reports and caches to `~/notes-ai/cve-agent`.

```text
/cve-agent                # One cycle, interactive
/cve-agent --auto         # Act on safe items unattended
/cve-agent --dry-run      # Full cycle, no Jira changes
/cve-agent --clear-cache  # Delete caches, then exit
```

## /cve-jira-triage

Triage one Submariner CVE tracker with image scans and source checks, or scan
a component. Every Jira change needs explicit approval. Its reference docs
and scripts are shared with `/cve-agent`.

```text
/cve-jira-triage <issue-key>
/cve-jira-triage scan <component> <rhacm-version>
/cve-jira-triage status
```

## /career-advocate

Build an evidence-backed promotion case against a target level document:
collect work with `/work-summary`, research what it misses, draft the packet,
interview for gaps and run a review panel. Its data lives outside the
checkout, in
`${CAREER_ADVOCATE_STORE:-${XDG_DATA_HOME:-$HOME/.local/share}/career-advocate}`.
It syncs between computers with `make private-sync NAME=career-advocate`
([private/README.md](private/README.md)) from your own clone, behind a check
in the skill that one of your YubiKeys is in that clone's `private/recipients`.
If none is, first put your own keys there on your fork's `main` (its "Keys"
section), or keep the store local.

```text
/career-advocate [target level document]
```

Upgrading from the old skill: move any data in
`skills/career-advocate/private/` into the store, then delete that directory
from the checkout.
