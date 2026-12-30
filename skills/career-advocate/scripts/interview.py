#!/usr/bin/env python3
"""Keep an interview of questions that would close the gaps in a promotion packet.

Reads the target level document and the draft packet, asks for evidence wherever
a criterion is "not yet shown" (a gap) or only "meets" (a stretch toward
"exceeds"), and for each Next step under an "exceeds". It keeps the questions in
a JSON state file across runs: each run adds questions for new gaps, retires
questions whose gap closed, and never drops an answer. A reworded lead, a changed
Next step, or a renumbered or renamed criterion asks a new question.
"""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ITEM = re.compile(r'^(\d+)[.)]\s+([^:]+):\s*(.*)$')
NUMBERED = re.compile(r'^\d+[.)]\s')
LIST_ITEM = re.compile(r'^(?:\d+[.)]|[-*+])\s')
DRAFT_ITEM = re.compile(r'^###\s+(\d+)\.\s+(.+?)\s*$')
FENCE = re.compile(r'^\s*(```|~~~)')
RATING = re.compile(r'^\s*(?:[-*+]\s+)?[*_]*Rating[*_]*:[*_\s]*(.*)$', re.I)
RATINGS = ('exceeds', 'meets', 'not yet shown')
LEAD = re.compile(r'\*\(lead\)\*')
LEADING_LEADS = re.compile(r'(?:\*\(lead\)\*\s*)+')
TITLES = ('Dr', 'Mr', 'Ms', 'Mrs', 'Prof', 'St', 'Inc', 'Ltd', 'Corp', 'Co', 'Fig',
          'al')
BEFORE_NUMBERS = ('Jan', 'Feb', 'Mar', 'Apr', 'Jun', 'Jul', 'Aug', 'Sep', 'Sept',
                  'Oct', 'Nov', 'Dec', 'No', 'vol', 'approx')
MIN_CLAIM_WORDS = 3  # a shorter lead claim is asked about as its whole line


def not_after(words):
    return ''.join(rf'(?<!\b{word}\.)' for word in words)


# A sentence ends at . ! or ? before a capital, digit or markup; not after e.g.,
# a title or company suffix, an initial ("J. Smith") or a dotted form ("U.S."),
# nor before a number after an abbreviation such as "Mar." or "No.".
SENTENCE_END = re.compile(r'(?<=[.!?])(?<!\b[eE]\.g\.)(?<!\b[iI]\.e\.)(?<!\b[eE]tc\.)'
                          r'(?<!\b[vV]s\.)(?<!\b[A-Z]\.)(?<!\.\w\.)' + not_after(TITLES)
                          + r'(?:\s+(?=[*\[(`"A-Z])|'
                          + not_after(BEFORE_NUMBERS) + r'\s+(?=\d))')
# The "Next step:" label starts a line (after any list marker) or a sentence.
# "Next step (collect):" is the agent's own research, not a question; any other
# note, as in "Next step (by Q3):", leaves it one.
AFTER = r'(?:(?<=[.!?])|(?<=[.!?][*_])|(?<=[.!?][*_]{2})|(?<=\*\(lead\)\*))\s+'
LABEL = rf'(?:^\s*(?:[-*+]\s+)?|{AFTER})[*_]*Next steps?'
ASKED = LABEL + r'(?:[*_]*\s*\((?![^)]*collect)[^)]*\))?[*_]*\s*:[*_\s]*'
NEXT = re.compile(ASKED + r'(.+?)\s*$', re.I)
NEXT_EMPTY = re.compile(ASKED + r'$', re.I)
NEXT_LABEL = re.compile(LABEL + r'(?:[*_]*\s*\([^)]*\))?[*_]*\s*:', re.I)
# The label at the start of a sentence, with its "collect" as group 1.
STEP = re.compile(r'[*_]*Next steps?[*_]*(?:\s*\((?:[^)]*(collect))?[^)]*\))?[*_]*\s*:', re.I)
# Sentences, also split where a Next-step label follows a sentence or a lead.
PIECES = re.compile(SENTENCE_END.pattern + rf'|{AFTER}'
                    r'(?=(?i:[*_]*next steps?\b))')
