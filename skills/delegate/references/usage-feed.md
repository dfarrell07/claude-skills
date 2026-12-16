# The usage feed: a reader's result file

The shared work budget has no API that delegate can ask. A **reader** (a scheduled job, or an agent session on a work
account that can see the budget) writes what it saw to a file, and delegate records it:

```bash
delegate used work --from RESULT.json [--source NAME]   # NAME defaults to "scout"
```

The reader writes the file; only this command changes the recorded figure. A file it refuses (exit 1) leaves the old
figure and its true age, so a failed or confused read never becomes a number. Without a reader, the owner records the
figure by hand (`delegate used work --spent USD`).

## The file

One JSON object and nothing else (no code fence, no prose):

```json
{"as_of": "2026-12-16T09:30:00Z", "spent_usd": 1234.56, "budget_usd": 2000,
 "claude_usd": 234.56, "codex_usd": 1000.0, "resets": "2027-01-01"}
```

| Key | | Meaning |
| --- | --- | --- |
| `as_of` | required | When the source stated the figures (ISO time with its zone), not when the file was written. |
| `spent_usd` | required | Dollars spent this month by both work accounts together, as a number. |
| `budget_usd` | required | The month's budget in dollars. |
| `claude_usd`, `codex_usd` | optional | The split, left out or `null`; together no more than `spent_usd`. |
| `resets` | optional | The day the budget resets, `YYYY-MM-DD`. Without it: the 1st of the month after `as_of`. |

Other keys are ignored. A reader that could not read the figures writes `{"error": "why"}`.

## What is refused

A file that is not one object of this shape; a missing, negative or non-number amount; a budget of 0; `spent_usd` more
than 10% over `budget_usd` (a little over is real: spend lands after the budget is reached); a split larger than the
total; a key given twice; `as_of` without a zone, more than 5 minutes ahead of the clock, or over 24 hours old; a reading
or a reset day outside the running month. A figure at least as new as the file's is kept (exit 0): an old result file
cannot undo a newer hand entry. A weekly allowance (`--week`) is not touched.
