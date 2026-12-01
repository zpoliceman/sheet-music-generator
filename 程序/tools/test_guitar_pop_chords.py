"""Frequency gates are indexed by the printed shape; contexts are synthetic and transposable."""
import unittest
from copy import deepcopy

from guitar_pop_chords import ChordPolicy, count, select_progression, split_capo_spans
from guitar_pop_arrangement import project_notes


def project(melody=(), pcs=(), capo=0):
    def note(t, e, p):
        return dict(start_tick=t,end_tick=e,pitch_midi=p,lyric_index=0)
    chroma=[float(v in pcs)/max(1,len(pcs)) for v in range(12)]
    return dict(shared_analysis={'harmony_windows':[dict(start_tick=0,end_tick=960,
                chroma=chroma,bass_chroma=chroma,key={'mode':'major','tonic_pc':0})]},
                accepted_vocal_project={'quantized_notes':[note(*m) for m in melody]},
                arrangements={'guitar':{'notes':[],'configuration':{'capo_fret':capo}}})


class SurveyTests(unittest.TestCase):
    def test_chord_placement_uses_the_meter_and_full_phrase(self):
        from guitar_harmonic_rhythm import BarHarmony
        cases = [
            (4, [0, 1], [0, 7], False, True),
            (4, [0, 2], [0, 7], False, False),
            (4, [0, 3], [0, 7], False, False),
            (4, [0, 1, 2], [0, 5, 7], True, False),
            (4, [0, 1, 2], [0, 5, 7], False, True),
            (3, [0, 1, 2], [0, 7, 0], True, True),
            (3, [0, 1, 2], [0, 5, 7], True, False),
        ]
        for beats, offsets, roots, cadence, simplify in cases:
            with self.subTest(beats=beats, offsets=offsets, roots=roots, cadence=cadence):
                p = project()
                start = 480 * beats * 4
                end = start + 480 * beats
                if cadence:
                    p['shared_analysis']['sections'] = [dict(kind='vocal', start_tick=0, end_tick=end)]
                rows = [dict(start_tick=start+480*a, end_tick=start+480*b,
                             root_pc=r, quality='', bass_pc=r)
                        for a, b, r in zip(offsets, offsets[1:]+[beats], roots)]
                rhythm = BarHarmony(p, [dict(start_tick=start, end_tick=end, meter=[beats,4])],
                                    rows, [], ChordPolicy(p))
                self.assertEqual(bool(rhythm.spans), simplify)

    def test_colour_simplification_exposes_a_three_beat_passing_return(self):
        from guitar_harmonic_rhythm import BarHarmony
        p = project()
        p['shared_analysis']['sections'] = [dict(kind='vocal', start_tick=0, end_tick=6840)]
        bars = [dict(start_tick=5760, end_tick=7200, meter=[3,4])]
        rows = [dict(start_tick=5760+i*480,end_tick=6240+i*480,
                     root_pc=r,quality=q,bass_pc=r)
                for i,(r,q) in enumerate([(4,'sus4'), (9,'sus2'), (4,'m')])]
        from unittest.mock import Mock
        policy = Mock(windows=ChordPolicy(p).windows)
        policy.select.side_effect = lambda a,b,r,q,low,capo,nx: (r,'m' if r==4 else '',low,{})
        plan = BarHarmony(p,bars,rows,[],policy)
        self.assertEqual(plan.spans, [(5760,7200,(4,'m',4))])

    def test_filtering_does_not_introduce_a_half_bar_change(self):
        from guitar_harmonic_rhythm import BarHarmony
        from unittest.mock import Mock
        p = project()
        rows = [dict(start_tick=i*480,end_tick=(i+1)*480,root_pc=r,quality=q,bass_pc=r)
                for i,(r,q) in enumerate([(0,'sus4'),(0,''),(7,'sus2'),(7,'')])]
        policy = Mock(windows=ChordPolicy(p).windows)
        policy.select.side_effect = lambda a,b,r,q,low,capo,nx: (r,'',low,{})
        plan = BarHarmony(p,[dict(start_tick=0,end_tick=1920,meter=[4,4])],rows,[],policy)
        self.assertEqual([(a,b) for a,b,_ in plan.spans], [(0,1920)])

    def test_adjacent_equal_labels_can_print_different_colours(self):
        from guitar_harmonic_rhythm import BarHarmony
        from unittest.mock import Mock
        p = project()
        rows = [dict(start_tick=a,end_tick=b,root_pc=0,quality=q,bass_pc=0)
                for a,b,q in [(0,480,'add9'),(480,1440,'add9'),(1440,1920,'')]]
        policy = Mock(windows=ChordPolicy(p).windows)
        policy.select.side_effect = lambda a,b,r,q,low,capo,nx: (r,'add9' if a==480 else '',low,{})
        plan = BarHarmony(p,[dict(start_tick=0,end_tick=1920,meter=[4,4])],rows,[],policy)
        self.assertEqual([(a,b) for a,b,_ in plan.spans], [(0,1920)])

    def test_table_uses_exact_number_of_songs_and_capo_shape(self):
        self.assertEqual(count(8,'',1),69)  # sounding Ab, fingered G
        self.assertEqual(count(2,'m7',0),20)
        self.assertEqual(count(2,'7',0),8)
        self.assertEqual(count(11,'m7',0),19)
        self.assertEqual(count(4,'7',0),7)
        self.assertEqual(count(0,'m7',0),0)

    def test_twenty_songs_is_already_preferred_and_inversions_share_entry(self):
        rule=ChordPolicy(project())
        self.assertEqual(rule.select(0,480,2,'m7',5,0)[:3],(2,'m7',5))
        self.assertEqual(rule.select(0,480,8,'',0,1)[:3],(8,'',0))

    def test_a_capo_change_splits_only_the_crossing_span(self):
        guitar={'configuration':{'capo_segments':[{'start_tick':0,'capo_fret':0},{'start_tick':480,'capo_fret':1}]}}
        rows=[dict(id='h1',start_tick=0,end_tick=960),dict(id='h2',start_tick=960,end_tick=1920)]
        parts=split_capo_spans(rows,guitar)
        self.assertEqual([(r['start_tick'],r['end_tick']) for r in parts],[(0,480),(480,960),(960,1920)])
        self.assertEqual(len({r['id'] for r in parts}),3)
        self.assertEqual(rows[0]['end_tick'],960)
        self.assertEqual(count(8,'',0),5)
        self.assertEqual(count(8,'',1),69)

    def test_low_frequency_seventh_requires_sustained_melody_and_accompaniment(self):
        for melody,pcs,retain in [([(0,480,62)],[2,4,8],True), ([(0,60,62)],[2,4,8],False),
                                   ([(0,480,62)],[4,8],False)]:
            r,q,_,_=ChordPolicy(project(melody,pcs)).select(0,480,4,'7',4,0)
            self.assertEqual((r,q)==(4,'7'),retain)

    def test_zero_songs_always_excluded_even_with_a_seventh_in_the_melody(self):
        rule=ChordPolicy(project([(0,480,70)],[0,3,7,10]))
        r,q,_,_=rule.select(0,480,0,'m7',0,0)
        self.assertNotEqual((r,q),(0,'m7'))
        self.assertGreaterEqual(count(r,q,0),8)

    def test_suspension_and_added_ninth_require_melody_and_resolution(self):
        for q,pc,next_pc,pcs in [('sus4',5,4,[0,5,7]),('add9',2,4,[0,2,4,7])]:
            for d,following,retain in [(480,(0,''),True),(60,(0,''),False),(480,None,False)]:
                policy=ChordPolicy(project([(0,d,60+pc),(480,960,60+next_pc)],pcs))
                self.assertEqual(policy.select(0,480,0,q,0,0,following)[1]==q,retain)
        silent=ChordPolicy(project([(0,480,62),(480,960,64)],[0,2,7]))
        self.assertNotEqual(silent.select(0,480,0,'add9',0,0,(0,''))[1],'add9')

    def test_colour_does_not_survive_an_unrelated_later_step(self):
        rule=ChordPolicy(project([(0,260,65),(270,470,67),(480,960,64)],[0,5,7]))
        self.assertNotEqual(rule.select(0,480,0,'sus4',0,0,(0,''))[1],'sus4')
        rule=ChordPolicy(project([(0,480,65),(480,960,67)],[0,5,7]))
        self.assertNotEqual(rule.select(0,480,0,'sus4',0,0,(0,'sus4'))[1],'sus4')

    def test_under_ten_cannot_be_introduced_as_a_substitution(self):
        rule=ChordPolicy(project())
        for root in range(12):
            for q in ('aug','dim7','7sus4','m7b5','6','9'):
                r,choice,_,_=rule.select(0,480,root,q,root,0)
                self.assertGreaterEqual(count(r,choice,0),8)

    def test_prior_keeps_raw_recognition_evidence(self):
        p=project(capo=1);old=deepcopy(p)
        chord=dict(start_tick=0,end_tick=480,root_pc=1,quality='m7',bass_pc=1,name='C#m7',key={})
        revised=select_progression(p,[chord])
        self.assertEqual(chord['quality'],'m7')
        self.assertEqual(p,old)
        self.assertNotEqual(revised[0]['quality'],'m7')

    def test_tab_moves_only_accompaniment_and_keeps_chosen_right_hand(self):
        ns=[dict(start_tick=0,end_tick=480,id='lead',role='instrumental_melody',string=1,fret=1,pitch_midi=65),
            dict(start_tick=0,end_tick=240,id='picked',role='harmony',string=2,fret=0,pitch_midi=59)]
        before=deepcopy(ns)
        grip={'root':0,'quality':'','bass':0,'capo':0,'frets':{'2':1}}
        self.assertEqual(project_notes(ns,[(0,480,grip)],lambda _:0,set()),1)
        self.assertEqual(ns[0],before[0]);self.assertEqual(ns[1]['pitch_midi'],60)
        self.assertEqual((ns[1]['string'],ns[1]['start_tick'],ns[1]['end_tick']),(2,0,240))

if __name__=='__main__':
    unittest.main()
