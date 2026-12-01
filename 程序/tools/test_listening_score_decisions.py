"""Regression cases for applying source-bound listening answers to score events."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from listening_score_decisions import apply_decisions


def recording():
    texts = ['我', '们', '忘']
    events = []
    notes = []
    chars = []
    for i, (text, start, duration) in enumerate(zip(texts, [0, 120, 240], [120, 120, 240])):
        notes.append(dict(id=f'n{i}', pitch_midi=60, lyric_index=i))
        events.append(dict(id=f'e{i}', piece_id=f'n{i}', start_tick=start,
                           offset_ticks=start, duration_ticks=duration, pitch_midi=60,
                           measure=1, grace=False, ties=[], lyric_index=i,
                           lyric={'text': text, 'character_index': i}))
        chars.append(dict(index=i, text=text, line_index=0, start_seconds=[0, .2, .4][i]))
    vocal = dict(inputs={'mix_audio_sha256': 'mix', 'notes_sha256': 'notes'},
                 lyrics={'characters': chars}, events=events, quantized_notes=notes,
                 timing={}, statistics={'bar_ticks': 1920},
                 lyric_mapping={'mapping': [{'character_index': i, 'event_ids': [f'e{i}']} for i in range(3)]})
    return {'accepted_vocal_project': vocal}


def rule(kind, pieces, **fields):
    return {'mix': {'notes_sha256': 'notes', 'edits': [dict(
        kind=kind, pieces=[f'n{i}' for i in pieces], owners=pieces, pitches=[60]*len(pieces), **fields)]}}


class ListeningScoreTests(unittest.TestCase):
    def setUp(self):
        self.project = recording()
        self.vocal = self.project['accepted_vocal_project']
        clock = patch('accompaniment_analysis.SongClock').start()
        self.addCleanup(patch.stopall)
        clock.return_value.quantize.return_value = 420

    def test_adjacent_syllables_on_one_pitch_have_an_explicit_arc_origin(self):
        rules = rule('sustained_transition', [0, 1])
        self.assertTrue(apply_decisions(self.project, rules))
        first, second, _ = self.vocal['events']
        self.assertEqual((first['ties'], second['ties']), (['start'], ['stop']))
        self.assertEqual(second['tie_from_event_id'], first['id'])
        self.assertFalse(apply_decisions(self.project, rules))
        self.assertEqual([e['lyric']['text'] for e in self.vocal['events']], ['我','们','忘'])

    def test_cannot_tie_over_a_gap(self):
        self.vocal['events'][0]['duration_ticks'] -= 30
        with self.assertRaises(ValueError):
            apply_decisions(self.project, rule('sustained_transition', [0, 1]))

    def test_word_boundary_keeps_time_pitch_and_exact_word_sequence(self):
        rules = rule('lyric_boundary', [1, 2], words=['我','们','忘'])
        self.assertTrue(apply_decisions(self.project, rules))
        ev = self.vocal['events']
        self.assertEqual([e['duration_ticks'] for e in ev], [120,120,180,60])
        self.assertEqual([e['lyric']['text'] for e in ev], ['我',None,'们','忘'])
        self.assertEqual([e['start_tick'] for e in ev], [0,120,240,420])
        self.assertEqual((ev[-2]['ties'], ev[-1]['ties']), (['start'], ['stop']))
        self.assertEqual(set(e['pitch_midi'] for e in ev), {60})
        self.assertFalse(apply_decisions(self.project, rules))

    def test_recognized_pitch_reaches_note_and_print_event_only(self):
        rules = rule('recognized_pitch', [1], target=59)
        self.assertTrue(apply_decisions(self.project, rules))
        for key in ('events', 'quantized_notes'):
            self.assertEqual([e['pitch_midi'] for e in self.vocal[key]], [60,59,60])

    def test_different_transcription_or_recording_cannot_inherit_decision(self):
        rules = rule('recognized_pitch', [1], target=59)
        for inputs in [dict(mix_audio_sha256='other',notes_sha256='notes'),
                       dict(mix_audio_sha256='mix',notes_sha256='other')]:
            self.vocal['inputs'] = inputs
            old = deepcopy(self.project)
            self.assertFalse(apply_decisions(self.project, rules))
            self.assertEqual(self.project, old)
