# Models and defaults per account

Models are picked at run time, newest first, so delegation follows new releases without edits
(`scripts/models.py`):

- **claude**: aliases, which Claude Code resolves to the newest release (`opus`, `sonnet`, `haiku`).
- **codex**: the account's own list (`codex debug models`, local, about 0.25 s). The model Codex describes as its "most
  capable" goes first (Codex's own order puts its fast default first; the label moves to each new flagship, whatever
  it is called), then the provider's order (with no such label, a `CODEX_PREFER` tier of the newest generation leads
  instead): the two best, then the last model that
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
- `--diverse` takes different families first, which is the second opinion a panel is for. A slot that repeats an
  account (`--diverse 5`) is that account's next *view*: it starts at the tier's older release (`older_models`: the
  account's own list for Codex, agy and agy-claude; for a personal Claude account `CLAUDE_OLDER`, explicit ids probed
  on 2026-12-29: `claude-opus-5-5`, `-4-7`, `-4-6`, `-4-5`, `claude-sonnet-5-5`, `-4-6`), then the tier below (never
  the cheap tier: a weak model is no second opinion), and the models it passed over stay behind as fallbacks.
  A shared or work account repeats its one model. The model that answered is recorded in the run's status and
  `runs.jsonl` and printed by `delegate wait` (`[model]`, or `[model; wanted X]` when the lane fell through to
  another; a panel with a failed lane ends with a `missing:` line); `delegate report` counts runs per account and model.
- If listing fails, delegate.sh uses the static lists in its `case $tool:$account` block. `DELEGATE_MODEL` bypasses
  all of this and uses only that model. A shared account resolves its tier like any other, capped at balanced, and its
  effort stays at medium at most.

## What a run gets: kind, tier, model

`delegate run --kind lookup|review|audit` (required) names a tier and an effort; each target resolves the tier to a model
from its live list. `delegate models` prints the result for this machine (the kind by target matrix, models refused
and each model's first run), so nothing here is a hand-edited table. The mapping (`KINDS` in `scripts/models.py`):

| Kind | Tier | Effort | For |
| --- | --- | --- | --- |
| `lookup` | cheap | low | find or summarize: where X is, what a file does |
| `review` | balanced | medium | a second opinion or a diff review (the usual case) |
| `audit` | top | high | a security review, hard debugging, release gating |

Per tool, a tier is:

- **claude**: `opus` (top), `sonnet` (balanced), `haiku` (cheap): aliases, so a new release is picked up unedited.
- **codex**: top is the provider's flagship (the "most capable" label, see above); balanced the newest `sol`; cheap the
  newest `luna`. A free account (`codex:personal`) never takes top.
- **agy**: `neon` (top), `hydrogen` (balanced), `carbon` (cheap): the newest generation that has the name.
- **agy-claude**: the newest Opus (top), the newest Sonnet (balanced and cheap, until agy lists a Haiku).

A tier a target lacks takes the nearest lower tier's model (else the nearest higher). A model the account refuses falls
through to the tiers below it (an audit that cannot have the top model runs the balanced one, and says which in the run's
status). The shared `claude:personal2` and `codex:personal2` are capped at balanced and medium. A work account behind pace on its
budget runs at medium effort at most, whatever `--effort` says. Otherwise `--effort` overrides the effort (undocumented); the
caller's environment does not.

**claude:work** has a monthly quota (a calendar month): while it lasts, Opus and Sonnet may work (Opus answered
on 2026-12-12; Sonnet was refused on 2026-12-04); once it is used up only Haiku is expected to answer. A refusal of Opus
or Sonnet is remembered until the 1st of next month (local time) when all three hold: the same model, given a fixed
short prompt with no tools (never the task's text), is refused again in the CLI's own words with quota wording; that is
not a rate limit, an overload or a per-minute quota; and Haiku then answers the task. The run falls through to Haiku. Meanwhile
the account takes lookups first, takes reviews only when nothing else has room, and never takes an audit (the run says
so when that leaves no target). The refusal is per machine.

Effort, not a bigger model, is the other knob; on a trivial prompt high effort changed nothing measurable (codex:work,
2026-10-27).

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
- `personal2` keeps its login in `~/.gemini-per2` (the null DBUS address disables the shared keyring; on macOS, where the
  keyring is one Keychain item for every dir, `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` keeps the token in that dir); `delegate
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
- Work runs on Vertex with a monthly quota (see above). Earlier probes found only `haiku` allowed (2026-12-04); on
  2026-12-12 `opus` answered, so the org allow-list is wider than recorded then. The fallback to Haiku is automatic.
- A bad effort value only warns and uses the default, so a typo is silent; the script validates `DELEGATE_EFFORT`, which a bare
  `delegate.sh` call and `delegate run` (from the kind) set.
- The CLI exits 0 on API and quota errors and prints them as the answer; the script turns those into `FAIL`.

## Re-probing

```bash
echo "Reply with exactly: ok" > /tmp/p.md
DELEGATE_MODEL=<model> DELEGATE_EFFORT=low bash scripts/delegate.sh <tool>:<account> /tmp/p.md   # not claude:personal2 or codex:personal2
```

Work accounts spend real budget, so probe a model once rather than sweeping.
