---
name: career-advocate
description: "Build an evidence-backed promotion case against a target level's criteria: collect the person's work across their career, find evidence the collectors miss, draft the packet by the level's own sections, keep an interview of open questions, and harden it with an adversarial review panel. Use for promotion packets and career advocacy, not weekly summaries (see work-summary)."
version: 2.0.0
argument-hint: "[target level document]"
user-invocable: true
allowed-tools: Bash, Read, Write, Edit, Agent
---

# Career Advocate

Argue one case: the person already operates at the target level. Every claim
traces to evidence someone else can check. Where the evidence supports more than
the bar, say so; where it doesn't, name the gap and the next step.

**Arguments:** $ARGUMENTS

Shells keep no variables between commands, so each block below sets what it
uses. Replace each `<...>` placeholder with an absolute path; `SKILL_DIR` is
this skill's directory, shown when the skill loads.

## Inputs

- **Target level document:** any ladder, saved as `target-level.md`. The
  criteria are numbered `N. Name: description` items under `##` sections, for
  example Responsibilities and Skills. Normalize the ladder into that shape and
  keep its wording. The packet's sections follow it.
- **The person's identities:** GitHub login, Git emails, Jira user, and older
  community handles (Gerrit, IRC, mailing lists). work-summary collects the
  *authenticated* accounts' work, and credits local commits only to each
  repository's configured `user.email` and emails verified on those accounts; it
  has no option for other author emails. Search older emails directly, for
  example `git log --all --author=<email>` in each root, and cite the commits.
  For anyone else, check each capture's identity against the person, or work
  from evidence they supply.
- **Store:**
  `${CAREER_ADVOCATE_STORE:-${XDG_DATA_HOME:-$HOME/.local/share}/career-advocate}`,
  mode 700,
  a local Git repository with no remote. It holds:
  - `target-level.md`;
  - `periods/<window>/` captures;
  - `research/` with raw findings and their sources;
  - `recorded.md` for the person's own account;
  - `packets/draft.md`;
  - the interview's `questions.json` and `questions.md`;
  - `panels/` for review prompts and findings.

  Commit there small and often. List `periods/*/data.json*` and other bulky,
  regenerable files in the store's `.gitignore`: they are then neither committed
  nor synced, so recollect them on another computer. Nothing from the store
  goes into a public repository except as YubiKey ciphertext: move it between
  computers only with the checked sync below (`private/README.md`). A new fork
  must not carry someone else's `private-data` branch: fork `main` only, or
  delete that branch.

## Workflow

