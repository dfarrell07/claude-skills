# Accounts and data groups

The rules delegate enforces in code; [SKILL.md](../SKILL.md) keeps the summary.

## Another person's accounts

- **Another person's accounts** (`*:personal2`) exist only on personal machines: laptop-setup records the machine's
  `profile` in `~/.local/share/laptop-setup/machine.json`, and anything but `personal` counts as a work machine, where
  `budget` hides them and `run` refuses them. They follow the owner-first rule below, and work content may use
  every one of them under its work line (`agy:personal2` too). A personal2 account whose home is missing here is hidden,
  unless machine.json lists
  its tool in `personal2_accounts` (laptop-setup writes it): then `budget` shows it as "not set up". Their owner has
  given standing consent for agents to use them within these caps: don't ask. They take only work content or content
  confirmed yours: a `personal_owners` repository that is not a fork of anyone else's, a
  session started with `AGENT_DATA_GROUP=personal` (except in a repository nobody owns), or `--group personal` outside
  any repository with remotes, for a prompt that names no repository's files (for those, run from inside that repository
  so its remotes decide). In any other repository (an upstream project, a work one whose org isn't in `work_orgs`),
  personal runs use your own accounts only. Never set `AGENT_DATA_GROUP` yourself: only whoever started the session sets
  it.
- **The shared accounts** (`claude:personal2`, `codex:personal2`) are read and used only when a run is about to start.
  Each one's longest window (a week, or the 30 days a Codex plan may have) is paced on a
  **front-loaded line**: use is spread over the window from the first hour, the rate falling off roughly
  logarithmically as the reset nears (about 28% of the week after day one, 47% after day two, 68% by mid-week, 92%
  after day six, 100% at the reset). Personal content is within that line, scaled to end at 90%, plus 10 points (at
  least 25%, at most 90%). Its 5h window must be at most
  20% used, or 60% while the week is behind the work line (below), so no run starts on a nearly whole window. Its runs
  are Sonnet (Codex: the balanced model) at medium effort at most (ignoring `DELEGATE_MODEL`), at most 15 minutes and $1. Each of another
  person's accounts runs read-only (never `--write`), one run at a time, re-read just before it starts (a reading a run
  took under 30 seconds earlier is used again, so a pick and its run make one request, not two). Any failed read blocks
  it.
- **A week that lapses**: from 36 hours before the shared account's week resets, what is left is lost whoever it belongs
  to, so the caps below stop. Any content may use each 5h window down to 5% left (the owner's own use counts too), the
  owner-active test and the work maximum no longer apply, the account is picked first (`spare`, reason `shared lapse`),
  and a run may use the best model for its kind (Opus for reviews and audits), high effort, up to 20 minutes
  (`LAPSE_RUN_MAX`) and $5. A reading within 15 minutes of the reset still takes no run. Still read-only and only on a
  personal machine, but up to 3 runs (`LAPSE_SLOTS`, see [limits.md](limits.md)) may hold the account at once while its
  5h window has room (the slot ladder allows a second at 20% left or more and a third at 35% or more, but each run
  reserves its full timeout, so with the 20 minute cap a second run needs about 48% left and a third about 81%). A run
  is also cut so that it ends before the window reaches the 5% margin: its timeout is the window room above the margin,
  less what the runs already going may still spend (each writes its deadline into its slot file), divided by
  `LAPSE_BURN` (1.6% of the window a minute for Opus) and at most `LAPSE_RUN_MAX` (20) minutes, because a run reserves
  its whole time against the window and a longer cap would leave no room for a second run, and with less than
  `LAPSE_MIN_RUN` (6) minutes of room it is not started (`not started: the 5h window has room for N min`). The CLI
  itself stops nothing at the margin, so this timeout is the guard. Outside a lapse it stays one run at a time.
  `delegate run --lapse-only --target claude:personal2 ...` (for a scheduled job) starts only in a lapse and otherwise
  exits 1 with `not started: not in a lapse (...)`; outside it the normal owner-first rules apply. Knobs:
  `SHARED_LAPSE_HOURS`, `SHARED_LAPSE_KEEP_5H`, `LAPSE_SLOTS`, `LAPSE_SLOT_STEP` (`delegate limits list`).
  `--spill` (or `DELEGATE_SPILL=1`, for a waiting loop that should not need new flags) goes with `--target` naming only
  another person's accounts: when a named one will not start the run (busy, not in a lapse, or under `LAPSE_MIN_RUN`
  minutes of room when the run starts), the same call runs on the next of another person's accounts that has room, under
  the group's usual rules: personal2 accounts for personal work first, `agy:personal2` for personal content only, work
  content only inside an account's work line. Never the caller's own accounts. If none has room, the original refusal
  text stands, so a loop that matches it keeps waiting. The note `spill: ... using X` and the result's `after` say
  where it went. Read-only runs only (no `--write`).
