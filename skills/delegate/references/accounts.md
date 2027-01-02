# Accounts

The rules delegate enforces in code; [SKILL.md](../SKILL.md) keeps the summary.

**One data rule, no other routing.** Any account whose home exists on this machine may serve a run, and every token
pool is treated the same: spent evenly down against its own reset (the line is `x` of the quota used by fraction `x` of
the window, whatever the window), so all of them burn down together. The rule is the run's content class, `--content`
(or `DELEGATE_CONTENT`; `b.content_ok` in budget.py):

| content | meaning | runs on |
| --- | --- | --- |
| `open` (default) | nearly all work: open source and public | any account here |
| `personal` | personal or health data | never a work account (`claude:work`, `codex:work`) |
| `internal` | non-public work data (Red Hat or customer) | only a work account |

It is enforced before anything else, with no fallback. A named `--target` that breaks it exits 4 and nothing starts; a
run that names none and finds no allowed account with room exits 3 (`delegate pick --content` answers `skip`). `--spill`
draws from the same allowed set. An unknown class exits 2, so a typo never reads as `open`.
Delegate cannot see what a prompt holds: marking the run is the only guard. `--group` is accepted and ignored,
`delegate group` prints `personal`, and the machine profile no longer gates accounts. What stays besides is the
protection of other people's accounts and of the caller's own scarce week, below.

## Grok (`grok:personal`)

xAI's Grok Build CLI (`grok`, installed and configured by laptop-setup), with its own home `~/.grok-personal`, never
`~/.grok`. An account of your own: `--content open` or `personal`, never `internal`. Log in once, in your own terminal:
`GROK_HOME=~/.grok-personal grok login` (`--device-auth` without a browser). Then check `/privacy` there says coding-data
sharing is off.

- Without that home there is no row and nothing changes. With it but no `auth.json`, it shows "logged out" with the login
  command, and no grok process is started for the reading.
- Models: `grok-4.6` (top and balanced), `grok-4.5` (cheap); effort medium.
- Allowance: no command prints it. The reading asks `grok agent stdio` for billing (the login stays with grok). If grok
  reports none, the row says so, unknown is never shown as room, and only a named `--target grok:personal` runs.
  A billing period with no percentage is read as unused, as grok's own `/usage` does.
- Every run is boxed as agy's is (bubblewrap or Seatbelt). It takes no `--write`, `--confine`, `--web off` or `--guard`
  run. `pick` and `advice` leave it out:
  `agent-start` starts no grok session. API keys (`XAI_*`) are stripped: a run never bills the API.

## Another person's accounts

- **Another person's accounts** (`*:personal2`) are used wherever their home exists (`~/.claude-per2`,
  `~/.codex-personal2`, agy's personal2 login). A home that is missing is hidden, unless machine.json lists its tool in
  `personal2_accounts` (laptop-setup writes it): then `budget` shows it as "not set up". Their owner has given standing
  consent for agents to use them within these caps: don't ask.
  A scheduled call (`DELEGATE_SCHEDULED=1`) is the exception: it never uses them (see the scheduler notes below).
- **The shared accounts** (`claude:personal2`, `codex:personal2`) are read and used only when a run is about to start.
  Each one's longest window (a week, or the 30 days a Codex plan may have) is paced on the even line, scaled to end at
  90%: a run may start while the window's use is under that line plus 10 points (`SHARED_MARGIN`; at least 25%, at
  most 90%). Its 5h window must be at most 20% used, or 60% while every week is on the even line (`spare`), so no
  run starts on a nearly whole window. Its runs are Sonnet (Codex: the balanced model) at medium effort at most
  (ignoring `DELEGATE_MODEL`), at most 15 minutes. No run starts subagents. Claude also gets at most $1
  and one model try (Codex has no spend cap). Each of another person's accounts runs read-only (never
  `--write`), one run at a time, re-read just before it starts (a reading a run took under 30 seconds earlier is
  used again, so a pick and its run make one request, not two). Any failed read blocks it. Usage on a shared account cannot be
  attributed, so these rules use totals and fixed numbers. Rejected: a polling watchdog (each poll is a request on the owner's
  account; the money and time caps bound a run instead) and a reserve projected from the owner's observed rate.
