# Accounts and data groups

The rules delegate enforces in code; [SKILL.md](../SKILL.md) keeps the summary.

## Another person's accounts

- **Another person's accounts** (`*:personal2`) exist only on personal machines: laptop-setup records the machine's
  `profile` in `~/.local/share/laptop-setup/machine.json`, and anything but `personal` counts as a work machine, where
  `budget` hides them and `run` refuses them. Both follow the owner-first rule below; `agy:personal2` runs only when
  named with `--target`. Their owner has given standing consent for agents to use them within these caps: don't ask.
  They take only content confirmed yours: a `personal_owners` repository that is not a fork of anyone else's, a
  session started with `AGENT_DATA_GROUP=personal` (except in a repository nobody owns), or `--group personal`
  outside any repository with remotes, for a prompt that names no repository's files (for those, run from inside
  that repository so its remotes decide). In any other repository (an upstream project, a work one whose org isn't in
  `work_orgs`), personal runs use your own accounts only. Never set `AGENT_DATA_GROUP` yourself: only whoever started
  the session sets it.
- **The shared account** (`claude:personal2`) is read and used only when a run is about to start, only while its 5h
  window is at most 20% used, and only within a weekly share that grows from 25% to 75% through the week, so its
  owner always keeps room. Its runs are Sonnet at low effort (ignoring `--effort`, `DELEGATE_EFFORT` and
  `DELEGATE_MODEL`), at most 15 minutes and $1. Each of another person's accounts runs read-only (never `--write`),
  one run at a time, re-read just before it starts. Any failed read blocks it.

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