STATE_KEYS = {'id', 'text', 'items', 'priority', 'status', 'last_seen'}
SOURCE = ('For every answer, give a link or a person who can confirm it: an '
          '"exceeds" needs evidence someone else can check.')

STRETCH = ('This is rated "meets". What evidence would show you go beyond it in '
           'scope, reach or duration: more teams, a wider community, or years of '
           'sustained work?')

PRIORITIES = (('gap', 'Gaps (criterion not yet shown)'),
              ('lead', 'Leads (unconfirmed claims in the draft)'),
              ('support', 'Evidence for an exceeds'),
              ('stretch', 'Stretch (meets, could exceed)'))


def item(line):
    """A numbered criterion line as (number, name, text), or None.

    Emphasis around the name, as in "1. **Design:** text", is dropped.
    """
    match = ITEM.match(line)
    if not match:
        return None
    number, name, text = match.groups()
    mark = re.match(r'[*_]*', name).group()
    if mark and text.startswith(mark):
        text = text[len(mark):]
    return number, name.strip('*_ '), text.strip()


def first_lead(pieces):
    """Index of the first piece after the first that carries a *(lead)*."""
    return next((i for i in range(1, len(pieces)) if LEAD.search(pieces[i])),
                len(pieces))


def leads(line):
    """Claims marked *(lead)* on a line, markers removed.

    A marker at the start of the line marks all of it, and one right after a
    Next step marks the sentence that follows; otherwise it marks its sentence.
    A claim of fewer than MIN_CLAIM_WORDS words becomes the whole line.
    """
    if not LEAD.search(line):
        return []
    line = LIST_ITEM.sub('', line.strip())
    if match := NEXT_LABEL.search(line):  # drop the step, keep later leads
        step = PIECES.split(line[match.start():])
        rest = step[first_lead(step):]
        if rest and (lead := LEADING_LEADS.match(rest[0])):
            rest[0] = rest[0][lead.end():] + ' *(lead)*'
        line = ' '.join([line[:match.start()]] + rest).strip()
    whole = LEADING_LEADS.match(line)
    sentences = [line] if whole else SENTENCE_END.split(line)
    for index in range(1, len(sentences)):  # "A. *(lead)* B." marks A, not B
        if match := LEADING_LEADS.match(sentences[index]):
            sentences[index - 1] += ' *(lead)*'
            sentences[index] = sentences[index][match.end():]

    def unmarked(text):
        text = re.sub(r'\s+([.,;:!?])', r'\1', LEAD.sub('', text))
        return ' '.join(text.split())

    claims = []
    for sentence in sentences:
        if LEAD.search(sentence):
            claim = unmarked(sentence)
            if len(claim.split()) < MIN_CLAIM_WORDS:
                claim = unmarked(line)
            if re.search(r'\w', claim) and claim not in claims:
                claims.append(claim)
    return claims


def logical_lines(text):
    """Join wrapped Markdown lines so a bullet or paragraph is one line."""
    joined, fenced = [], False
    for line in text.splitlines():
        stripped = line.strip()
        fence = bool(FENCE.match(line))
        starts = (fenced or fence or not stripped or stripped.startswith(('#', '|'))
                  or LIST_ITEM.match(stripped) or RATING.match(stripped)
                  or NEXT_LABEL.match(stripped)
                  or not joined or not joined[-1].strip()
                  or joined[-1].lstrip().startswith('#'))
        if starts:
            joined.append(line)
        else:
            joined[-1] += ' ' + stripped
        fenced ^= fence
    return joined


