#!/usr/bin/env python3
"""Offline tests for the interview generator; all criteria are synthetic."""

import contextlib
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'interview.py'
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location('interview', SCRIPT)
interview = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(interview)

LEVEL = """# Example Level

## Summary

Prose that is not a criterion.

## Responsibilities

1. Mentoring: Across teams, coaches and mentors senior
   engineers.
2. Widgets: Builds widgets for several teams.

## Skills

1. Mentoring: Coaches senior engineers.
"""


def draft(**ratings):
    lines = ['# Draft', '', '## Responsibilities', '']
    for number, rating in ratings.items():
        name = {'r1': 'Mentoring', 'r2': 'Widgets'}.get(number, 'Something')
        lines += [f'### {number[1:]}. {name}', '', f'- Rating: {rating}.', '']
    return '\n'.join(lines)


def texts(desired, keys=None):
    """Question texts from wanted(), optionally only those for exactly these keys."""
    return [text for _, items, text, _ in desired.values() if keys in (None, items)]


def run(tmp, level, draft_text, out='q.md'):
    """Run main() on files in tmp (no level file if level is None); returns its stderr."""
    if level is not None:
        (tmp / 'level.md').write_text(level)
    (tmp / 'draft.md').write_text(draft_text)
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
        interview.main(['--level', str(tmp / 'level.md'), '--draft', str(tmp / 'draft.md'),
                        '--state', str(tmp / 'q.json'), '--out', str(tmp / out)])
    return stderr.getvalue()


