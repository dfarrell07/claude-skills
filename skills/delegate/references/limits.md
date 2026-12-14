# Limits

Every tunable number in delegate (how many runs at once, pacing lines, timeouts, caps, cache lifetimes) is a knob with a
default and an allowed range. Agents and people read and change them the same way:

```text
delegate limits list [--json]      every knob: value, default, range, where the value came from, what it does
delegate limits get NAME           the value in force
delegate limits set NAME VALUE     write it to the file below (refused outside the range)
delegate limits reset NAME         back to the default
```

A value is taken from the first of: the environment (`DELEGATE_LIMIT_<NAME>=value`, for one process tree such as a
scheduled job), the file `~/.config/delegate/limits.json` (`$DELEGATE_LIMITS_FILE` moves it; a JSON object of
`{"NAME": value}`), the default. A value of the wrong type or outside its range is ignored with a line on stderr, and
the next source stands. Knobs are read when a command starts: a change reaches the next run, not one already going. Not
available inside a delegated run (`set` and `reset` refuse there).

The ranges keep what was agreed with the owner of another person's account: the share of each 5h window kept for them
cannot go below 5%, work content cannot take more than 75% of their week, the lapse window cannot exceed 36
hours, and their timeouts and dollar caps can only go down. Within the ranges, change what the work
needs: `LAPSE_SLOTS` for how many runs may hold a lapsing shared account at once, `TIMEOUT_*` and `MAX_USD_*` for one run,
`SHARED_*` and `SURGE_KEEP_5H` for how hard an account is used. Raising a limit spends more of an account's quota, so
check `delegate budget` after a change. `DELEGATE_TIMEOUT`, `DELEGATE_MAX_USD` and `DELEGATE_MODEL` still set one run.

This table is the output of `limits.py markdown`; a test keeps it complete.