def criteria(level_text):
    """Numbered items of the level document as {key: (name, text)}, by section.

    A non-blank line that is not a new item or heading continues the item above.
    An unindented numbered item without "Name:" is an error.
    """
    items, section, key = {}, None, None
    for line in level_text.splitlines():
        stripped = line.strip()
        if line.startswith('#'):
            if line.startswith('## '):
                section = line[3:].strip()
            key = None
            continue
        if section and NUMBERED.match(line):
            parsed = item(stripped)
            if not parsed:
                raise ValueError(f'{section}: "{stripped}" has no "Name:"; write '
                                 'criteria as "N. Name: description"')
            key = f'{section}/{parsed[0]}'
            if key in items:
                raise ValueError(f'criterion {key} appears twice; number items uniquely '
                                 'and put criteria directly under "##" sections '
                                 '("###" subsections are not sections)')
            items[key] = list(parsed[1:])
        elif key and stripped:
            items[key][1] += ' ' + stripped
        elif not stripped:
            key = None
    return {key: tuple(value) for key, value in items.items()}


def draft_lines(draft_text):
    """(key, line) for the draft's "### N." subsections.

    At the heading, line is None and a third item is the heading's name.

    Any other "###" heading ends the subsection; one starting with a number is an
    error. Headings inside code fences are text.
    """
    section = key = None
    fenced = False
    for line in logical_lines(draft_text):
        if FENCE.match(line):
            fenced = not fenced
        elif fenced:
            pass
        elif line.startswith('## '):
            section, key = line[3:].strip(), None
            continue
        elif re.match(r'###\s', line):
            match = DRAFT_ITEM.match(line)
            if not match and re.match(r'###\s+[*_]*\d', line):
                raise ValueError(f'"{line.strip()}": write criterion headings as '
                                 '"### N. Name"')
            key = f'{section}/{match.group(1)}' if match and section else None
            if key:
                yield key, None, match.group(2)
            continue
        if key:
            yield key, line, None


def ratings(draft_text):
    """Ratings, unverified leads and next steps from the draft, keyed like criteria().

    A missing rating means a gap.
    """
    found, found_leads, steps = {}, {}, {}
    for key, line, _ in draft_lines(draft_text):
        if line is None:
            continue
        for claim in leads(line):
            found_leads.setdefault(key, []).append(claim)
        if NEXT_EMPTY.search(line):
            raise ValueError(f'{key}: "{line.strip()}" has no text after the label; '
                             'write each as "Next step: <text>" on one line')
        if match := NEXT.search(line):
            step = PIECES.split(match.group(1))  # up to a sentence with a lead
            asked, collect = [], False
            for piece in step[:first_lead(step)]:
                if label := STEP.match(piece):
                    collect = bool(label.group(1))
                if not collect:
                    asked.append(piece)
            steps.setdefault(key, []).append(' '.join(asked))
        if match := RATING.search(line):
            value = match.group(1).strip()
            rating = next((r for r in RATINGS if re.match(
                rf'[*_]*{r}\b', value, re.I)), None)
            if not rating:
                raise ValueError(f'{key} has rating "{value}"; use one of: '
                                 f'{", ".join(RATINGS)}')
            if found.setdefault(key, rating) != rating:
                raise ValueError(f'{key} has conflicting rating lines')
    return found, found_leads, steps


def plain(name):
    """A name without case, extra spacing or emphasis, for comparison."""
    return ' '.join(re.sub(r'[*_]', ' ', name).split()).casefold()


def names_criterion(heading, name):
    """Whether a draft heading names the criterion: its name alone, or followed by
    a colon or dash and a summary ("Mentoring: coaches across teams")."""
    heading, name = plain(heading), plain(name)
    return heading == name or re.match(re.escape(name) + r'\s*(:|-|–|—)', heading) is not None


def check(level, draft_text):
    """Draft subsections the level lacks (an error), criteria the draft lacks, and
    (key, draft name, level name) for headings whose name is not the criterion's
    (an error)."""
    names = {key: name for key, line, name in draft_lines(draft_text) if line is None}
    renamed = [(key, name, level[key][0]) for key, name in names.items()
               if key in level and not names_criterion(name, level[key][0])]
    return (sorted(set(names) - set(level)), [key for key in level if key not in names],
            renamed)


