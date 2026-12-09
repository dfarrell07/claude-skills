# Delegation every agent uses

Status: built in claude-skills, 2026-12-02; laptop-setup integration (PATH command, baseline bullet) follows.
Design reviewed in two rounds and code in one by Claude, GPT and Gemini 4 (neon, hydrogen) reviewers.

## Problem

`delegate` worked in principle but was used far too little:

1. **It was broken for agy.** agy dropped `gemini-4-argon` and `gemini-3.8-flash`; every agy run failed with
   "invalid model selection", so the default personal target never answered, and the weekly-clock kick failed
   silently.
2. **Only Claude knew it existed**, through a skill description. The shared baseline (laptop-setup
   `agent-baseline.md` → every CLAUDE.md, AGENTS.md, GEMINI.md) said nothing, so Codex and agy sessions never
   delegated and Claude sessions rarely thought to.
3. **Calling it was expensive**: `SKILL_DIR`, a prompt file, a hand-picked `tool:account` from a 7-second table, a
   126-line SKILL.md, and a 7-17 minute blocking call that Codex and agy shell tools cannot background.
4. **Claude pools were invisible and forbidden.** `claude -p /usage` stopped reporting limits, and every `claude:*`
   target was refused unless the user named it, which blocked spending spare Claude capacity.
5. **Children could edit the caller's tree and read its git-ignored data** (agy has no read-only mode), and codex and
   agy children inherited the parent Claude session's messaging socket and token, session ids and `CLAUDECODE=1`.

## Facts verified 2026-12-02 (this laptop)

| Target | Owner, data | State | Usage source |
| --- | --- | --- | --- |
| `claude:personal` (`~/.claude`) | user, personal | weekly 22% used, resets Tue 09:00Z; no 5h window open | probe |
| `claude:personal2` (`~/.claude-per2`) | another person's own account | **not logged in here** | probe |
| `claude:work` | user, work (Vertex) | per-token, org allow-list (haiku) | none: `metered` |
| `codex:personal` | user, personal (free) | 30d pool 91% left | app-server `rateLimits/read` |
| `codex:work` | user, work (API key) | org budget | none: `metered` |
| `agy:personal` | user, personal | Gemini 4 neon, hydrogen, carbon answer | `agy /usage` |
| `agy:personal2` | second agy login, personal | logged out | `agy /usage` |

- **Claude probe**: `claude -p . --model haiku --output-format stream-json --verbose --tools "" --system-prompt
  "Reply ok"` emits `rate_limit_event.rate_limit_info.unifiedWindows` (`five_hour`, `seven_day`, per-model
  `seven_day_*`; utilization 0-1, `resetsAt`). $0.0004 a read. With no 5h window open the field is absent.
- **Caller markers**, measured inside each CLI's shell: Claude Code sets `CLAUDECODE=1`, Codex `CODEX_THREAD_ID`,
  agy `ANTIGRAVITY_AGENT`. A CLI started from another's shell inherits the outer marker, so inner ones win.
- Managed Codex sessions run `danger-full-access` and agy sessions skip permissions; `delegate run` and `wait` work
  from inside both, and the detached run survives the tool call returning (tested end to end).

## Design as built

### One command for every agent: `delegate`

`scripts/delegate-cli` (`budget`, `run`, `wait`, `status`, `--help`); laptop-setup puts it on PATH.

- `run --group work|personal` is required: the caller knows whether its data is work; nothing is inferred.
- Without `--target`, it picks the best target in the group: `ok` by pace ratio, then `metered`, then one `hold`;
  the user's own accounts before a shared one; never the caller's own Claude account (that is the Agent tool).
- `--diverse N` takes N families, filling families other than the caller's first (from Claude: gemini, gpt, then
  claude; from Codex or agy, claude first). Too few families: the best own targets repeat, never the shared one.
- `--chain` replaces multi.sh's chain mode; multi.sh is gone.
- `run` detaches (new session) and prints the run directory at once; `wait` blocks up to `--timeout` (300 s) and
  exits 124 while running, so any shell tool timeout is safe; `status` never blocks.
- Children run in a **snapshot**: a standalone repository (no worktree, so it shares no refs, stash, config or hooks
  with the caller; it borrows the caller's objects read-only through `alternates` and has copies of its branches and
  tags) whose files are the caller's tracked and untracked files (a temporary index, `add -A`), not ignored ones, at
  HEAD with the changes unstaged so `git diff` shows them; removed when the run ends, or swept if a run was killed.
  Outside a repository: an empty directory. Cwd-absolute paths in the prompt are rewritten into the snapshot.
  `--in-place` opts out; `--write` needs it; agy is skipped in place without `--write`. Best effort, not a sandbox:
  a child can still read absolute paths elsewhere.