- **Work content** goes second: personal projects get a shared account first, and work may use what they leave. It may
  start only while every weekly window's use, whoever spent it, is under the **work line**. The line is the work share
  of the front-loaded line: the share is zero at the start and rises roughly exponentially to all of it at the reset.
  A catch-up floor raises it when the working hours left (weekdays 08-18 local) could not otherwise spend what work
  may have (a working hour spends about 1.5% of the week: a spare run takes at most 60% of a 5h window, and a 5h
  window is about 15% of the week). The floor keeps a quarter more than that capacity in hand, so a quiet week opens for work later than it
  could (about 13% on Tuesday, 50% on Thursday for a Monday reset) and still ends near 60%; sooner when a weekend
  falls before its reset. A week within 15 minutes of its reset takes no shared
  run. It never passes 75%: the owner keeps the rest. A week personal use keeps on its line stays above the work line
  and work never touches it. Never on a work machine.
  **Idle personal use** (codex and agy of another person; not Claude, whose pacing is unchanged): when the account is
  used less than `SHARED_WORK_IDLE` (0.5) of the front-loaded line, work content may fill that part of the line from
  the start of the window, so a 30-day Codex window that personal projects leave idle is not shut to work until
  its last days. The line is a fraction of the window, so the same share opens a 30-day window as a week.
- **Spare**: `spare` means tried first, for a single run ahead of the work accounts too, and in the Claude slot of a
  panel: while the week is behind the work line, or, for personal content, behind the front-loaded line. `--write`
  never goes there; a high-effort run gives it no priority, though it may fill a slot nothing else can, at its own
  limits. It never surges. `budget` shows its last reading (`stale` after two minutes) and, when it differs, what
  work content gets; a pick uses a reading under two minutes old, and a run reads it again before using it unless that
  reading is under 30 seconds old. A work pick does not read it again for 3 hours while its last reading says the week
  is on track, and a logged-out one is not read again just to rank it. Work that is only assumed to be work (git or
  `gh` could not say) never goes there. The `nudge` line needs a delegated run's own reading of this week, behind the
  work line, with room in the 5h window (or that window since rolled over).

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

Work content on one of the user's own personal accounts follows the shared account's rule in a simpler form: personal
use goes first, and work may use the week only below the line's work share, which starts at zero and rises roughly
exponentially (`WORK_SHARE_RISE`) to all of it at the reset. Above that line the account is `hold` for work content, and
`delegate pick --group work` goes on to the next. A surging account is exempt (its week lapses unless used hard).
`OWN_WORK_LINE=0` turns the line off.

`delegate pick --group work` ranks another person's account last: it serves personal work first (a personal pick takes it as
usual, and the goal is enough personal elastic work to use all of its budget and banked resets), so work is placed there
only when no earlier tier can start a run; the `tier` field of `--json` says which tier an account was in. Its 5h margin, week
floor and caps apply as always.

A scheduler that starts sessions itself (agent-start holds no slot file) passes what it has running: `--in-flight TARGET=N`
makes `runs_now` net of N, and `delegate lease acquire TARGET --ttl MIN` takes a slot hold that `run`, advice and the lapse
loop count until `lease release` or the ttl. A lease checks only that a slot is free, not the account's room, so pick first,
and count a session once: leased or passed in `--in-flight`, not both. `--probe-shared` re-reads another person's account
whose reading is older than `SHARED_PROBE_MAX_AGE`, as `run` does, under the owner-first rule. `--baseline` is for a
clock-driven run that must happen even when every account is behind its line: it takes the least-bad account that is not
blocked and never goes past another person's hold. `--family` narrows to a tool or an agent-start pair, `--own-only` leaves
out another person's accounts, and the JSON carries `room_min` (minutes before the 5h window is down to its margin) and
`read_age_s`.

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