def question_id(*parts):
    return 'q-' + hashlib.sha256('\0'.join(parts).encode()).hexdigest()[:8]


def step_id(priority, subject, known):
    """The id of a Next step's question: the known one, preferably with an answer
    that still stands, if the step was asked when its criterion was rated otherwise."""
    ids = [question_id(p, *subject)
           for p in dict.fromkeys((priority, 'gap', 'stretch', 'support'))]
    asked = [known[i] for i in ids if i in known]
    for question in asked:
        if question.get('answer') and (question['status'] == 'open'
                                       or question['answer'] != question.get('folded')):
            return question['id']
    for question in asked:
        if question['status'] == 'open':
            return question['id']
    return ids[0]


def wanted(level, rated, leads=None, steps=None, known=None):
    """Desired questions as {id: (priority, item keys, text, {key: name})}.

    A gap, stretch or support question is identified by its criterion's key and
    name and its Next step, one question per step, so a renumbered or renamed
    criterion or a changed step asks a new question; a lead is identified by its
    criterion's key and its claim. `known` holds the state's questions by id, so
    that a step keeps its question when only its criterion's rating changes.
    """
    questions, leads, steps = {}, leads or {}, steps or {}
    for key, (name, text) in level.items():
        rating = rated.get(key, 'not yet shown')
        todo = [' '.join(step.split()) for step in steps.get(key, [])]
        todo = list(dict.fromkeys(step for step in todo
                                  if not re.fullmatch(r'interview\W*', step, re.I))) or ['']
        texts = []
        for step in todo:
            if rating == 'exceeds':
                if step:
                    texts.append(('support', (key, plain(name), step),
                                  f'{name} is rated exceeds. To support it: {step} '
                                  'What can you point to?'))
            elif rating == 'meets':
                texts.append(('stretch', (key, plain(name), step),
                              f'{name} meets the bar. To show it exceeds: '
                              f'{step} What can you point to?' if step else
                              f'{name}: {STRETCH}'))
            else:
                texts.append(('gap', (key, plain(name), step),
                              f'The target level says: "{text}" ' + (
                                  f'{step} What can you point to?' if step else
                                  'Describe one or two times you did this: what you '
                                  'did, which teams or components it spanned, and what '
                                  'changed.')))
        for claim in leads.get(key, []):
            texts.append(('lead', (key, claim), f'The draft claims, unconfirmed: '
                          f'"{claim}" Who or what confirms it, and what exactly was '
                          'your part?'))
        for priority, subject, question in texts:
            qid = (step_id(priority, subject, known or {})
                   if priority != 'lead' and subject[2] else question_id(priority, *subject))
            questions[qid] = (priority, [key], question, {key: name})
    return questions


def look_up(question):
    """Whether the answer still waits on a look-up."""
    return 'look up:' in (question.get('answer') or '').lower()


def unfolded(question):
    """Whether the answer changed since it was last folded, look-ups aside."""
    return bool(question.get('answer')) and not look_up(question) and (
        question['answer'] != question.get('folded'))


def update(state, desired):
    """Fold one run's desired questions into the state; returns what changed.

    An answered question keeps its wording and answer when the draft rewords it.
    A retired question whose answer was folded reopens unanswered, its answer
    kept in its history, so the person is asked again.
    """
    run = state.get('runs', 0) + 1
    state['runs'] = run
    by_id = {q['id']: q for q in state.setdefault('questions', [])}
    added, retired = [], []
    for qid, (priority, keys, text, names) in desired.items():
        if qid in by_id:
            question = by_id[qid]
            if question['status'] == 'retired':
                question['status'] = 'open'
                if question.get('answer') and question['answer'] == question.get('folded'):
                    question.setdefault('history', []).append(
                        {'answer': question['answer'], 'folded': question.pop('folded')})
                    question['answer'] = None
            if not question.get('answer'):
                question['text'] = text
            question.update(priority=priority, items=keys, names=names, last_seen=run)
        else:
            question = {'id': qid, 'text': text, 'items': keys, 'names': names,
                        'priority': priority, 'status': 'open', 'answer': None,
                        'folded': False, 'first_seen': run, 'last_seen': run}
            state['questions'].append(question)
            by_id[qid] = question
            added.append(question)
    for question in state['questions']:
        if question['status'] == 'open' and question['last_seen'] != run:
            question.update(status='retired', retired_run=run)
            retired.append(question)
    return added, retired