- **Their target pace** (the tick in `tk` and the widgets) is the same line: 90% times the part of the window gone,
  and from the start of the lapse below a straight climb to 100% at the reset. Your own accounts' target stays an even
spend of the whole window. "Will lapse" means even full 5h windows can no longer use it through delegate, its owner
still can; only then does the tick rise above that line. An open declared reset lifts the line, and the account is then
paced as your own. A run is only a chance to spend: nothing here makes work for an account that has none.
- **A week that lapses**: from 36 hours before the shared account's week resets, what is left is lost whoever it belongs
  to, so the caps below stop. Any run of an eligible class (open or personal) may use each 5h window down to 5% left
  (the owner's own use counts too), the owner-active test no longer applies, the account is picked first (`spare`, reason `shared lapse`),
  and a run may use its kind's own model tier, uncapped (Sonnet for reviews, Opus for audits), high effort, up to 20 minutes
  (`LAPSE_RUN_MAX`) and $5. A reading within 15 minutes of the reset still takes no run. Still read-only, but up to 3
  runs (`LAPSE_SLOTS`, see [limits.md](limits.md)) may hold the account at once while its
  5h window has room (the slot ladder allows a second at 20% left or more and a third at 35% or more, but each run
  reserves its full timeout, so with the 20 minute cap a second run needs about 48% left and a third about 81%). A run
  is also cut so that it ends before the window reaches the 5% margin: its timeout is the window room above the margin,
  less what the runs already going may still spend (each writes its deadline into its slot file), divided by
  `LAPSE_BURN` (1.6% of the window a minute for Opus) and at most `LAPSE_RUN_MAX` (20) minutes, because a run reserves
  its whole time against the window and a longer cap would leave no room for a second run, and with less than
  `LAPSE_MIN_RUN` (6) minutes of room it is neither picked nor started (`not started: the 5h window has room for N min`). The CLI
  itself stops nothing at the margin, so this timeout is the guard. Outside a lapse it stays one run at a time.
  `delegate run --lapse-only --target claude:personal2 ...` (for a scheduled job) starts only in a lapse and otherwise
  exits 1 with `not started: not in a lapse (...)`; outside it the normal owner-first rules apply. Knobs:
  `SHARED_LAPSE_HOURS`, `SHARED_LAPSE_KEEP_5H`, `LAPSE_SLOTS`, `LAPSE_SLOT_STEP` (`delegate limits list`).
  `--spill` (or `DELEGATE_SPILL=1`, for a waiting loop that should not need new flags) goes with `--target` naming only
  another person's accounts: when a named one will not start the run (busy, not in a lapse, or under `LAPSE_MIN_RUN`
  minutes of room when the run starts), the same call runs on the next of another person's accounts that has room.
  Never the caller's own accounts. If none has room, the original refusal text stands, so a loop that matches it keeps
  waiting. The note `spill: ... using X` and the result's `after` say where it went. Read-only runs only (no `--write`).
- **Spare**: `spare` means tried first, for a single run, and in the Claude slot of a panel: while every week is on the
  even line. `--write` never goes there; a high-effort run gives it no priority, though it may fill a slot nothing else
  can, at its own limits. It never surges. `budget` shows its last reading (`stale` after two minutes); a pick uses a
  reading under two minutes old, and a run reads it again before using it unless that reading is under 30 seconds old.
  A logged-out one is not read again just to rank it. The `nudge` line needs a delegated run's own reading of this
  week, on the even line, with room in the 5h window (or that window since rolled over).

## The anchor reserve (claude:personal)