| Name | Default | Range | What it limits |
| --- | --- | --- | --- |
| `ADVICE_SURGE_RUNS` | 3 | 1..8 | runs at once `delegate advice` suggests on one of your own accounts that is surging |
| `CACHE_TTL` | 300 | 10..86400 | seconds a usage reading is reused |
| `ERROR_TTL` | 60 | 5..3600 | seconds a failed usage reading is reused before it is retried |
| `FAIL_TTL` | 600 | 10..86400 | seconds before a failed model listing is tried again |
| `FORK_FAIL_TTL` | 600 | 10..86400 | seconds a failed fork-parent lookup is remembered |
| `FORK_TTL` | 2592000 | 60..31536000 | seconds a fork-parent answer is kept |
| `KICK_COOLDOWN` | 900 | 60..7200 | seconds after starting an agy weekly clock before it is kicked again |
| `KILL_GRACE` | 30 | 1..600 | seconds between the TERM and the KILL of a timed-out run |
| `LAPSE_BURN` | 1.6 | 0.1..10.0 | percent of a 5h window one Opus run spends a minute (measured 1.1 to 1.6): sizes a lapse run's timeout |
| `LAPSE_MIN_RUN` | 6 | 1..30 | minutes of 5h window a lapse run needs above the owner's margin to start; less is refused |
| `LAPSE_RUN_MAX` | 20 | 6..30 | longest a lapse run may last, minutes: it reserves all of it, so a long cap blocks a second run |
| `LAPSE_SLOTS` | 3 | 1..8 | runs at once on a shared account whose week lapses |
| `LAPSE_SLOT_STEP` | 15 | 10..90 | percent of the 5h window that must be left, above the owner's margin, for each extra slot |
| `LIST_TIMEOUT` | 10 | 2..120 | seconds a model listing may take |
| `LIST_TTL` | 21600 | 60..604800 | seconds a model list is reused |
| `MAX` | 2 | 1..10 | newest listed models tried per run (each refusal costs up to about 25 s) |
| `MAX_USD_LAPSE` | 5.0 | 0.1..5.0 | dollar cap of one run on another person's account in a lapse |
| `MAX_USD_SHARED` | 1.0 | 0.1..1.0 | dollar cap of one run on another person's account |
| `MAX_USD_WORK` | 3.0 | 0.1..20.0 | dollar cap of one claude:work run (DELEGATE_MAX_USD can only lower it) |
| `METERED_MAX` | 2 | 1..50 | org-billed (metered) runs per call: no quota stops them, so the count does |
| `NUDGE_MAX_AGE` | 21600 | 60..604800 | seconds after which a reading of your own pool says nothing about now |
| `NUDGE_PACE` | 0.8 | 0.1..2.0 | your own pool counts as tight below this pace ratio |
| `OWN_SCARCE_LEFT` | 10 | 0..50 | percent of your own week left at or below which built-in subagents are refused (haiku excepted) |
| `OWN_WORK_LINE` | 1 | 0..1 | 1: work content may use your own accounts only below the rising work share of the week; 0: off |
| `PLAN_BAND` | 5 | 0..50 | points either side of the pacing line that still count as on it |
| `PROBE_TIMEOUT` | 45 | 5..300 | seconds a Claude usage probe may take before the account reads as not answering |
| `RATIO_HALVE_AT` | 300 | 20..100000 | learned usage sums halve past this, so a plan change shows within a few windows |
| `RECORDED_FRESH_H` | 36 | 1..168 | a recorded weekly figure this young, if it shows the week under-used, makes the account ok to spend |
| `RESET_5H_BELOW` | 10 | 5..50 | 5h reset: worth a click when the window has this percent left or less |
| `RESET_FABLE_BELOW` | 10 | 1..50 | Fable reset: worth a click when the Fable share has this percent left or less |
| `RESET_FABLE_CAP` | 50 | 10..100 | percent of a week the Fable share may spend (Anthropic: up to 50%) |
| `RESET_KEEP_WEEK` | 40 | 20..100 | another person's account: a declared reset opens a lapse only above this percent of week left |
| `RESET_LAPSE_HOURS` | 36 | 0..36 | another person's account: a reset expiring within this many hours is a lapse |
| `RESET_LAST_H` | 1.5 | 0.25..12.0 | hours before a reset expires that it is used whatever else holds |
| `RESET_MIN_GAIN_H` | 1.5 | 0.5..5.0 | 5h reset: not worth a click with less than this many hours left in the window |
| `RESET_RAMP_DAYS` | 14 | 2..60 | your own account: a banked reset is mild urgency until this many days before it expires |
| `RESET_WEEKLY_BELOW` | 10 | 1..50 | weekly reset: worth a click when the week has this percent left or less |
| `RESET_WINDOW_WEEK` | 8.0 | 1.0..30.0 | percent of a week one full 5h window spends (measured 7 to 11 on Opus; plan figure 15) |
| `SHARED_5H_MAX_USED` | 20 | 0..95 | percent of a 5h window used above which the owner of a shared account is taken to be working |
| `SHARED_5H_SPARE_USED` | 60 | 0..95 | percent of a 5h window up to which a spare run on a shared account may start |
| `SHARED_FEASIBLE` | 1.25 | 0.5..5.0 | catch-up line: keep what is left within this many times what the working hours can spend |
| `SHARED_LAPSE_HOURS` | 36 | 0..36 | hours before a shared account's week resets in which what is left lapses and may be used |
| `SHARED_LAPSE_KEEP_5H` | 5 | 5..50 | percent of each 5h window kept for the owner of a shared account in a lapse (not below 5) |
| `SHARED_MARGIN` | 10 | 0..50 | points above the pacing line that personal content may still run on a shared account |
| `SHARED_PROBE_MAX_AGE` | 120 | 10..3600 | seconds a shared account's reading is reused, and older ones read as stale |
| `SHARED_RECHECK` | 600 | 10..86400 | seconds a shared account read as unavailable is not read again by automatic picks |
| `SHARED_RUN_REUSE` | 30 | 0..600 | seconds a reading is reused right before a run starts on a shared account |
| `SHARED_WORK_MAX` | 75 | 0..75 | percent of a shared account's week that work content may use at most (not above 75) |
| `SHARED_WORK_IDLE` | 0.5 | 0..1 | codex/agy of another person: line share work may use while personal use is idle (0: off) |
| `SHARED_WORK_REREAD` | 10800 | 60..86400 | seconds an on-track reading keeps work content off a shared account unread |
| `SHORT_HOLD` | 1800 | 60..86400 | seconds a bare 401 or 403 keeps an account out |
| `SPARE_PACE` | 1.2 | 0.5..5.0 | your own pool has spare that would lapse at reset above this pace ratio |
| `SURGE_KEEP_5H` | 5 | 0..50 | percent of each 5h window kept back in a surge (your own accounts) |
| `TIMEOUT_AGY` | 3000 | 60..14400 | seconds before an agy run is killed: high effort takes about 17 minutes |
| `TIMEOUT_DEFAULT` | 1800 | 60..14400 | seconds before an ordinary run is killed (DELEGATE_TIMEOUT sets one run) |
| `TIMEOUT_LAPSE` | 1800 | 60..1800 | seconds before a run on another person's account is killed in a lapse |
| `TIMEOUT_SHARED` | 900 | 60..900 | seconds before a run on another person's account is killed (outside a lapse) |
| `TOTAL_FRONT` | 4.0 | 0.1..50.0 | pacing: how front-loaded the weekly line is (its start rate is 1+a times its end rate) |
| `UNUSABLE_HOLD` | 21600 | 60..172800 | seconds a run-found sign-in failure keeps an account out |
| `WORK_PCT_PER_HOUR` | 1.5 | 0.1..20.0 | percent of the week one working hour can spend (the catch-up line) |
| `WORK_SHARE_RISE` | 3.0 | 0.1..20.0 | pacing: how steeply work content's share of a personal account (any) rises toward the reset |