def render(state, level):
    """Questions for the user by priority, in the level document's order."""
    order = {key: index for index, key in enumerate(level)}
    lines = ['# Interview', '',
             f'Run {state["runs"]}. The next run rewrites this file: tell the agent your answers. {SOURCE}', '']
    current = [q for q in state['questions'] if q['status'] == 'open']

    def label(question, key):
        """The criterion's current key and name, from the name it was asked under."""
        name = (question.get('names') or {}).get(key)
        if name is None:  # older state: no stored names
            return f'{key} {level[key][0]}' if key in level else key
        if key in level and plain(level[key][0]) == plain(name):
            return f'{key} {name}'
        section, number = key.rsplit('/', 1)
        moved = next((other for other, (now, _) in level.items()
                      if other.rsplit('/', 1)[0] == section and plain(now) == plain(name)),
                     None)
        if moved:
            return f'{moved} {name} (was {number})'
        return f'{key} {name} (no longer in the level)'

    groups = [(title, [q for q in current if not q.get('answer')
                       and q['priority'] == priority], lambda q: q['text'])
              for priority, title in PRIORITIES]
    groups.append(('Answered, not yet folded', [  # retired ones too
        q for q in state['questions'] if unfolded(q)],
        lambda q: f'{q["text"]} **Answer:** {q["answer"]}'))
    groups.append(('Look-ups pending', [  # retired ones too
        q for q in state['questions'] if look_up(q)], lambda q: q['answer']))
    for title, questions, field in groups:
        if not questions:
            continue
        lines += [f'## {title}', '']
        for question in sorted(questions, key=lambda q: (
                min(order.get(key, len(order)) for key in q['items']), q['id'])):
            names = ', '.join(label(question, key) for key in question['items'])
            text = re.sub(r'\n(?=[^\n])', '\n  ', field(question))  # keep it in its list item
            lines += [f'- **{names}** ({question["id"]}): {text}']
        lines.append('')
    answered = sum(1 for q in state['questions'] if q.get('answer'))
    retired = sum(1 for q in state['questions'] if q['status'] == 'retired')
    lines.append(f'{answered} answered, {retired} retired.')
    return '\n'.join(lines) + '\n'


def saved(path):
    return path.read_text() if path.exists() else None


def load_state(path, text):
    """The state file's text, checked since the agent edits it by hand; {} if there is none yet."""
    state = {} if text is None else json.loads(text)
    questions = state.get('questions', []) if isinstance(state, dict) else None
    if not (isinstance(questions, list) and isinstance(state.get('runs', 0), int)
            and all(isinstance(q, dict) and STATE_KEYS <= set(q) for q in questions)):
        raise ValueError(f'{path}: not an interview state file')
    for question in questions:
        answer, folded = question.get('answer'), question.get('folded', False)
        items = question['items']
        for good, problem in (
                (answer is None or isinstance(answer, str), 'an answer that is not text or null'),
                (question['status'] in ('open', 'retired'), 'a status other than open or retired'),
                (isinstance(folded, (bool, str)), 'a folded that is not true, false or text'),
                (isinstance(items, list) and all(isinstance(key, str) for key in items),
                 'items that are not a list of text')):
            if not good:
                raise ValueError(f'{path}: {question["id"]} has {problem}')
        if folded is True:  # "folded": true records what was folded
            question['folded'] = answer or False
    return state


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--level', type=Path)
    parser.add_argument('--draft', type=Path)
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--question', help='question id to update')
    change = parser.add_mutually_exclusive_group()
    change.add_argument('--answer', help='record an answer')
    change.add_argument('--fold', help='exact answer incorporated in the draft')
    args = parser.parse_args(argv)
    if args.question is not None or args.answer is not None or args.fold is not None:
        if not args.question or not (args.answer or args.fold):
            parser.error('supply --question and a nonempty --answer or --fold')
    elif not (args.level and args.draft and args.out):
        parser.error('generation requires --level, --draft and --out')
    try:
        folder = os.open(args.state.parent, os.O_RDONLY)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)  # a second run waits for this one
            if args.question:
                record(args)
            else:
                interview(args)
        finally:
            os.close(folder)
    except json.JSONDecodeError as error:
        sys.exit(f'{args.state}: not valid JSON: {error}')
    except OSError as error:
        sys.exit(f'{error.filename}: {error.strerror}')
    except ValueError as error:
        sys.exit(str(error))


