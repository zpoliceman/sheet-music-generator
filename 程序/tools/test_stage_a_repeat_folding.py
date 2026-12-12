"""Validate edited repeats against the current visits, including reviewed picking and explicit alternatives."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

from frozen_phrase_reading import _printed_keys, performance_candidates, reconcile_harmony_candidates
from guitar_repeat_readability import expand_printed_bars, select_candidates
from guitar_repeat_variants import variant_pairs
from guitar_variable_repeat import measure_timeline
from harmony_v2_guitar import apply
from listening_meter_projection import project_score
from listening_score_decisions import apply_decisions
from regression_songs import SONGS
from test_harmony_v2_round1 import library_sources, load_source
from test_harmony_v2_round3 import fixture, note

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'HTML/scripts'))
from prepare_print_source import default_reading_route, retained_performance_groups


def two_visits():
    project = fixture(42)
    bars = measure_timeline(project)
    guitar = project['arrangements']['guitar']
    guitar['readable_harmony'] = []
    guitar['notes'] = []
    measures = []
    for b in bars:
        a,z = b['start_tick'],b['end_tick']
        guitar['readable_harmony'].append(dict(start_tick=a,end_tick=z,root_pc=0,quality='',bass_pc=0,name='C'))
        guitar['notes'].append(note(str(a),5,3,start=a,end=a+240,section='vocal'))
        measures.append(dict(events=[dict(at=0,end_at=z-a,capo=0,frets={'5':3})]))
    project['harmony_v2'] = dict(measures=measures)
    candidate, = performance_candidates([dict(starts=[0,21],length=20)],bars)
    return project,bars,candidate


class RepeatReconciliationTests(unittest.TestCase):
    def test_complete_verified_short_phrase_is_retained_but_never_created_by_trimming(self):
        project,bars,seed = two_visits()
        evidence = dict(seed['phrase_reuse_assessment'],basis='complete_vocal_phrases')
        short = dict(seed,length=6,last=27,phrase_reuse_assessment=evidence)
        self.assertEqual(reconcile_harmony_candidates(project,bars,[short]),[short])
        project['arrangements']['guitar']['readable_harmony'][21]['bass_pc']=7
        self.assertEqual(reconcile_harmony_candidates(project,bars,[short]),[])

    def test_edges_two_endings_and_reviewed_interior_alternative(self):
        project,bars,candidate = two_visits()
        guitar = project['arrangements']['guitar']
        for i in (21,40):
            guitar['readable_harmony'][i]['bass_pc']=7
        # A protected alternate pluck at the same attack must appear on the second TAB.
        guitar['notes'][24].update(locked=True,string=4,fret=2,pitch_midi=52)
        choices = reconcile_harmony_candidates(project,bars,[candidate])
        best, = select_candidates(choices,len(bars))
        self.assertEqual((best['first'],best['second'],best['length'],best['method']),(2,23,18,'volta'))
        self.assertEqual(variant_pairs(best),{(4,25)})
        self.assertGreaterEqual(best['second_ending_last'],41)
        self.assertTrue(any(not c.get('variant_bars') for c in choices))

    def test_locked_solo_and_crossing_sustain_stay_outside_shared_tab(self):
        project,bars,candidate = two_visits()
        guitar = project['arrangements']['guitar']
        guitar['notes'][21+8].update(role='instrumental_melody',string=4,fret=2,pitch_midi=52)
        guitar['notes'][21+19]['end_tick']=bars[21+19]['end_tick']+240
        choices = reconcile_harmony_candidates(project,bars,[candidate])
        self.assertEqual([(c['first'],c['length']) for c in choices],[(1,8),(10,10)])
        self.assertTrue(all(not c.get('variant_bars') for c in choices))

    def test_six_string_change_and_rebarred_seed_positions(self):
        project,bars,candidate = two_visits()
        event = project['harmony_v2']['measures'][30]['events'][0]
        event['frets']['1']=0
        best, = select_candidates(reconcile_harmony_candidates(project,bars,[candidate]),len(bars))
        self.assertEqual(variant_pairs(best),{(10,31)})
        group = dict(name='主歌',starts=[1,22],length=18)
        self.assertEqual(retained_performance_groups([group],bars,bars[1:]),
                         [dict(group,starts=[0,21])])

    def test_all_visits_are_checked_before_first_pass_copy(self):
        from shared_original_picking import apply_first_pass
        project,bars,_ = two_visits()
        measures = [dict(notes=[],grips=[]) for _ in bars]
        keys = _printed_keys(project,bars)
        keys[22] = ('different',)
        before=deepcopy(measures)
        groups,changes,_ = apply_first_pass(measures,bars,[dict(starts=[0,10,20],length=9)],printed_keys=keys)
        self.assertEqual((groups,changes,measures),([],[],before))


@unittest.skipUnless(SONGS, "未配置本机回归曲库")
class EditableSongRepeatTests(unittest.TestCase):
    def test_recovered_fold_body_and_every_shared_chord_and_grip(self):
        sources = library_sources()
        for case in ('eb_chorus', 'folded_verse', 'modulation', 'no_variants', 'reviewed_repeat'):
            with self.subTest(song=case):
                project, old = load_source(sources[SONGS[case]])
                previous = (project.get('guitar_performance_edition') or {}).get('groups', [])
                before = measure_timeline(project)
                project_score(project)
                apply_decisions(project)
                apply(project, repeat_plan=old)
                bars = measure_timeline(project)
                if previous:
                    previous = retained_performance_groups(previous, before, bars)
                form, plan = default_reading_route(project, old, previous)
                keys = _printed_keys(project, bars)
                shared = set()
                variants = set()
                if form:
                    for group in form['groups']:
                        a, *others = group['starts']
                        shared.update((a + i + 1, b + i + 1) for b in others for i in range(group['length']))
                else:
                    self.assertEqual(expand_printed_bars(plan), list(range(1, len(bars) + 1)))
                    for g in plan['repeat_groups']:
                        variants.update(variant_pairs(g))
                        shared.update((g['canonical_first'] + i, g['second_first'] + i) for i in range(g['length_bars']))
                for a, b in shared - variants:
                    self.assertEqual(keys[a - 1], keys[b - 1], (a, b))
                if case == 'eb_chorus':
                    self.assertIn((15, 39), shared)
                    self.assertIn((17, 41), variants)
                elif case == 'folded_verse':
                    self.assertGreaterEqual(len(shared - variants), 14)
                elif case == 'no_variants':
                    self.assertEqual(len(variants), 0)
                    self.assertTrue({(13 + i, 32 + i) for i in range(11)} <= shared)
                elif case == 'reviewed_repeat':
                    self.assertIsNotNone(form)
                    self.assertEqual(len(project['harmony_v2'].get('superseded_picking_reviews', [])), 1)
                    self.assertTrue({(5 + i, 34 + i) for i in range(7)} <= shared)
                    self.assertTrue({(17 + i, 47 + i) for i in range(8)} <= shared)
                    self.assertTrue({(17 + i, 67 + i) for i in range(8)} <= shared)
                else:
                    # The old verse crosses a new harmonic change here, including a different bass.
                    self.assertNotEqual(keys[10], keys[27])
                    self.assertNotIn((11, 28), shared - variants)


if __name__=='__main__':
    unittest.main()