- A footer asks for plain text, `VERDICT:` first and `file:line` evidence, unless the prompt mentions VERDICT.
- **Recursion guard**: `DELEGATE_DEPTH=1` in children, a refusing `delegate` first on their PATH, and a refusal when
  the cwd is under the run root.
- **Child environment**: every `CLAUDE*`, `ANTHROPIC_*`, `ANTIGRAVITY_*` and Codex session variable is removed; the
  claude branch sets its own account (and Vertex settings for `claude:work`).
- Each run appends one line to `~/.cache/delegate/runs.jsonl` (caller CLI, group, mode, targets, seconds, verdict
  present, failure class; never the prompt), so adoption and failure causes can be measured.

### Budget

- One target table in budget.py (group, family, shared). Readings are cached 5 minutes (`--fresh` rereads), so
  `delegate budget` is cheap to run often. `--json` for scripts.
- Claude pools come from the probe. Org-billed work targets are `metered` (routable, no quota to read).
- The caller's own account keeps the orchestrator floors (25% 5h, pace line).

### Models: newest on every account, no stale pins

Static pins went stale twice in a quarter (agy dropped both defaults; work Codex gained a newer model than its pin).
`scripts/models.py` picks at run time: Claude aliases (`sonnet`, `haiku`) that Claude Code resolves to the newest
release; each Codex account's own priority list (`codex debug models`, local, about 0.25 s); for agy, the measured
Gemini variants (neon, hydrogen, carbon) newest generation first, then unmeasured ones, which `delegate budget`
reports for a week so they can be compared before joining the preferred list. A model codex refuses (its last
`ERROR:` line, measured wording) is skipped for a week; delegate.sh's static list follows as fallback. Effort is the
per-task knob (`--effort low` for lookups, `high` for audits), medium by default; a bigger model is not, since the
cheaper default (Sonnet, not Opus) keeps the orchestrator's own pool for the orchestrator. laptop-setup stops seeding
model pins into Codex and agy configs, so interactive sessions also follow each CLI's own newest default.

### Another person's accounts: personal machines only

The `personal2` accounts (`claude:personal2`, `agy:personal2`, codex `personal2`) belong to another person and are used
only on personal machines. The machine type is laptop-setup's existing `profile` (`work` by default), which it renders
into `~/.local/share/laptop-setup/machine.json`; budget.py, delegate-cli and delegate.sh read it and treat anything but
a readable `"personal"` as a work machine. There those targets are hidden from `budget` (never read, so a logged-out
agy home never opens a browser), never picked, refused by `--target`, and refused by delegate.sh run directly.
laptop-setup derives the personal2 homes and launchers from the same `profile`. On a personal machine
`claude:personal2` follows the rules below; `agy:personal2` has no owner-first rule yet (agy reports no usage it could
be judged on), so it runs only when named with `--target` and its weekly clock is never started by `budget`.

### Shared account rules (fail closed)

Usage on a shared account can't be attributed (the API reports totals), so the rules use totals and fixed numbers,
never an estimate of the owner's needs:

- Read only when a run is about to use it (each read is a real request on the owner's account); `budget` shows the
  last reading and its age, or `unread`.
- Start only on a reading under 2 minutes old with the 5h window at most 20% used (absent: none open, owner idle) and
  weekly use within a share that rises from 25% to 85% over the first five days and then holds (2026-12-08): what the
  owner won't use is spent steadily on working days, not in a rush before the reset. During those days the account is
  tried first, work content included.
- A run is read-only, Sonnet at medium effort at most, at most 15 minutes and `--max-budget-usd 1` (the caller's environment
  can lower these, never raise them), one at a time (`flock`, held by the child too). It is re-read just before it
  starts, so a later chain step never runs on an old reading. delegate.sh refuses it unless `delegate run` started it.
- The weekly cap also applies to the owner's Sonnet-only weekly window, since shared runs use Sonnet.
- Any read error, missing weekly window or logged-out state blocks it.
- A session running on the shared account gets both its own floors and the owner rule; the stricter wins.

Rejected after review: a polling watchdog (each poll is a request on the owner's account; the money and time caps
bound a run instead), and a reserve projected from the owner's observed rate (unattributable, and errs against them).

## Not in scope, noted

- Statusline caching of `rate_limits` (free readings of the caller's own account): later, with the Agent Config
  session, since it touches statusline config.
- That person's agreement to the caps is the user's to confirm.
- How much of the shared account's 5h window one capped run moves: measure on the first real runs.