class InterviewTest(unittest.TestCase):
    def test_criteria_by_section_with_wrapped_text(self):
        level = interview.criteria(LEVEL)
        self.assertEqual(set(level), {'Responsibilities/1', 'Responsibilities/2',
                                      'Skills/1'})
        self.assertEqual(level['Responsibilities/1'],
                         ('Mentoring', 'Across teams, coaches and mentors senior engineers.'))

    def test_ratings_default_to_gap(self):
        rated, leads, steps = interview.ratings(draft(r1='**meets**'))
        self.assertEqual(rated, {'Responsibilities/1': 'meets'})
        self.assertEqual((leads, steps), ({}, {}))

    def test_leads_become_confirmation_questions(self):
        text = draft(r2='not yet shown').replace(
            '- Rating', '- *(lead)* Built the widget pipeline.\n- Rating')
        rated, leads, _ = interview.ratings(text)
        self.assertEqual(leads, {'Responsibilities/2': ['Built the widget pipeline.']})
        desired = interview.wanted(interview.criteria(LEVEL), rated, leads)
        self.assertTrue(any('Built the widget pipeline.' in question
                            for question in texts(desired)))

    def test_gap_stretch_and_exceeds(self):
        level = interview.criteria(LEVEL)
        desired = interview.wanted(level, {'Responsibilities/1': 'exceeds',
                                           'Responsibilities/2': 'meets'})
        keys = {key for _, keys, _, _ in desired.values() for key in keys}
        self.assertNotIn('Responsibilities/1', keys)
        priorities = {keys[0]: priority for priority, keys, _, _ in desired.values()
                      if keys == ['Responsibilities/2']}
        self.assertEqual(priorities, {'Responsibilities/2': 'stretch'})

    def test_unknown_criterion_falls_back_to_quoting_it(self):
        level = interview.criteria(LEVEL)
        widgets = texts(interview.wanted(level, {}), ['Responsibilities/2'])
        self.assertEqual(len(widgets), 1)
        self.assertIn('Builds widgets for several teams.', widgets[0])

    def test_gap_questions_quote_the_criterion_and_use_the_next_step(self):
        text = draft(r2='not yet shown').replace(
            '- Rating', 'Next step: name the teams that use it.\n- Rating')
        rated, leads, steps = interview.ratings(text)
        desired = interview.wanted(interview.criteria(LEVEL), rated, leads, steps)
        widgets = texts(desired, ['Responsibilities/2'])
        self.assertEqual(len(widgets), 1)
        self.assertIn('Builds widgets for several teams.', widgets[0])
        self.assertIn('name the teams that use it.', widgets[0])

    def test_only_the_rating_line_counts(self):
        text = draft(r1='not yet shown').replace(
            '- Rating', "Last year's rating: exceeds.\n- Rating")
        rated, _, _ = interview.ratings(text)
        self.assertEqual(rated, {'Responsibilities/1': 'not yet shown'})

    def test_inline_leads_and_next_steps(self):
        text = draft(r2='meets').replace(
            '- Rating', 'Not shown. Ran the widget guild *(lead)*. Next step: name the '
            'teams that use it.\n- Rating')
        rated, leads, steps = interview.ratings(text)
        self.assertEqual(leads, {'Responsibilities/2': ['Ran the widget guild.']})
        self.assertEqual(steps, {'Responsibilities/2': ['name the teams that use it.']})
        desired = interview.wanted(interview.criteria(LEVEL), rated, leads, steps)
        stretch = [text for priority, _, text, _ in desired.values()
                   if priority == 'stretch']
        self.assertTrue(any('name the teams that use it.' in text for text in stretch))
        self.assertFalse(any(interview.STRETCH in text for text in stretch))

    def test_wrapped_text_and_collect_steps(self):
        text = draft(r2='meets').replace(
            '- Rating', '- *(lead)* Ran the widget guild\n  for two years.\n'
            'Next step (collect): earlier periods.\n- Rating')
        rated, leads, steps = interview.ratings(text)
        self.assertEqual(leads, {'Responsibilities/2': ['Ran the widget guild for two years.']})
        self.assertEqual(steps, {})

    def test_leads_ask_for_confirmation_not_the_next_step(self):
        text = draft(r2='not yet shown').replace(
            '- Rating', '- *(lead)* Ran it: https://example.test/1. Next step: name '
            'the teams that use it.\n- *(lead)* Linked, no step: https://example.test/2\n'
            '- Rating')
        rated, leads, steps = interview.ratings(text)
        desired = interview.wanted(interview.criteria(LEVEL), rated, leads, steps)
        about = [text for priority, _, text, _ in desired.values() if priority == 'lead']
        self.assertEqual(len(about), 2)
        self.assertTrue(all('Who or what confirms' in text for text in about))
        self.assertFalse(any('name the teams' in text for text in about))

    def test_duplicate_criteria_and_conflicting_ratings_are_errors(self):
        with self.assertRaises(ValueError):
            interview.criteria(LEVEL + '1. Again: Duplicate number.\n')
        with self.assertRaises(ValueError):
            interview.ratings(draft(r1='exceeds') + '- Rating: not yet shown.\n')

    def test_linked_lead_without_a_step_still_needs_confirmation(self):
        text = draft(r2='meets').replace(
            '- Rating', '- *(lead)* Ran it: https://example.test/1\n- Rating')
        rated, leads, steps = interview.ratings(text)
        desired = interview.wanted(interview.criteria(LEVEL), rated, leads, steps)
        self.assertTrue(any('Who or what confirms' in q and 'example.test' in q
                            for q in texts(desired)))

    def test_answered_questions_are_not_asked_again(self):
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, {}))
        question = state['questions'][0]
        question['answer'] = 'synthetic answer'
        interview.update(state, interview.wanted(level, {}))
        asked = interview.render(state, level).split('## Answered, not yet folded')[0]
        self.assertNotIn(question['id'], asked)

    def test_runs_add_retire_reopen_and_keep_answers(self):
        level = interview.criteria(LEVEL)
        state = {}
        added, retired = interview.update(state, interview.wanted(level, {}))
        self.assertEqual((len(added), len(retired)), (len(state['questions']), 0))
        answered = next(q for q in state['questions'] if 'Skills/1' in q['items'])
        answered['answer'] = 'synthetic answer'
        closed = {key: 'exceeds' for key in level}
        _, retired = interview.update(state, interview.wanted(level, closed))
        self.assertTrue(all(q['status'] == 'retired' for q in state['questions']))
        self.assertEqual(answered['answer'], 'synthetic answer')
        added, _ = interview.update(state, interview.wanted(level, {}))
        self.assertEqual(added, [])
        self.assertTrue(all(q['status'] == 'open' for q in state['questions']))
        self.assertEqual(state['runs'], 3)

    def test_reworded_lead_is_asked_again(self):
        level = interview.criteria(LEVEL)

        def lead_run(state, claim):
            text = draft(r2='exceeds').replace('- Rating', f'- *(lead)* {claim}\n- Rating')
            added, retired = interview.update(
                state, interview.wanted(level, *interview.ratings(text)))
            return [q for q in added if q['priority'] == 'lead'], retired

        state = {}
        old = lead_run(state, 'Built the widget pipeline.')[0][0]
        old['answer'] = 'synthetic'
        added, retired = lead_run(state, 'Built and ran the widget pipeline for three teams.')
        self.assertEqual((retired, [q['answer'] for q in added]), ([old], [None]))
        self.assertEqual(old['answer'], 'synthetic')
        self.assertIn(added[0]['id'], interview.render(state, level))

    def test_changed_next_step_asks_a_new_question(self):
        level = interview.criteria(LEVEL)
        text = draft(r2='not yet shown', r1='meets').replace(
            '- Rating: not', 'Next step: find a user.\n- Rating: not')
        state = {}
        interview.update(state, interview.wanted(level, *interview.ratings(text)))
        old = next(q for q in state['questions'] if q['items'] == ['Responsibilities/2'])
        old['answer'] = 'synthetic answer'
        changed = text.replace('find a user.', 'get a quote from a user.')
        added, retired = interview.update(
            state, interview.wanted(level, *interview.ratings(changed)))
        self.assertEqual(retired, [old])
        self.assertEqual(old['answer'], 'synthetic answer')
        self.assertEqual([(q['items'], q['answer']) for q in added],
                         [(['Responsibilities/2'], None)])
        self.assertIn('get a quote from a user.', added[0]['text'])
        self.assertIn(added[0]['id'], interview.render(state, level))

    def test_a_new_rating_does_not_ask_an_answered_step_again(self):
        text = draft(r2='not yet shown').replace(
            '- Rating', 'Next step: find a user.\nNext step: name a team.\n- Rating')
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)

            def widgets():
                return {q['id']: q for q in json.loads((tmp / 'q.json').read_text())['questions']
                        if q['items'] == ['Responsibilities/2']}

            run(tmp, LEVEL, text)
            state = json.loads((tmp / 'q.json').read_text())
            answered = next(q for q in state['questions'] if 'find a user.' in q['text'])
            answered['answer'] = 'Ana did. look up: which release'
            (tmp / 'q.json').write_text(json.dumps(state))
            asked = set(widgets())
            for rating, title in (('meets', 'Stretch'), ('exceeds', 'Evidence for an exceeds'),
                                  ('not yet shown', 'Gaps')):
                run(tmp, LEVEL, text.replace('not yet shown', rating))
                self.assertEqual(set(widgets()), asked)
                self.assertEqual({q['status'] for q in widgets().values()}, {'open'})
                rendered = (tmp / 'q.md').read_text()
                self.assertNotIn('find a user.', rendered)
                self.assertIn('name a team.', rendered.split(f'## {title}')[1].split('\n## ')[0])
                self.assertIn('look up: which release', rendered.split('## Look-ups pending')[1])

    def test_a_step_asked_under_two_ratings_keeps_the_answered_question(self):
        level = interview.criteria(LEVEL)
        text = draft(r2='meets').replace('- Rating', 'Next step: find a user.\n- Rating')
        parsed = interview.ratings(text)
        gap = interview.ratings(text.replace('meets', 'not yet shown'))
        state = {}  # an earlier version asked the step once per rating
        interview.update(state, interview.wanted(level, *gap))
        interview.update(state, interview.wanted(level, *parsed))
        first, second = [q for q in state['questions'] if 'find a user.' in q['text']]
        self.assertEqual((first['status'], second['status']), ('retired', 'open'))
        known = {q['id']: q for q in state['questions']}
        first.update(answer='Ana did.', folded='Ana did.')  # folded: not to be reopened
        self.assertIn(second['id'], interview.wanted(level, *parsed, known))
        first['folded'] = False
        self.assertIn(first['id'], interview.wanted(level, *parsed, known))
        self.assertNotIn(second['id'], interview.wanted(level, *parsed, known))

    def test_renumbered_or_renamed_criterion_asks_a_new_question(self):
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, {}))
        old = next(q for q in state['questions'] if q['items'] == ['Skills/1'])
        old['answer'] = 'synthetic answer'
        for changed in (LEVEL.replace('1. Mentoring: Coaches', '2. Mentoring: Coaches'),
                        LEVEL.replace('1. Mentoring: Coaches', '1. Coaching: Coaches')):
            added, retired = interview.update(
                state, interview.wanted(interview.criteria(changed), {}))
            self.assertIn(old, retired)
            self.assertEqual([q['answer'] for q in added], [None])
            self.assertEqual(old['answer'], 'synthetic answer')
            interview.update(state, interview.wanted(level, {}))  # restore

    def test_next_step_line_is_not_joined_to_the_line_above(self):
        for above in ('- Rating: not yet shown', '- Shipped v2: https://example.test/1',
                      '**Next step:** first'):
            lines = interview.logical_lines(f'{above}\nNext step: share the doc.')
            self.assertEqual(lines, [above, 'Next step: share the doc.'])
        text = ('## Responsibilities\n\n### 2. Widgets\n\n- Shipped v2 '
                'https://example.test/1\nNext step: share the doc.\n'
                '- Rating: not yet shown\nNext step (collect): check tracker.\n')
        rated, _, steps = interview.ratings(text)
        self.assertEqual(rated, {'Responsibilities/2': 'not yet shown'})
        self.assertEqual(steps, {'Responsibilities/2': ['share the doc.']})

    def test_a_collect_step_on_the_same_line_is_not_asked(self):
        text = draft(r2='meets').replace(
            '- Rating', '- Next step: name a user. **Next step (collect):** count PRs. '
            'Check tags. Next step: share the doc.\n- Rating')
        _, _, steps = interview.ratings(text)
        self.assertEqual(steps, {'Responsibilities/2': [
            'name a user. Next step: share the doc.']})

    def test_only_a_collect_label_is_skipped(self):
        for line, asked in (
                ('Next steps (by Q3): publish the doc.', ['publish the doc.']),
                ('**Next step (by Q3):** publish the doc.', ['publish the doc.']),
                ('**Next step** (by Q3): publish the doc.', ['publish the doc.']),
                ('Next step: name a user. Next steps (by Q3): publish the doc.',
                 ['name a user. Next steps (by Q3): publish the doc.']),
                ('Next step (collect): count PRs. Next step (by Q3): publish the doc.',
                 ['publish the doc.']),
                ('**Next step: name a user.** **Next step (collect): count PRs.**',
                 ['name a user.**']),
                ('**Next step (collect): count PRs.** **Next step: name a user.**',
                 ['name a user.**']),
                ('Next steps (Collect, by Q3): count PRs.', None),
                ('**Next step** (collect): count PRs.', None)):
            with self.subTest(line):
                text = draft(r2='meets').replace('- Rating', f'- {line}\n- Rating')
                _, _, steps = interview.ratings(text)
                self.assertEqual(steps.get('Responsibilities/2'), asked)
        text = draft(r2='meets').replace('- Rating', '- Next steps (by Q3):\n- Rating')
        with self.assertRaisesRegex(ValueError, 'has no text after the label'):
            interview.ratings(text)

    def test_next_step_strips_only_its_own_sentences(self):
        for body, step in (
                ('Shipped v2. Next step (collect): check tracker.\n'
                 'Shipped the hotfix *(lead)*.', None),
                ('- Shipped v2. Next step: confirm date. Led the war room *(lead)*.',
                 ['confirm date.'])):
            text = draft(r2='meets').replace('- Rating', f'{body}\n- Rating')
            _, leads, steps = interview.ratings(text)
            claim = 'Shipped the hotfix.' if step is None else 'Led the war room.'
            self.assertEqual(leads, {'Responsibilities/2': [claim]}, body)
            self.assertEqual(steps.get('Responsibilities/2'), step, body)

    def test_look_ups_stay_listed(self):
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, {}))
        question = state['questions'][0]
        question['answer'] = 'look up: the 2019 release notes'
        interview.update(state, interview.wanted(level, {}))
        rendered = interview.render(state, level)
        pending = rendered.split('## Look-ups pending')[1]
        self.assertIn(question['id'], pending)
        self.assertIn('the 2019 release notes', pending)
        interview.update(state, interview.wanted(level, {key: 'exceeds' for key in level}))
        self.assertEqual(question['status'], 'retired')
        pending = interview.render(state, level).split('## Look-ups pending')[1]
        self.assertIn('the 2019 release notes', pending)
        question['answer'] = 'the 2019 release notes say so'
        self.assertNotIn('## Look-ups pending', interview.render(state, level))

    def test_look_ups_keep_their_criterion_after_renumbering(self):
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, {}))
        question = next(q for q in state['questions']
                        if q['items'] == ['Responsibilities/2'])
        question['answer'] = 'look up: the widget tracker'
        renumbered = interview.criteria(LEVEL.replace(
            '2. Widgets:', '2. Gadgets: Builds gadgets.\n3. Widgets:'))
        interview.update(state, interview.wanted(renumbered, {}))
        pending = interview.render(state, renumbered).split('## Look-ups pending')[1]
        self.assertIn('**Responsibilities/3 Widgets (was 2)**', pending)
        self.assertNotIn('Gadgets', pending)

    def test_labels_follow_a_moved_or_dropped_criterion(self):
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, {}))
        question = next(q for q in state['questions']
                        if q['items'] == ['Responsibilities/2'])
        question['answer'] = 'synthetic answer'
        for changed, label in (
                (LEVEL.replace('2. Widgets:', '2. Gadgets: Builds gadgets.\n4. Widgets:'),
                 'Responsibilities/4 Widgets (was 2)'),
                (LEVEL.replace('2. Widgets:', '2. Gadgets:'),
                 'Responsibilities/2 Widgets (no longer in the level)')):
            rendered = interview.render(state, interview.criteria(changed))
            self.assertIn(f'**{label}** ({question["id"]})', rendered)

    def test_each_next_step_asks_its_own_question(self):
        text = draft(r2='not yet shown').replace(
            '- Rating', 'Next step: find a user.\nNext step: get the adoption '
            'numbers.\n- Rating')
        rated, leads, steps = interview.ratings(text)
        widgets = texts(interview.wanted(interview.criteria(LEVEL), rated, leads, steps),
                        ['Responsibilities/2'])
        self.assertEqual(len(widgets), 2)
        self.assertTrue(any('find a user.' in q for q in widgets))
        self.assertTrue(any('get the adoption numbers.' in q for q in widgets))

    def test_a_step_about_interviews_is_asked(self):
        level = interview.criteria(LEVEL)
        text = draft(r2='exceeds').replace(
            '- Rating', 'Next step: interviews you led and who was hired.\n- Rating')
        asked = texts(interview.wanted(level, *interview.ratings(text)), ['Responsibilities/2'])
        self.assertEqual(len(asked), 1)
        self.assertIn('interviews you led and who was hired.', asked[0])
        text = draft(r2='not yet shown').replace('- Rating', 'Next step: interview.\n- Rating')
        asked = texts(interview.wanted(level, *interview.ratings(text)), ['Responsibilities/2'])
        self.assertIn('Describe one or two times', asked[0])

    def test_abbreviations_do_not_end_a_claim(self):
        for claim in ('Shipped v2 in Mar. 2024 for three teams',
                      'Paired with Dr. Lee on the scheduler rewrite'):
            self.assertEqual(interview.leads(f'- {claim} *(lead)*.'), [claim + '.'])

    def test_lead_marker_after_the_full_stop(self):
        text = draft(r2='meets').replace(
            '- Rating', '- Led the migration. *(lead)*\nLed the A team. *(lead)* Also B.\n'
            '- Rating')
        _, leads, _ = interview.ratings(text)
        self.assertEqual(leads, {'Responsibilities/2': ['Led the migration.',
                                                        'Led the A team.']})

    def test_initials_and_dotted_abbreviations_do_not_end_a_claim(self):
        for claim in ('Paired with J. Smith on the scheduler',
                      'Moved Acme Inc. Engineering to the new CI',
                      'Trained the U.S. Army team on the tool'):
            self.assertEqual(interview.leads(f'- Shipped v2. {claim} *(lead)*.'),
                             [claim + '.'])

    def test_short_lead_claim_becomes_its_whole_line(self):
        self.assertEqual(interview.leads(
            '- Shipped v2 for Alpha. Big win *(lead)*. Next step: ask Bo.'),
            ['Shipped v2 for Alpha. Big win.'])

    def test_lead_right_after_a_next_step_marks_the_next_sentence(self):
        self.assertEqual(interview.leads(
            'Argument text. Next step: ask the PM. *(lead)* Ran the release.'),
            ['Ran the release.'])

    def test_same_lead_under_two_criteria_asks_twice(self):
        text = draft(r1='meets', r2='meets').replace(
            '- Rating', '- *(lead)* Ran the widget guild.\n- Rating')
        desired = interview.wanted(interview.criteria(LEVEL), *interview.ratings(text))
        about = sorted(items for priority, items, _, _ in desired.values()
                       if priority == 'lead')
        self.assertEqual(about, [['Responsibilities/1'], ['Responsibilities/2']])

    def test_next_step_under_exceeds_asks_for_support(self):
        text = draft(r1='exceeds').replace(
            '- Rating', 'Next step: get a quote from a mentee.\n- Rating')
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, *interview.ratings(text)))
        support = [q for q in state['questions'] if q['priority'] == 'support']
        self.assertEqual([q['items'] for q in support], [['Responsibilities/1']])
        rendered = interview.render(state, level)
        self.assertIn('get a quote from a mentee.',
                      rendered.split('## Evidence for an exceeds')[1])
        self.assertEqual(interview.wanted(level, {'Responsibilities/1': 'exceeds'},
                                          {}, {}).get(support[0]['id']), None)

    def test_open_answers_are_listed_until_folded(self):
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, {}))
        question = state['questions'][0]
        question['answer'] = 'synthetic answer with a link'
        interview.update(state, interview.wanted(level, {}))
        folded = interview.render(state, level).split('## Answered, not yet folded')[1]
        self.assertIn(question['id'], folded.split('##')[0])
        self.assertIn('synthetic answer with a link', folded)
        interview.update(state, interview.wanted(level, {key: 'exceeds' for key in level}))
        self.assertEqual(question['status'], 'retired')
        self.assertIn(question['id'], interview.render(state, level))
        question['folded'] = question['answer']
        self.assertNotIn('## Answered', interview.render(state, level))

    def test_a_long_answer_stays_in_its_list_item(self):
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, {}))
        state['questions'][0]['answer'] = 'Two people:\n\n## Skills\n- Ana, look up: her team'
        state['questions'][1]['answer'] = 'Two teams:\n- Alpha'
        rendered = interview.render(state, level)
        self.assertIn('Two people:\n\n  ## Skills\n  - Ana, look up: her team\n', rendered)
        self.assertIn('**Answer:** Two teams:\n  - Alpha\n', rendered)

    def test_answers_retired_by_a_changed_draft_stay_listed_until_folded(self):
        level = interview.criteria(LEVEL)
        text = draft(r1='meets', r2='exceeds').replace(
            '- Rating: meets', 'Next step: find a user.\n- Rating: meets').replace(
            '- Rating: exceeds', '- Shipped it *(lead)*.\n- Rating: exceeds')
        state = {}
        interview.update(state, interview.wanted(level, *interview.ratings(text)))
        stretch = next(q for q in state['questions'] if q['priority'] == 'stretch'
                       and q['items'] == ['Responsibilities/1'])
        lead = next(q for q in state['questions'] if q['priority'] == 'lead')
        stretch['answer'], lead['answer'] = 'a user said so', 'the release notes'
        reworded = text.replace('find a user.', 'find two users.').replace(
            '### 2. Widgets', '### 2. Gadgets\n\n- Rating: meets.\n\n### 3. Widgets')
        renumbered = interview.criteria(LEVEL.replace(
            '2. Widgets:', '2. Gadgets: Builds gadgets.\n3. Widgets:'))
        interview.update(state, interview.wanted(
            renumbered, *interview.ratings(reworded)))
        self.assertEqual((stretch['status'], lead['status']), ('retired', 'retired'))
        listed = interview.render(state, renumbered).split(
            '## Answered, not yet folded')[1].split('\n## ')[0]
        self.assertIn(f'**Responsibilities/1 Mentoring** ({stretch["id"]})', listed)
        self.assertIn(f'**Responsibilities/3 Widgets (was 2)** ({lead["id"]})', listed)
        self.assertIn('a user said so', listed)
        self.assertIn('the release notes', listed)
        stretch['folded'], lead['folded'] = stretch['answer'], lead['answer']
        self.assertNotIn('## Answered', interview.render(state, renumbered))

    def test_lead_at_bullet_start_marks_the_whole_bullet(self):
        text = draft(r2='meets').replace(
            '- Rating', '- *(lead)* Ran the guild. It grew to 40 people. Next step: ask.\n'
            '- Used by teams, e.g. Alpha, i.e. Beta, etc. Gamma *(lead)*. Also B.\n'
            '- Rating')
        _, leads, _ = interview.ratings(text)
        self.assertEqual(leads, {'Responsibilities/2': [
            'Ran the guild. It grew to 40 people.',
            'Used by teams, e.g. Alpha, i.e. Beta, etc. Gamma.']})

    def test_unknown_rating_is_an_error(self):
        with self.assertRaises(ValueError) as error:
            interview.ratings(draft(r1='strong'))
        self.assertIn('exceeds, meets, not yet shown', str(error.exception))

    def test_duplicate_under_subsections_names_the_cause(self):
        with self.assertRaises(ValueError) as error:
            interview.criteria('## R\n\n### A\n\n1. X: x.\n\n### B\n\n1. Y: y.\n')
        self.assertIn('"###" subsections are not sections', str(error.exception))

    def test_unreadable_files_exit_with_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'q.json').write_text('{bad')
            with self.assertRaises(SystemExit) as error:
                run(tmp, LEVEL, draft(r1='meets'))
            self.assertIn('q.json', str(error.exception.code))
            for shape in ('[]', '{"questions": [1]}', '{"questions": [{"id": "q"}]}'):
                (tmp / 'q.json').write_text(shape)
                with self.assertRaises(SystemExit) as error:
                    run(tmp, LEVEL, draft(r1='meets'))
                self.assertIn('not an interview state file', str(error.exception.code))
            (tmp / 'q.json').unlink()
            (tmp / 'level.md').unlink()
            with self.assertRaises(SystemExit) as error:
                run(tmp, None, draft(r1='meets'))
            self.assertIn('level.md', str(error.exception.code))

    def test_bad_answer_or_output_leaves_files_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run(tmp, LEVEL, draft(r1='meets'))
            state = json.loads((tmp / 'q.json').read_text())
            state['questions'][0]['answer'] = ['not', 'text']
            (tmp / 'q.json').write_text(json.dumps(state))
            before = (tmp / 'q.json').read_text(), (tmp / 'q.md').read_text()
            with self.assertRaises(SystemExit) as error:
                run(tmp, LEVEL, draft(r1='meets'))
            self.assertIn('not text or null', str(error.exception.code))
            self.assertNotIn('\n', str(error.exception.code))
            self.assertEqual(((tmp / 'q.json').read_text(), (tmp / 'q.md').read_text()),
                             before)
            state['questions'][0]['answer'] = None
            (tmp / 'q.json').write_text(json.dumps(state))
            before = (tmp / 'q.json').read_text()
            with self.assertRaises(SystemExit) as error:
                run(tmp, LEVEL, draft(r1='meets'), out='missing/q.md')
            self.assertIn('missing', str(error.exception.code))
            self.assertEqual((tmp / 'q.json').read_text(), before)
            self.assertFalse((tmp / 'q.json.tmp').exists())
            (tmp / 'q.json.tmp').mkdir()  # the state write fails
            with self.assertRaises(SystemExit):
                run(tmp, LEVEL, draft(r1='meets'))
            self.assertEqual((tmp / 'q.json').read_text(), before)
            self.assertFalse((tmp / 'q.md.tmp').exists())

    def test_an_answer_recorded_during_a_run_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run(tmp, LEVEL, draft(r1='meets'))
            state = json.loads((tmp / 'q.json').read_text())
            state['questions'][0]['answer'] = 'I led it.'
            render = interview.render

            def answered_meanwhile(*args):
                (tmp / 'q.json').write_text(json.dumps(state))
                return render(*args)
            before = (tmp / 'q.md').read_text()
            with mock.patch.object(interview, 'render', answered_meanwhile):
                with self.assertRaises(SystemExit) as error:
                    run(tmp, LEVEL, draft(r1='meets'))
            self.assertIn('run it again', str(error.exception.code))
            self.assertEqual(json.loads((tmp / 'q.json').read_text()), state)
            self.assertEqual((tmp / 'q.md').read_text(), before)
            self.assertEqual({path.name for path in tmp.iterdir()}, {'level.md', 'draft.md', 'q.json', 'q.md'})
            run(tmp, LEVEL, draft(r1='meets'))
            self.assertIn('**Answer:** I led it.', (tmp / 'q.md').read_text())

    def test_a_second_run_waits_for_the_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run(tmp, LEVEL, draft(r1='meets'))
            folder = os.open(tmp, os.O_RDONLY)
            self.addCleanup(os.close, folder)
            fcntl.flock(folder, fcntl.LOCK_EX)
            with subprocess.Popen([sys.executable, str(SCRIPT), '--level', str(tmp / 'level.md'), '--draft', str(tmp / 'draft.md'),
                                   '--state', str(tmp / 'q.json'), '--out', str(tmp / 'q.md')], stdout=subprocess.PIPE, text=True) as second:
                with self.assertRaises(subprocess.TimeoutExpired):
                    second.wait(1)
                fcntl.flock(folder, fcntl.LOCK_UN)
                self.assertTrue(second.communicate(timeout=60)[0].startswith('run 2: '))

    def test_answer_waits_for_regeneration_and_fold_checks_the_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run(tmp, LEVEL, draft(r1='meets'))
            path = tmp / 'q.json'
            key = json.loads(path.read_text())['questions'][0]['id']
            command = [sys.executable, str(SCRIPT), '--state', str(path), '--question', key]
            folder = os.open(tmp, os.O_RDONLY)
            self.addCleanup(os.close, folder)
            fcntl.flock(folder, fcntl.LOCK_EX)
            with subprocess.Popen(command + ['--answer', 'First'], stderr=subprocess.PIPE) as writer:
                with self.assertRaises(subprocess.TimeoutExpired):
                    writer.wait(0.5)
                fcntl.flock(folder, fcntl.LOCK_UN)
                self.assertEqual(writer.wait(10), 0)
            subprocess.run(command + ['--fold', 'First'], check=True)
            subprocess.run(command + ['--answer', 'Second'], check=True)
            self.assertNotEqual(subprocess.run(command + ['--fold', 'First'], capture_output=True).returncode, 0)
            run(tmp, LEVEL, draft(r1='meets'))
            question = json.loads(path.read_text())['questions'][0]
            self.assertEqual((question['answer'], question['folded']), ('Second', 'First'))

    def test_bad_question_fields_leave_files_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run(tmp, LEVEL, draft(r1='meets'))
            good = json.loads((tmp / 'q.json').read_text())
            for field, value, message in (
                    ('status', 'closed', 'status other than open or retired'),
                    ('folded', 1, 'folded that is not true, false or text'),
                    ('items', 'Skills/1', 'items that are not a list of text'),
                    ('items', [1], 'items that are not a list of text')):
                state = json.loads(json.dumps(good))
                state['questions'][0][field] = value
                (tmp / 'q.json').write_text(json.dumps(state))
                before = (tmp / 'q.json').read_text(), (tmp / 'q.md').read_text()
                with self.assertRaises(SystemExit) as error:
                    run(tmp, LEVEL, draft(r1='meets'))
                self.assertIn(message, str(error.exception.code))
                self.assertNotIn('\n', str(error.exception.code))
                self.assertEqual(((tmp / 'q.json').read_text(),
                                  (tmp / 'q.md').read_text()), before)

    def test_folded_records_what_was_folded(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run(tmp, LEVEL, draft(r1='meets'))

            def answer_run(**fields):
                state = json.loads((tmp / 'q.json').read_text())
                state['questions'][0].update(fields)
                (tmp / 'q.json').write_text(json.dumps(state))
                run(tmp, LEVEL, draft(r1='meets'))
                state = json.loads((tmp / 'q.json').read_text())
                listed = (tmp / 'q.md').read_text().partition(
                    '## Answered, not yet folded')[2].split('\n## ')[0]
                return state['questions'][0], listed

            question, listed = answer_run(answer='first story')
            self.assertIn(question['id'], listed)
            question, listed = answer_run(folded=True)
            self.assertEqual((question['folded'], listed), ('first story', ''))
            question, listed = answer_run(answer='first story, now with a link')
            self.assertIn('now with a link', listed)

    def test_look_up_anywhere_in_an_answer_is_pending(self):
        level = interview.criteria(LEVEL)
        state = {}
        interview.update(state, interview.wanted(level, {}))
        question = state['questions'][0]
        question.update(answer='Led the guild for two years. Look up: the start date.',
                        folded='Led the guild.')
        rendered = interview.render(state, level)
        self.assertIn(question['id'], rendered.split('## Look-ups pending')[1])
        self.assertNotIn('## Answered', rendered)
        question['answer'] = 'Led the guild for two years. It started in March 2019.'
        rendered = interview.render(state, level)
        self.assertNotIn('## Look-ups pending', rendered)
        listed = rendered.split('## Answered, not yet folded')[1]
        self.assertIn('Led the guild for two years. It started in March 2019.', listed)

    def test_reopened_folded_question_is_asked_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            marked = draft(r1='exceeds', r2='exceeds') + (
                '\n## Skills\n\n### 1. Mentoring\n\n- Rating: exceeds.\n')
            marked = marked.replace('### 2. Widgets\n\n',
                                    '### 2. Widgets\n\n- Shipped it *(lead)*.\n')
            run(tmp, LEVEL, marked)
            state = json.loads((tmp / 'q.json').read_text())
            self.assertEqual(len(state['questions']), 1)
            state['questions'][0].update(answer='the release notes', folded=True)
            (tmp / 'q.json').write_text(json.dumps(state))
            run(tmp, LEVEL, marked.replace(' *(lead)*', ''))
            run(tmp, LEVEL, marked)
            question, = json.loads((tmp / 'q.json').read_text())['questions']
            self.assertEqual((question['status'], question['answer']), ('open', None))
            self.assertNotIn('folded', question)
            self.assertEqual(question['history'], [
                {'answer': 'the release notes', 'folded': 'the release notes'}])
            self.assertIn(question['id'], (tmp / 'q.md').read_text().split('## Leads')[1])

    def test_bold_next_steps(self):
        for line in ('- **Next step:** find notes', '- **Next step**: find notes',
                     '- next steps: find notes', '- **NEXT STEPS:** find notes'):
            text = draft(r2='meets').replace('- Rating', f'{line}\n- Rating')
            self.assertEqual(interview.ratings(text)[2],
                             {'Responsibilities/2': ['find notes']}, line)

    def test_next_steps_label_without_text_is_an_error(self):
        for line in ('- Next steps:', '- **Next steps:**'):
            text = draft(r2='meets').replace(
                '- Rating', f'{line}\n  - find notes\n- Rating')
            with self.assertRaises(ValueError) as error:
                interview.ratings(text)
            self.assertIn(line, str(error.exception))
            self.assertIn('"Next step: <text>"', str(error.exception))

    def test_next_step_is_only_a_label(self):
        text = draft(r2='meets').replace(
            '- Rating', '- Proposed the next step of the migration *(lead)*\n'
            '- At the review the next steps: were agreed.\n- Rating')
        _, leads, steps = interview.ratings(text)
        self.assertEqual(leads, {'Responsibilities/2': [
            'Proposed the next step of the migration']})
        self.assertEqual(steps, {})

    def test_other_headings_end_a_subsection(self):
        text = draft(r1='meets') + '\n### Appendix\n\n- Rating: exceeds\n'
        self.assertEqual(interview.ratings(text)[0], {'Responsibilities/1': 'meets'})
        for heading in ('### 2) B', '### 2 B', '### **2. B**'):
            with self.assertRaises(ValueError) as error:
                interview.ratings(draft(r1='meets') + f'\n{heading}\n- Rating: meets\n')
            self.assertIn(heading, str(error.exception))

    def test_headings_in_code_fences_are_text(self):
        text = ('## Responsibilities\n\n### 1. M\n\nExample:\n```\n## not a section\n'
                '### 2. Nor this\n```\n- Rating: meets\n')
        self.assertEqual(interview.ratings(text)[0], {'Responsibilities/1': 'meets'})

    def test_heading_ends_its_line(self):
        text = ('## Responsibilities\nIntro right under the heading.\n'
                '### 2. Widgets\nBuilt them.\n- Rating: meets\n')
        rated, _, _ = interview.ratings(text)
        self.assertEqual(rated, {'Responsibilities/2': 'meets'})

    def test_trailing_lead_marker(self):
        text = draft(r2='meets').replace(
            '- Rating', 'Ran the widget guild *(lead)*\n- Gave a talk *(lead)*.\n- Rating')
        _, leads, _ = interview.ratings(text)
        self.assertEqual(leads, {'Responsibilities/2': ['Ran the widget guild',
                                                        'Gave a talk.']})

    def test_mid_line_and_repeated_lead_markers(self):
        text = draft(r2='meets').replace(
            '- Rating', '- Built X *(lead)*, used by three teams.\n'
            '- **Adoption** *(lead)*: used by the X team.\n'
            'Ran release A *(lead)*. Ran release B *(lead)*. Next step: find notes.\n'
            '- Rating')
        _, leads, _ = interview.ratings(text)
        self.assertEqual(leads, {'Responsibilities/2': [
            'Built X, used by three teams.', '**Adoption**: used by the X team.',
            'Ran release A.', 'Ran release B.']})

    def test_rating_line_forms(self):
        for line in ('- **Rating:** exceeds', '* Rating: exceeds', '+ Rating: exceeds',
                     'Rating: exceeds', '- **Rating**: exceeds'):
            text = f'## Responsibilities\n\n### 1. M\n\nSome argument.\n{line}\n'
            self.assertEqual(interview.ratings(text)[0], {'Responsibilities/1': 'exceeds'},
                             line)

    def test_numbered_and_plus_items_start_new_lines(self):
        lines = interview.logical_lines('Argument.\n1. PR 12 merged\n2) Talk *(lead)*\n'
                                        '+ Other\n  wrapped')
        self.assertEqual(lines, ['Argument.', '1. PR 12 merged', '2) Talk *(lead)*',
                                 '+ Other wrapped'])

    def test_numbered_level_item_without_a_name_is_an_error(self):
        with self.assertRaises(ValueError) as error:
            interview.criteria('## R\n\n1. Mentoring: Coaches.\n2. Ships things.\n')
        self.assertIn('2. Ships things.', str(error.exception))
        self.assertEqual(interview.criteria('## R\n\n1) Mentoring: Coaches.\n'),
                         {'R/1': ('Mentoring', 'Coaches.')})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as exit_error:
                run(Path(tmp), '## R\n\n1. Ships things.\n', '## R\n')
            self.assertIn('Ships things', str(exit_error.exception.code))

    def test_subsection_without_a_rating_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            stderr = run(Path(tmp), LEVEL, draft(r1='meets').replace(
                '- Rating: meets.', '- **Rating:** meets\n\n### 2. Widgets\n\nNo rating.'))
        self.assertIn('Responsibilities/2 Widgets has no "Rating:" line', stderr)
        self.assertNotIn('Responsibilities/1 Mentoring has no', stderr)

    def test_emphasized_names_and_unindented_continuation(self):
        level = interview.criteria('## Skills\n\n1. **Design:** Leads design\nacross '
                                   'teams.\n2. **Review**: Reviews code.\n')
        self.assertEqual(level, {'Skills/1': ('Design', 'Leads design across teams.'),
                                 'Skills/2': ('Review', 'Reviews code.')})

    def test_leads_have_their_own_priority(self):
        text = draft(r1='exceeds').replace(
            '- Rating', '- *(lead)* Mentored a team.\n- Rating')
        level = interview.criteria(LEVEL)
        rated, leads, steps = interview.ratings(text)
        desired = interview.wanted(level, rated, leads, steps)
        mentoring = [value[:2] for value in desired.values()
                     if value[1] == ['Responsibilities/1']]
        self.assertEqual(mentoring, [('lead', ['Responsibilities/1'])])
        state = {}
        interview.update(state, desired)
        rendered = interview.render(state, level)
        leads_part = rendered.split('## Leads')[1].split('##')[0]
        self.assertIn('Mentored a team.', leads_part)

    def test_unmatched_draft_subsections_fail_and_missing_ones_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with self.assertRaises(SystemExit) as error:
                run(tmp, LEVEL, draft(r1='meets', r7='exceeds'))
            self.assertIn('Responsibilities/7', str(error.exception.code))
            self.assertFalse((tmp / 'q.json').exists())
            stderr = run(tmp, LEVEL, draft(r1='meets'))
            self.assertIn('Skills/1', stderr)
            self.assertIn('Responsibilities/2', stderr)

    def test_swapped_headings_fail(self):
        swapped = draft(r1='meets', r2='meets').replace('1. Mentoring', '1. X').replace(
            '2. Widgets', '2. Mentoring').replace('1. X', '1. Widgets')
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as error:
                run(Path(tmp), LEVEL, swapped)
            self.assertFalse((Path(tmp) / 'q.json').exists())
            message = str(error.exception.code)
            self.assertIn('Responsibilities/1 is "Widgets" in the draft, "Mentoring"', message)
            self.assertIn('Responsibilities/2 is "Mentoring" in the draft, "Widgets"', message)
            run(Path(tmp), LEVEL, draft(r1='meets').replace(
                '1. Mentoring', '1. **MENTORING**  '))
            run(Path(tmp), LEVEL, draft(r1='meets').replace(
                '1. Mentoring', '1. Mentoring: coaches engineers across teams'))
            with self.assertRaises(SystemExit):
                run(Path(tmp), LEVEL, draft(r1='meets').replace(
                    '1. Mentoring', '1. Mentoring Widgets'))

    def test_main_writes_state_and_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run(tmp, LEVEL, draft(r2='meets'))
            run(tmp, LEVEL, draft(r2='meets'))
            state = json.loads((tmp / 'q.json').read_text())
            self.assertEqual(state['runs'], 2)
            text = (tmp / 'q.md').read_text()
            self.assertIn('## Gaps', text)
            self.assertIn('## Stretch', text)
            self.assertIn('Responsibilities/1 Mentoring', text)
            self.assertEqual(text.count(interview.SOURCE), 1)
            self.assertIn('The next run rewrites this file', text)


if __name__ == '__main__':
    unittest.main()
