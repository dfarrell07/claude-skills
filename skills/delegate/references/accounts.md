# Accounts and data groups

The rules delegate enforces in code; [SKILL.md](../SKILL.md) keeps the summary.

## Another person's accounts

- **Another person's accounts** (`*:personal2`) exist only on personal machines: laptop-setup records the machine's
  `profile` in `~/.local/share/laptop-setup/machine.json`, and anything but `personal` counts as a work machine, where
  `budget` hides them and `run` refuses them. Both follow the owner-first rule below; `agy:personal2` runs only when
  named with `--target`. Their owner has given standing consent for agents to use them within these caps: don't ask.
  They take only work content (the shared account alone) or content confirmed yours: a `personal_owners` repository
  that is not a fork of anyone else's, a
  session started with `AGENT_DATA_GROUP=personal` (except in a repository nobody owns), or `--group personal`
  outside any repository with remotes, for a prompt that names no repository's files (for those, run from inside
  that repository so its remotes decide). In any other repository (an upstream project, a work one whose org isn't in
  `work_orgs`), personal runs use your own accounts only. Never set `AGENT_DATA_GROUP` yourself: only whoever started
  the session sets it.
- **The shared account** (`claude:personal2`) is read and used only when a run is about to start, only while its 5h
  window is at most 20% used, and only within a share of the week: 25% used at the start, rising to 85% five days in
  and staying there, so its owner always keeps the rest. Its runs are Sonnet at medium effort at most (ignoring
  `DELEGATE_MODEL`), at most 15 minutes and $1. Each of another person's accounts runs read-only (never `--write`),
  one run at a time, re-read just before it starts (a reading a run took under 30 seconds earlier is used again, so a
  pick and its run make one request, not two). Any failed read blocks it.
- **Work content** may go to the shared account on a personal machine (the user's standing decision: its owner won't
  use the week up). Never on a work machine, never `agy:personal2`.
- **Spare** (steady use, no rush): for those first five days it is `spare` and is tried first, including for
  a single run of work content, and takes the Claude slot of a panel. `--write` never goes there; a high-effort run
  gives it no priority, though it may fill a slot nothing else can, at its own limits. In the last two days of its week
  (the weekend, when the user may be away) it gets no priority and no larger share. It never surges. `budget` shows its
  last reading (`stale` after two minutes); a pick uses a reading under two minutes old, and a run reads it again before
  using it unless that reading is under 30 seconds old. A work account with room means it is not read just to rank it,
  and a logged-out one is not read again for that. Work that is only assumed to be work
  (git or `gh` could not say) never goes there. The `nudge` line needs a delegated run's own reading of this week, with
  room in the week's share and in the 5h window (or that window since rolled over).

## Surge (use it or lose it)

One of the user's own accounts whose week can't be spent before its reset at normal pace surges: its week left is more
than half (`SURGE_AT`) of what its remaining short windows could spend at most (each used down to 5%), and it stays in
surge until that falls below a quarter (`SURGE_EXIT`). The short window is the 5h one, or a 1-day one beside a longer
limit (Codex): a ceiling that refills, so it is not paced. A day limit on its own is the budget and is. One full short
window spends `k` percent of the week: learned per account from consecutive readings (60% of window use and 5% of week
use seen first); an account with no ratio never surges. A surging account shows verdict `surge` and a `SURGE` line in
`budget`, a line in `nudge` and a note on built-in subagent calls, and is picked first (a panel keeps its family order;
the surging account takes its family's slot). A surging personal account also goes ahead of the work accounts for a
single run of work content, except with `--write` or high effort. In a surge it may be used down to 5% of each 5h
window (a 1-day one keeps its normal 10% floor: one run is a large part of it).

Surge and spare only reorder and widen routing of work agents already delegate; nothing is ever generated to spend
quota.

## Groups

**Group.** `--group` picks the accounts the children run on, never your own: a personal-account session in a work
repository keeps working and delegates with `--group work` or `auto`. Work is a floor for where work content goes:
`--group personal` is refused under a machine.json `work_dirs` folder, in a repository with a remote, submodule,
superproject, enclosing repository or GitHub fork parent in `work_orgs` (or a fork gh cannot check), in a repository
git cannot read, and in a session started with `AGENT_DATA_GROUP=work`. `auto`
takes `AGENT_DATA_GROUP` and that repository signal (personal only when every remote is a `personal_owners` GitHub
repo that gh confirms is not a fork of anyone else's), refuses when they disagree, else uses the machine's profile
(none: work) without other people's accounts, since nothing said the content is yours to share. It sees only the
current directory's repository (and a work folder holding it, its worktree's repository or a local-path remote):
from above a work folder (`~/src`), or for a prompt naming work files elsewhere, use `--group work`.
