# Usage-limit resets

A limit reset is a gift from the provider: one click refills a limit at once, and an unused one expires. They come up fairly
often, and an expiring one is quota that lapses unless it is used. Delegate cannot see them (no reading or API lists them) and
cannot click one, so they are **declared** and delegate says when each is worth a click and, on another person's account, uses
the extra windows.

## How each kind works (Anthropic, "What is a limit reset?")

| Kind | What a click does | What it does not do |
| --- | --- | --- |
| 5h | Refills the 5h session window at once | Does not touch the weekly limit |
| weekly | Refills the weekly limit at once | The weekly reset day and time stay unchanged |
| full | The app's plain reset, taken to refill the 5h window and the weekly limit both | (confirmed by the account's owner's app) |
| Fable | Gives back weekly usage spent on Fable models; fully refills the 5h window | Other models' usage stays; the weekly total drops |

- A reset is clicked only with "Reset for free" in Settings > Usage on web, desktop or mobile. Claude Code has no command
  for it. It cannot be undone, an unused one expires at the time its offer shows, and it does not raise any limit.
- Fable can spend up to 50% of the weekly limit, and that spend counts toward the weekly total. A Fable reset is
  therefore worth two things: the refunded share of the week, and a fresh 5h window.
- Not verified: whether a click restarts the 5h timer, and the Fable meter's own reset time.

## What they are worth

The binding limit is usually the 5h window, not the week. Measured on an Opus account, a full window spends about 7 to 11%
of the week (`RESET_WINDOW_WEEK`, default 8; the plan figure is 15), so about 12 windows in a week fit under the weekly
limit. That sets each kind's value:

- **5h**: worth one extra window (about 8% of a week), but only the part left to the window's natural reset. Click when the
  window has just run down (`RESET_5H_BELOW`) with hours still to go (`RESET_MIN_GAIN_H`).
- **weekly** (an upper bound: windows are taken back to back from now): worth the week's used share only if the windows
  before the weekly reset or the expiry would spend more than the week holds. When the week resets soon anyway, its
  leftover lapses by itself and a reset adds nothing, and a later week worth more is waited for. Extra weekly resets beyond
  what the windows can spend are marked skip.
- **Fable**: the refund (`RESET_FABLE_CAP` x share spent) plus a window. Click when the Fable share is nearly spent
  (`RESET_FABLE_BELOW`), not when the week resets before a window could spend the refund.
- Any kind: in its last `RESET_LAST_H` hours it is used when a click still adds something (not if the week resets anyway).

## Declaring and reading

```text
delegate resets set TARGET KIND COUNT [EXPIRES]   the count the app shows now (0 removes); the easiest way to keep it right
delegate resets add TARGET KIND EXPIRES [COUNT]   KIND 5h|weekly|fable|full; EXPIRES ISO with its zone (2026-12-16T07:59:00Z)
delegate resets list [--json]
delegate resets used TARGET KIND                  after a click: one fewer (the soonest expiring)
delegate resets remove TARGET [KIND]
delegate resets advice [TARGET] [--fresh] [--click-only] [--json]   click, wait or skip for each, with the reason and gain
```

An entry that expired in the last 14 days is named, not dropped in silence: `delegate budget` says "expired Nh ago, not
counted" with the `delegate resets set` command to re-declare it.

The file is `~/.config/delegate/resets.json` (`$DELEGATE_RESETS_FILE` moves it). Expired entries stop counting. `delegate
budget` prints a `reset` line for each declared reset of an account it reads. Nothing here clicks: a person does, then
runs `delegate resets used`.

## Where the counts come from

No local source lists them: the Claude Code stream's rate-limit event (windows, overage flags), `claude auth status`
and the CLI carry no reset field, and the app's Settings > Usage is the only place. So the counts live in the config
above; after clicking or when the app shows a different number, run `delegate resets set TARGET KIND COUNT`.

`delegate pick` and `delegate advice` fold them in: each banked reset adds about one window of budget
(`reset_extra_pct`, `pace_with_resets`), urgency rises as the nearest expiry nears (another person's account over
`RESET_LAPSE_HOURS`; one's own mild until `RESET_RAMP_DAYS` before it). The first reset that refills the week (weekly or
full) is worth the lesser of the week used and what the 5h windows left before its expiry can spend; the rest are one
window each. A reset worth a click is named with its expiry (`click:` lines, a `click` list in `--json`) for a person to
act on.

## On another person's account

A declared reset that expires within `RESET_LAPSE_HOURS` (default and maximum 36, the owner's agreed lapse term), and is
not in its last 30 minutes, opens a lapse: each 5h window is used down to the owner's margin (`SHARED_LAPSE_KEEP_5H`,
never below 5%) until the expiry. The
reason starts with "shared lapse", so run slots and caps work as they do for a lapsing week. Unlike a week that is about to
reset, nothing lapses on its own: the extra room exists only once the owner clicks. So the lapse opens only while their week
keeps more than `RESET_KEEP_WEEK` percent (default 40, never below 20) counting what its live resets would refill (about
a window each, `reset_extra_pct`; `5h` resets refill no week and count
for nothing here; an empty week never opens), and a model's own week that does not lapse keeps
its caps. Reaching further than 36 hours before an expiry needs the owner's agreement and a change to that range.

## Knobs

`RESET_*` in the [limits table](limits.md).
