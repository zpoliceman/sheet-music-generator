"""Three-beat coverage and same-string transitions at vocal boundaries."""
import unittest
from copy import deepcopy
from test_meter_hypotheses import observations
from source_meter_hypotheses import apply_comparison
from continuous_accompaniment_seed import release_vocal_tails_at_lead
from source_meter_sequence import VECTOR_KEYS
import numpy as np


class TripleCoverage(unittest.TestCase):
    def test_triple_uses_its_own_downbeats_and_keeps_history(self):
        a = observations(3, 96)
        time = a['accompaniment_times']
        signal = a['accompaniment_novelty']
        tracks = {'bass': dict(times=time, novelty=signal, rms=np.ones_like(time),
                               onset_low=signal, onset_high=signal)}
        for i, key in enumerate(VECTOR_KEYS):
            tracks['bass'][key] = ((time // 1.5) % 12 == i).astype(float)
        warning = {'kind':'source_window_unresolved','reasons':['model_groups_fall_outside_first_and_third']}
        p = dict(effective_source_clock={'nominal_period_seconds': .5}, joint_rhythm={},
                 notation_level={'status':'selected'}, issues=[warning],
                 coverage=dict(issues=[warning], full_audio_duration_seconds=96.))
        result = apply_comparison(p, a, coverage_tracks=tracks)
        self.assertEqual(result['selected_meter'], [3, 4])
        self.assertEqual(result['joint_rhythm']['legacy_four_beat_coverage'], p['coverage'])
        self.assertEqual(result['coverage']['issues'], [])
        self.assertEqual(result['issues'], [])
        for w in result['coverage']['windows']:
            self.assertEqual(w['model']['f1'], w['group_f1'])
            self.assertGreater(w['group_f1'], .9)
        self.assertEqual(apply_comparison(p,a,legacy=True)['issues'], [warning])


class EntryRelease(unittest.TestCase):
    def setUp(self):
        self.song = dict(sections=[dict(kind='vocal',start_tick=0,end_tick=1000),
                                   dict(kind='interlude',start_tick=1000,end_tick=2880)])
        self.tail = dict(id='h',section='vocal',role='harmony',string=2,fret=3,
                         onset_origin='observed',start_tick=960,end_tick=1200)
        self.lead = dict(id='m',section='interlude',role='instrumental_melody',string=2,fret=3,
                         source_melody_id='source',start_tick=1080,end_tick=1680)

    def test_release_only_automatic_tail_at_next_attack(self):
        g = dict(notes=deepcopy([self.lead,self.tail]))
        release_vocal_tails_at_lead(self.song,g)
        self.assertEqual(g['notes'], [self.lead,dict(self.tail,end_tick=1080)])
        self.assertEqual(g['instrumental_entry_releases'][0]['old_end_tick'], 1200)
        self.assertEqual(g['instrumental_entry_releases'][0]['next_source_note_id'], 'm')

    def test_other_strings_short_locked_and_independent_notes_stay_intact(self):
        for change in [dict(string=1),dict(start_tick=970),dict(end_tick=1080),dict(locked=True),
                       dict(source_melody_id='protected'),dict(voice_realization_group='group')]:
            g = dict(notes=[dict(self.tail,**change),self.lead])
            before = deepcopy(g)
            release_vocal_tails_at_lead(self.song,g)
            self.assertEqual(g,before)