def record(args):
    before = saved(args.state)
    state = load_state(args.state, before)
    question = next((q for q in state.get('questions', []) if q['id'] == args.question), None)
    if question is None:
        raise ValueError(f'Unknown question: {args.question}')
    if args.fold is not None:
        if question.get('answer') != args.fold:
            raise ValueError('Answer changed; review the current answer before folding it')
        question['folded'] = args.fold
    else:
        question['answer'] = args.answer
    temp = args.state.with_name(args.state.name + '.tmp')
    try:
        stage_state(args.state, before, state, temp)
        os.replace(temp, args.state)
    finally:
        if temp.is_file():
            temp.unlink()


def stage_state(path, before, state, temp):
    temp.write_text(json.dumps(state, indent=2) + '\n')
    if saved(path) != before:
        raise ValueError(f'{path}: changed during this run, which wrote nothing; run it again')


def interview(args):
    level = criteria(args.level.read_text())
    draft_text = args.draft.read_text()
    rated, leads, steps = ratings(draft_text)
    if not level:
        sys.exit(f'No numbered criteria found in {args.level}')
    unmatched, undrafted, renamed = check(level, draft_text)
    for key in undrafted:
        print(f'warning: the draft has no "### N." subsection for {key} '
              f'{level[key][0]}; treating it as a gap', file=sys.stderr)
    for key in level:
        if key not in undrafted and key not in rated:
            print(f'warning: the draft\'s {key} {level[key][0]} has no "Rating:" line; '
                  'treating it as a gap', file=sys.stderr)
    if unmatched:
        sys.exit(f'Draft subsections match no criterion in {args.level}: '
                 f'{", ".join(unmatched)}. Use the level\'s section and item numbers.')
    if renamed:
        sys.exit(f'Draft headings name a different criterion than {args.level}: '
                 + '; '.join(f'{key} is "{name}" in the draft, "{want}" in the level'
                             for key, name, want in renamed)
                 + '. Use the level\'s numbers and names.')
    before = saved(args.state)
    state = load_state(args.state, before)
    known = {question['id']: question for question in state.get('questions', [])}
    added, retired = update(state, wanted(level, rated, leads, steps, known))
    # Write both before replacing either, so a failure leaves both untouched.
    out_temp = args.out.with_name(args.out.name + '.tmp')
    temp = args.state.with_name(args.state.name + '.tmp')
    try:
        out_temp.write_text(render(state, level))
        stage_state(args.state, before, state, temp)
    except (OSError, ValueError):
        for path in (out_temp, temp):
            if path.is_file():
                path.unlink()
        raise
    os.replace(temp, args.state)
    os.replace(out_temp, args.out)
    open_count = sum(1 for q in state['questions']
                     if q['status'] == 'open' and not q.get('answer'))
    print(f'run {state["runs"]}: {open_count} open, {len(added)} added, '
          f'{len(retired)} retired')


if __name__ == '__main__':
    main()
