# Models and defaults per account

Models are picked at run time, newest first, so delegation follows new releases without edits
(`scripts/models.py`):

- **claude**: aliases, which Claude Code resolves to the newest release: `sonnet` on personal accounts, `haiku` on
  work (the org's Vertex allow-list has nothing else).
- **codex**: the account's own list (`codex debug models`, local, about 0.25 s). The model Codex describes as its "most
  capable" goes first (Codex's own order puts its fast default first; the label moves to each new flagship, whatever
  it is called), then `CODEX_PREFER` tiers, then the provider's order: the two best, then the last model that
  answered, then delegate.sh's static fallbacks.
- **agy-claude**: the Claude models in `agy models`, Opus first, newest version first (`agy_claude_ids`).
- **agy**: `agy models` (one list for every agy account): the measured variants `neon`, `hydrogen`, `carbon`
  (`PREFER`), newest generation first, so a new generation's neon is adopted at once; then variants not measured yet,
  which never displace the measured best (a new cheap tier is not a better default).
- delegate.sh's static list follows, minus models the account no longer lists; its last entry is always tried.
- A model codex refuses ("The 'x' model is not supported ...", matched only in codex's last error lines) is skipped for
  7 days, then tried again, so a new model costs at most one refusal a week and access granted later is picked up.
  agy's errors cannot tell an unknown model from an unsupported effort, so for agy its list decides. Lists are cached 6
  hours, a failed listing 10 minutes, in `~/.cache/delegate/models.json`.
- `delegate budget` names models first listed this week. Compare a new Gemini variant against the default on one real
  task before adding it to `PREFER`; Codex and Claude rank their own.
- A panel slot that repeats a family (`delegate run` sets `DELEGATE_RUNG` to the number of earlier slots in its
  family) starts at the list's next model, wrapping around, so two Gemini slots run neon and hydrogen. A model whose
  own limit (a pool for that model only) reads as on hold or blocked goes last (`DELEGATE_AVOID_MODELS`). The model
  that answered is recorded in the run's status and `runs.jsonl`; `delegate report` counts runs per account and model.
- If listing fails, delegate.sh uses the static lists in its `case $tool:$account` block. `DELEGATE_MODEL` bypasses
  all of this and uses only that model. Shared accounts always get their fixed cheap defaults.

## Defaults by account and task

| Target | Model (2026-12-04) | Effort | Why |
| --- | --- | --- | --- |
| `agy:*` | `gemini-4-neon` (the top tier), then `gemini-4-hydrogen` | medium | plentiful quota; neon gave the best review |
| `agy-claude:personal` | the newest Opus agy lists (`claude-opus-5-5`), then Sonnet | medium | agy's Claude/GPT pools |
| `codex:personal` | `gpt-6-luna` (the account lists only luna models) | medium | free account: a day limit and a week limit |
| `codex:work` | `gpt-6.2-astra` ("most capable"), then `gpt-6.2-sol` | medium | org-billed: high for audits, medium if behind pace |
| `claude:personal` | `sonnet` (Sonnet 5.5); `opus` in a panel's second Claude slot | medium | the orchestrator's pool; Sonnet is cheaper |
| `claude:personal2` | `sonnet` | medium | another person's account: 15 min, $1 at most |
| `claude:work` | `haiku` | high | the only model the org allows; cheap enough for high |

`delegate run --effort low|medium|high|xhigh` sets the effort for every agent in the run (at most medium on a shared account):
`low` for lookups, summaries and "find where X is", the default for reviews and second opinions, `high` for audits,
security reviews and hard debugging. Effort, not a bigger model, is the knob: it costs only on the tasks that need it.
On a trivial prompt high effort changed nothing measurable (codex:work, 2026-10-27).

A failed model falls through to the next candidate; the last error is what `FAIL` prints.

## agy (Antigravity)

- `agy models` lists the ids. Names carry an effort suffix: `gemini-4-neon-{low,medium,high,xhigh}`,
  `gemini-4-hydrogen-{low,medium,high,xhigh}`, `gemini-4-carbon-{low,medium,high}`,
  `claude-opus-5-5-{low,medium,high}`, `claude-sonnet-5-5-{low,medium,high}`, and `gemini-pro-orchestrator*` agents.
- Pass either a suffixed id alone, or the base name plus `--effort` (the default does the latter). A suffixed id plus
  `--effort` errors.
- `claude-*` through agy (the `agy-claude:personal` target) spends agy's Claude/GPT pools, not your Claude
  subscription: it is a panel's Claude slot. It is still the same family as a Claude orchestrator, so its errors
  correlate with yours; panels fill Gemini and GPT slots first for a Claude caller.
- `personal2` keeps its login in `~/.gemini-per2` (the null DBUS address disables the shared keyring); `delegate
  budget` says when either account is logged out.
- Measured 2026-12-02: "reply ok" at low effort took hydrogen 11 s, neon 19 s, carbon 57 s (hydrogen starts the
  weekly clock). On one design review (same prompt, medium), neon gave the most specific findings, including two no
  other reviewer caught (work-group routing could never succeed; Codex/agy callers misidentified as Claude); hydrogen
  was close behind. Earlier (2026-10-27, argon): medium beat high on a real audit, and `gpt-oss-120b` got every claim
  wrong, so never use it for audits. agy may narrate before the `VERDICT` line.
- No flag turns off telemetry. `--mode=plan` blocks edits but answers with a plan instead of the reply (and is
  ignored with `--disable-slash-commands`), so delegate runs agy with edits allowed, in a snapshot.

## codex

- Personal (`~/.codex-personal`, free account) offers `gpt-6-luna`, `gpt-5.6-terra`, `gpt-5.6-luna`. All cheap tier.
- Work (`~/.codex`) lists eleven: Codex puts `gpt-6.2-sol` ("fast, go-to") first and describes `gpt-6.2-astra` as its
  most capable, which delegate runs first (2026-12-04). On 2026-10-27 the project refused all but `gpt-5.6-luna`; on
  2026-12-02 `gpt-6.2-sol` answered, so access changes: models.py retries refused models weekly.
- `codex debug models` with `CODEX_HOME` set prints the full list with supported efforts.
- Efforts: low, medium, high, xhigh, max (some models add ultra, and `minimal` is rejected).

## claude

Routable like any target, except the caller's own account; the shared account only through `delegate run` (see
SKILL.md). Usage is read with a one-word haiku run in stream-json (`rate_limit_event.unifiedWindows`, about $0.0004),
since `claude -p /usage` stopped printing limits in late 2026.

- Personal accounts: any model, e.g. `claude-sonnet-5-5`, `opus`. `personal2` uses `~/.claude-per2`.
- Work runs on Vertex under an org allow-list: `haiku` works at every effort. These all failed:
  `sonnet`, `claude-sonnet-4-5`, `claude-sonnet-4-6`, `claude-sonnet-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`,
  `claude-opus-4`, `claude-opus-4-1`, `claude-opus-5`, `claude-opus-5-5` (policy denial, "not available on your vertex
  deployment", or retired). Opus 4 and Sonnet 4 were retired on 2026-09-14.
- A bad effort value only warns and uses the default, so a typo is silent; the script validates `DELEGATE_EFFORT`.
- The CLI exits 0 on API and quota errors and prints them as the answer; the script turns those into `FAIL`.

## Re-probing

```bash
echo "Reply with exactly: ok" > /tmp/p.md
DELEGATE_MODEL=<model> DELEGATE_EFFORT=low bash scripts/delegate.sh <tool>:<account> /tmp/p.md   # not claude:personal2
```

Work accounts spend real budget, so probe a model once rather than sweeping.