`claude:personal` is the account the sessions and the scheduler run on, so it must be the last account to run out. Delegate
never starts a run on it with its week at or below `ANCHOR_FLOOR` (30%, a knob; `DELEGATE_ANCHOR` names another of your own personal accounts,
never another person's or an org-billed one),
or with no readable week: its verdict is `reserved`, and a named `--target claude:personal` is refused too (exit 3). A run
that is already going is not cut off, and the floor is checked when a run or a chain's step starts, so the margin covers
what a session spends meanwhile (the reading a step uses may be up to `CACHE_TTL`, 5 minutes, old). An empty or
unreadable week stops a run or step at its start, too. Above the floor it is the last tier: every other allowed account with room
goes first; it never surges, never takes a first-tier slot, and `pick` (the scheduler's) does not read it at all.
A panel takes it once at most, and only for a model family nobody else has. `advice` never asks for work on
it. An exhausted or unreadable anchor changes nothing about what the other accounts can do. `budget` and `advice --json`
show the floor and the room above it. An automatic `run` that finds no other account may read the anchor with one tiny
request; that read is how it learns whether the anchor is reserved. The session's own nudge about its own pool near
its reset is about its own work and is not governed by the floor.

## The shared work budget (claude:work and codex:work)

Both work accounts bill one monthly dollar budget (default $2,000), so they are judged as one pool, not two. The figure
comes from the owner or a scheduled reader (`delegate used work --spent USD --budget USD [--claude USD] [--codex USD]
[--resets DATE] [--source NAME]`; `delegate used codex:work 75` still works and means 75% of the budget). A pool behind
pace holds both accounts together. The dollar split by tool is shown, not capped: it gives neither account its own budget.

| Phase | When | Automatic routing | Model tiers |
| --- | --- | --- | --- |
| 1 | the budget is not spent (no figure counts as not spent) | `codex:work` only | all |
| 2 | spent reaches `switch_at_pct` of the budget | `claude:work` and `codex:work`, freely | lowest only (Haiku, the newest `luna`) |

Phase 1 leaves `claude:work` out of every pick and panel; `--target claude:work` and the data rule (internal content runs
only on a work account) are unchanged, so a script that names it still runs. Phase 2 ends at the month's reset. A run's
model comes from the tier the kind asks for, cut down to the phase's highest allowed tier; `DELEGATE_MODEL` bypasses that.
When the codex model list is unknown the static fallbacks run and the tier limit cannot apply.

The figure is read about daily, so delegate also counts its own runs on either work account that started after it, at
`RUN_COST_USD` ($0.75, about what the figures showed per run) each: `budget` shows "plus N delegated runs since", the pace
and the 100% line use the sum, and the next figure replaces the estimate. A hold used to let one run through per call,
which over hundreds of calls is no hold at all (a pool at 90% of the month with half of it gone took about 600 runs in two
days). Now a held pool takes a run only after a gap: the dollars still left over the time to the reset, at that cost a run
(about three hours with $75 left and two weeks to go). A pick or panel that finds the gap not up skips the account with
"its next run is due in ...", and `run` exits 3 as for any account with no room. A name (`--target codex:work`) is still the
caller's choice and is not spaced; its runs count. A pick holds a lock until its run folder has a
plan, so callers that choose at once see each other's runs; a retry that moves a run to a work account is counted
too. The lock waits 75 s at most (a probe may take 45; best effort: a stuck chooser must not stop every run); the sweep of run folders
after a week bounds how long a stale figure's runs are remembered.

The rule is config, `~/.config/delegate/work-pool.json` (`$HOME` relative; each key optional, a bad key is ignored with a
stderr line and the default stands):

```json
{"budget_usd": 2000, "switch_at_pct": 100,
 "phases": {"1": {"accounts": ["codex:work"], "tiers": {}},
            "2": {"accounts": ["codex:work", "claude:work"],
                  "tiers": {"codex:work": ["cheap"], "claude:work": ["cheap"]}}}}
```

`tiers` lists the model tiers (`cheap`, `balanced`, `top`) an account may use in that phase: the highest one listed is the
ceiling, and none listed means no limit. `budget_usd` converts a percent into dollars; a dollar figure carries its own budget.

## Surge (use it or lose it)

One of the user's own accounts whose week can't be spent before its reset at normal pace surges: its week left is more
than half (`SURGE_AT`) of what its remaining short windows could spend at most (each used down to 5%), and it stays in
surge until that falls below a quarter (`SURGE_EXIT`). The short window is the 5h one, or a 1-day one beside a longer
limit (Codex): a ceiling that refills, so it is not paced. A day limit on its own is the budget and is. One full short
window spends `k` percent of the week: learned per account from consecutive readings (60% of window use and 5% of week
use seen first); an account with no ratio never surges. A surging account shows verdict `surge` and a `SURGE` line in
`budget`, a line in `nudge` and a note on built-in subagent calls, and is picked first (a panel keeps its family order;
the surging account takes its family's slot). In a surge it may be used down to 5% of each 5h
window (a 1-day one keeps its normal 10% floor: one run is a large part of it).

A scheduler that starts sessions itself (agent-start holds no slot file) passes what it has running: `--in-flight TARGET=N`
makes `runs_now` net of N, and `delegate lease acquire TARGET --ttl MIN` takes a slot hold that `run`, advice and the lapse
loop count until `lease release` or the ttl. A lease checks only that a slot is free, not the account's room, so pick first,
and count a session once: leased or passed in `--in-flight`, not both. `--probe-shared` re-reads another person's account
whose reading is older than `SHARED_PROBE_MAX_AGE`, as `run` does, under the owner-first rule. `--family` narrows
to a tool or an agent-start pair, `--own-only` leaves out another person's accounts, and the JSON carries `room_min`
(minutes before the 5h window is down to its margin) and `read_age_s`.

Surge and spare only reorder and widen routing of work agents already delegate; nothing is ever generated to spend
quota.

## JSON for schedulers (`pick`, `advice`)

Schedulers such as delegate-cron read these keys; tests pin them (`Advice` in `tests/test_cli.py`). Keys may be added,
never renamed or dropped.

- `pick --json`, action `run`: `action group kind target pair urgency long_prompts prefer_kind runs_now reason tier
  room_min read_age_s`. Action `skip`: `action group kind reason next_reset`. Both add `click content note
  accounts`. Each of its `accounts` has the `advice` account keys below plus `tier` and `in_flight`, and its
  `runs_now` is net of the sessions in flight.
- `advice --json`: `{now, accounts, resets, anchor, notes}`; each account has `target verdict pace room_min
  pace_with_resets reset_extra_pct clicks pair reason runs_now urgency next_reset long_prompts prefer_kind
  week_days_left read_age_s`. `notes` holds lines for the owner: work accounts held on a figure older than
  `RECORDED_FRESH_H`, with the command that refreshes it (keeping its reset date). The new figure is judged the same way,
  so it lifts the hold only if it is on pace.
- `pick --help`, and `run --help`, print their usage to stderr with exit 2 (so does a bad flag). The usage names
  `usage: delegate pick` (or `run`) and `--content`; a scheduler may match on those words. With `--kind` missing, only
  `pick` prints usage; `run` prints `delegate: --kind is required`.
- `pick` takes no `--target` or `--diverse`; the scheduler passes the account it picked to `agent-start`, or to `run
  --target`, itself. `pick --web off` names only an account that can take `run --web off`.
  A call with `DELEGATE_SCHEDULED=1` (delegate-cron sets it on every call) never reads, picks or starts another
  person's account, as `--own-only` does for `pick`; `run` refuses a named one with exit 1 (`a scheduled run never
  uses one`), and `delegate.sh` refuses it too.
- A scheduler may also read `run`'s stdout (first line the run folder, later a `next: delegate wait DIR` line) and exit
  codes (2 usage, 3 no usable target, 4 content refused, 1 a named account of another person not started); `status DIR`'s
  exit codes for a run folder (0 ok, 1 failed, 124 running); and in that folder `N.md` (the answer, when there is one),
  `N.status` (once the outcome is recorded), `prompt.md` (the stored task text: it begins with the prompt, though repository
  paths may be rewritten into the snapshot and a footer added) and `plan.json`'s `started` and `from`.
