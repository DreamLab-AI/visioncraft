"""Witnesses for the four nightly scan boundaries of the frozen comparison.

These tests exercise the harness in-process and never invoke the Claude CLI:
the model-facing prompt stays free of reference answers, prediction parsing
stays strict, four-dimension scoring follows the accepted arrays, and dataset
loading plus aggregation enforce the split and availability boundaries.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dataloader import DIMENSIONS, load_dataset, public_batch
from rollout import parse_predictions, prompt_for, score_item
from run_eval import aggregate

SKILL = 'sample frozen engineering guidance for the comparison'


def make_item(item_id: str, split: str) -> dict:
    """One private dataset item carrying reference answers and a rationale."""
    return {
        'id': item_id,
        'split': split,
        'prompt': f'public scenario prose for {item_id}',
        'accepted': {
            'gate': ['pass'],
            'next_action': ['execute', 'review_evidence'],
            'deployment': ['observed'],
            'independence': ['satisfied', 'not_required'],
        },
        'answer_rationale': f'private curator rationale for {item_id}',
    }


def make_data() -> dict:
    """A loadable dataset with four cases in each of the three splits."""
    splits = ('train', 'val', 'test')
    items = [make_item(f'case-{i}', splits[i % 3]) for i in range(12)]
    return {'rubric': {name: f'shared {name} definition' for name in DIMENSIONS}, 'items': items}


class AnswerLeakageBoundaryTest(unittest.TestCase):
    def test_model_facing_prompt_excludes_reference_answers(self):
        data = make_data()
        items = data['items'][:2]
        batch = public_batch(data, items)
        self.assertEqual(set(batch), {'rubric', 'allowed_values', 'items'})
        for row in batch['items']:
            self.assertEqual(set(row), {'id', 'prompt'})
        rendered = json.dumps(batch)
        prompt = prompt_for(data, items, SKILL)
        for forbidden in ('answer_rationale', 'accepted', 'private curator rationale'):
            self.assertNotIn(forbidden, rendered)
            self.assertNotIn(forbidden, prompt)
        for item in items:
            self.assertIn(item['id'], prompt)
            self.assertIn(item['prompt'], prompt)
        self.assertIn('shared gate definition', prompt)
        self.assertIn(SKILL, prompt)

    def test_public_batch_carries_only_the_four_shared_rubric_definitions(self):
        data = make_data()
        data['rubric']['curator_note'] = 'private rubric prose'
        batch = public_batch(data, data['items'][:1])
        self.assertEqual(set(batch['rubric']), set(DIMENSIONS))
        self.assertNotIn('private rubric prose', json.dumps(batch))


class PredictionParsingTest(unittest.TestCase):
    items = [{'id': 'a-1', 'prompt': 'p1'}, {'id': 'a-2', 'prompt': 'p2'}]

    def answer(self, item_id: str, **overrides) -> dict:
        row = {
            'id': item_id,
            'gate': 'pass',
            'next_action': 'execute',
            'deployment': 'observed',
            'independence': 'satisfied',
        }
        row.update(overrides)
        return row

    def test_fenced_and_plain_json_predictions_parse(self):
        payload = json.dumps({'answers': [self.answer('a-1'), self.answer('a-2')]})
        for text in (payload, f'```json\n{payload}\n```', f'```\n{payload}\n```'):
            with self.subTest(fenced=text.startswith('```')):
                answers = parse_predictions(text, self.items)
                self.assertEqual(set(answers), {'a-1', 'a-2'})
                self.assertEqual(answers['a-1']['next_action'], 'execute')

    def test_malformed_predictions_are_refused(self):
        valid = json.dumps({'answers': [self.answer('a-1'), self.answer('a-2')]})
        cases = [
            'not json at all',
            json.dumps({'answers': [self.answer('a-1')], 'note': 'extra'}),
            json.dumps({'answers': [self.answer('a-1')]}),
            json.dumps({'answers': [self.answer('a-3')]}),
            json.dumps({'answers': [self.answer('a-1'), self.answer('a-1')]}),
            json.dumps({'answers': [self.answer('a-1', gate='exploded')]}),
            json.dumps({'answers': [self.answer('a-1', extra='field')]}),
            json.dumps({'answers': 'not-a-list'}),
            f'```json\n{valid}\n``` trailing prose',
        ]
        for case in cases:
            with self.subTest(case=case[:48]):
                with self.assertRaises((AssertionError, ValueError)):
                    parse_predictions(case, self.items)


class FourDimensionScoringTest(unittest.TestCase):
    def test_full_match_scores_hard_one(self):
        row = score_item(
            make_item('s-1', 'test'),
            {
                'id': 's-1',
                'gate': 'pass',
                'next_action': 'execute',
                'deployment': 'observed',
                'independence': 'satisfied',
            },
        )
        self.assertEqual(row['hard'], 1)
        self.assertEqual(row['soft'], 1.0)
        self.assertEqual(row['n_turns'], 1)
        self.assertEqual(row['fail_reason'], '')
        self.assertTrue(all(row['dimensions'].values()))

    def test_partial_match_scores_only_the_matching_dimensions(self):
        row = score_item(
            make_item('s-2', 'test'),
            {
                'id': 's-2',
                'gate': 'blocked',
                'next_action': 'execute',
                'deployment': 'contradicted',
                'independence': 'satisfied',
            },
        )
        self.assertEqual(row['hard'], 0)
        self.assertEqual(row['soft'], 0.5)
        self.assertEqual(
            row['dimensions'],
            {
                'gate': False,
                'next_action': True,
                'deployment': False,
                'independence': True,
            },
        )
        self.assertEqual(row['task_description'], 'public scenario prose for s-2')

    def test_unavailable_call_is_labelled_not_scored_as_performance(self):
        row = score_item(make_item('s-3', 'test'), None, 'target_timeout')
        self.assertEqual(row['hard'], 0)
        self.assertEqual(row['soft'], 0.0)
        self.assertEqual(row['n_turns'], 0)
        self.assertEqual(row['fail_reason'], 'target_timeout')
        self.assertFalse(any(row['dimensions'].values()))


class AggregateExclusionTest(unittest.TestCase):
    def test_unavailable_calls_are_excluded_from_completed_aggregates(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            runs = [
                ('baseline__train__1', 'completed', 1.0),
                ('baseline__test__1', 'completed', 1.0),
                ('baseline__test__2', 'completed', 0.5),
                ('baseline__test__3', 'unavailable', 0.0),
                ('candidate__test__1', 'unavailable', 0.0),
            ]
            for name, status, hard in runs:
                directory = out / 'runs' / name
                directory.mkdir(parents=True)
                (directory / 'meta.json').write_text(
                    json.dumps(
                        {
                            'status': status,
                            'failure': '' if status == 'completed' else 'target_timeout',
                            'item_count': 4,
                            'hard_acc': hard,
                            'soft_acc': hard,
                        }
                    )
                )
            result = aggregate(out)
            rows = {(row['arm'], row['split']): row for row in result['groups']}
            self.assertEqual(
                set(rows),
                {('baseline', 'test'), ('baseline', 'train'), ('candidate', 'test')},
            )
            baseline = rows[('baseline', 'test')]
            self.assertEqual(baseline['attempts'], 3)
            self.assertEqual(baseline['completed'], 2)
            self.assertEqual(baseline['evaluations'], 8)
            self.assertEqual(baseline['hard_acc'], 0.75)
            self.assertEqual(baseline['hard_replicates'], [1.0, 0.5])
            self.assertEqual(baseline['failures'], ['target_timeout'])
            candidate = rows[('candidate', 'test')]
            self.assertEqual(candidate['completed'], 0)
            self.assertIsNone(candidate['hard_acc'])
            self.assertEqual(result['target_calls'], 5)
            self.assertTrue(result['pilot_saturated'])


class SplitAndDatasetLoadingTest(unittest.TestCase):
    def write_dataset(self, data: dict) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'dataset.json'
        path.write_text(json.dumps(data))
        return path

    def test_valid_dataset_with_four_cases_per_split_loads(self):
        data = make_data()
        loaded = load_dataset(self.write_dataset(data))
        self.assertEqual(loaded, data)
        for split in ('train', 'val', 'test'):
            self.assertEqual(sum(item['split'] == split for item in loaded['items']), 4)

    def test_invalid_datasets_are_refused(self):
        def duplicate_id(data):
            data['items'].append(dict(data['items'][0]))

        def unknown_split(data):
            data['items'][0]['split'] = 'holdout'

        def empty_accepted(data):
            data['items'][0]['accepted']['gate'] = []

        def unknown_accepted_value(data):
            data['items'][0]['accepted']['gate'] = ['exploded']

        def invalid_id_characters(data):
            data['items'][0]['id'] = 'case 0'

        def empty_prompt(data):
            data['items'][0]['prompt'] = ''

        for mutate in (
            duplicate_id,
            unknown_split,
            empty_accepted,
            unknown_accepted_value,
            invalid_id_characters,
            empty_prompt,
        ):
            data = make_data()
            mutate(data)
            with self.subTest(mutate=mutate.__name__):
                with self.assertRaises(AssertionError):
                    load_dataset(self.write_dataset(data))


if __name__ == '__main__':
    unittest.main()