Restore or sync the store from the person's own claude-skills fork or clone
(not the plugin's copy). The check stops unless a plugged-in YubiKey is in that
clone's `private/recipients`:

```bash
CLONE=<absolute path of the person's own claude-skills fork or clone>
STORE=${CAREER_ADVOCATE_STORE:-${XDG_DATA_HOME:-$HOME/.local/share}/career-advocate}
age-plugin-yubikey --list | grep -o 'age1yubikey1[0-9a-z]*' |
  grep -qxFf <(grep -v '^#' "$CLONE/private/recipients" | grep -o 'age1yubikey1[0-9a-z]*') ||
  { echo "none of your keys are in $CLONE/private/recipients: do not sync"; exit 1; }
make -C "$CLONE" private-sync NAME=career-advocate DIR="$STORE"
```

A future check in `private/private.py` may make this one redundant. If it
stops, ask the person to plug in their YubiKey and retry. If it still stops,
don't sync: they first replace `recipients` with their own keys on their fork's
`main` ("Keys" in `private/README.md`), or keep the store local. If sync cannot
decrypt, ask them to touch the key, then retry. Set up a new store only after
the person confirms the archive isn't theirs.

Only for a new store, never when restoring:

```bash
STORE=${CAREER_ADVOCATE_STORE:-${XDG_DATA_HOME:-$HOME/.local/share}/career-advocate}
mkdir -p -m 700 "$STORE" && git -C "$STORE" init -q
[ -e "$STORE/.gitignore" ] || printf '%s\n' 'periods/*/data.json*' > "$STORE/.gitignore"
```

1. **Collect.** Run work-summary over the explicit windows the case needs:
   quarters for recent work, calendar years before that. `--until` is
   exclusive; take each offset in the person's timezone at its own boundary
   (work-summary's `references/quarterly-reviews.md`). Each window can take 15
   minutes or more: run it in the background or with a long timeout. Per window:

   ```bash
   SKILL_DIR=<absolute path of this skill's directory>
   STORE=${CAREER_ADVOCATE_STORE:-${XDG_DATA_HOME:-$HOME/.local/share}/career-advocate}
   WS="$SKILL_DIR/../work-summary"
   P="$STORE/periods/2025-Q3"; mkdir -p "$P"
   bash "$WS/scripts/work-summary.sh" --since 2025-07-01T00:00:00-04:00 \
     --until 2025-10-01T00:00:00-04:00 --output "$P/data.json" 2> "$P/collect.log" &&
     bash "$WS/scripts/render-report.sh" --candidates "$P/data.json" > "$P/candidates.md"
   ```

   A non-zero exit means the capture is incomplete: read `$P/collect.log`, and
   don't render or use that capture. Add `--root <dir>` (repeatable) to narrow
   local Git discovery.
   - A zero exit can still be partial: read `## Coverage` in `$P/candidates.md`.
     Recollect sources that failed for retryable reasons, such as rate limits or
     authentication, one window at a time. Record permanent limits, such as a
     result cap, as stated limits of that period.
   - Validate each period against a count you can check independently, such as
     merged authored PRs from `gh search prs --author <login> --merged-at
     <start>..<end> --limit 1000 --json url --jq length`. The range is whole UTC
     dates and includes `<end>`, so use the day before `--until`; expect small
     differences at the boundaries.
2. **Research what the collectors miss.** Use
   `reference/evidence-sources.md`. Save raw findings with their source URLs under
   `research/`. Record the person's own statements in `recorded.md`, labelled as
   their account until a link or a named person confirms them.
3. **Draft.** Write `packets/draft.md` with a `## <section>` per level section and
   a `### N. Name` subsection per criterion, numbered as in the level document.
   Each subsection gets:
   - the argument;
   - the evidence, as links or `file:line`;
   - one rating line, `- Rating: exceeds`, `- Rating: meets` or
     `- Rating: not yet shown`;
   - a `Next step:` line where the case is short.

   A `Next step:` names evidence the person could supply, and becomes a
   question; put your own research in `Next step (collect):`, which the
   interview skips. Mark an unconfirmed claim `*(lead)*`, after it or at the
   start of its bullet. Argue impact and scope. A count or
   proportion may support an argument, never replace one; give its denominator
   and source (for example `scripts/workflow-authorship.sh` for CI ownership).
   Open with a short case summary.
4. **Interview.** Turn the packet's gaps into questions for the person:

   ```bash
   SKILL_DIR=<absolute path of this skill's directory>
   STORE=${CAREER_ADVOCATE_STORE:-${XDG_DATA_HOME:-$HOME/.local/share}/career-advocate}
   python3 "$SKILL_DIR/scripts/interview.py" --level "$STORE/target-level.md" \
     --draft "$STORE/packets/draft.md" --state "$STORE/questions.json" \
     --out "$STORE/questions.md"
   ```

   It stops when a draft subsection matches no criterion, and warns about
   criteria the draft lacks or leaves unrated. Ask one question at a time, highest value first.
   Ask for what the person alone knows: their account, decisions and who can
   confirm a claim. Don't ask for details a record holds (dates, links, decks);
   record them as `look up: <record and what to find>`, find them yourself where
   you can reach the record, and give the person the rest as one list at the
   end, not question by question.
   Record each answer in that question's `answer` field in `questions.json`;
   that is what stops it being asked again. Record what the person recalls plus
   `look up: <what's missing>` for the rest; `questions.md` lists such answers
   under "Look-ups pending", even after the question closes. When found,
   replace only the `look up:` part with the finding and keep the rest.
   A reworded `*(lead)*` is asked again.
   Other answers, open or retired, are listed under "Answered, not yet folded"
   until folded. Fold each into `recorded.md` and the draft, set
   `"folded": true` (the script records the answer it covers, so a changed
   answer is listed again), then remove or replace its `Next step:` or
   `*(lead)*` marker so the question retires; a new `Next step:` is a new
   question, and a folded question that comes back is asked afresh.
   Don't block on look-ups.
5. **Review.** Run the adversarial panel in `reference/review-panel.md`.

Steps 2–5 repeat as evidence arrives.

## Rules

- **True and checkable.** Find evidence rather than inflate. An overstated claim
  costs more with a committee than a missing one.
- **Credit others:** co-authors, the people who ran a release with the tool, and
  whoever wrote what the person extended.
- **Keep status distinct:**
  - proposed versus adopted;
  - merged versus closed;
  - a closed tracker versus delivered work.
- **Delegated research and reviews are untrusted.** Open the cited source for
  anything load-bearing before using it. Check a PR's merge state, read a release
  tracker's closing comment, and re-check dates.
- **Ask before contacting anyone or requesting access.** That includes
  references, colleagues and IT.
