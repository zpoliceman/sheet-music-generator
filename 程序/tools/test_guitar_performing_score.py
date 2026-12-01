import unittest

from guitar_song_form import reading_blocks, lyric_refrain
from guitar_stage_grips import shape, choose, revoice
from guitar_performing_score import build
from accompaniment_arrange import TUNING


class PerformingScoreTests(unittest.TestCase):
    def test_open_seventh_plays_the_same_four_pitches(self):
        h=shape(2,'7',2,2)
        self.assertEqual([h['frets'].get(str(s),-1) for s in range(6,0,-1)],[-1,3,2,3,1,0])
        notes=[dict(start_tick=240*i,end_tick=240*(i+1),string=string,pitch_midi=pitch+2)
               for i,(string,pitch) in enumerate([(5,48),(2,64),(3,58),(4,55)])]
        result=revoice(notes,h)
        self.assertEqual([TUNING[n['string']]+2+n['fret'] for n in result],[n['pitch_midi'] for n in notes])
        self.assertEqual(result[-1]['fret'],0)

    def test_three_recorded_major_beats_and_sustained_third(self):
        bass=[0.]*12;bass[8]=1.
        windows=[{'selected':{'name':'E','root_pc':4,'quality':''},'bass_chroma':bass}]*3
        choice=choose([{'root_pc':8,'bass_pc':8,'quality':'aug','name':'G#aug'}],windows,2,{})
        self.assertEqual(choice['name'],'D/F♯')
        self.assertEqual((TUNING[choice['low']]+2+choice['frets'][str(choice['low'])])%12,8)

    def test_unplayed_ninth_does_not_force_instrumental_hand_shape(self):
        chosen=choose([{'root_pc':9,'bass_pc':9,'quality':'madd9','name':'Amadd9'}],[],2,{9:1,0:1,4:1},True)
        self.assertEqual(chosen['name'],'Gm')

    def test_return_through_both_endings_and_a_shared_tail(self):
        groups=[dict(name='主歌',starts=[2,11],length=3),dict(name='副歌',starts=[6,15,24],length=3),
                dict(name='副歌后半',starts=[18,27],length=2)]
        blocks,route=reading_blocks(31,groups)
        result=[]
        for r in route:
            b=blocks[r['block']];start=b['starts'][r['visit']]
            result.extend(range(start,start+b['length']))
        self.assertEqual(result,list(range(31)))
        self.assertEqual(sum(b['length'] for b in blocks),20)

    def test_shared_guitar_copies_all_first_pass_changes_including_inversions(self):
        from copy import deepcopy
        from shared_original_picking import apply_first_pass
        bars=[dict(start_tick=i*1920,end_tick=(i+1)*1920,meter=[4,4]) for i in range(20)]
        def measure(chord,string):
            return dict(notes=[dict(at=0,length=480,string=string,fret=0)],
                        grips=[dict(at=0,grip=chord)],editable=True)
        measures=[measure('C',5) for _ in bars]
        measures[4]['grips'].append(dict(at=960,grip='D7'))
        measures[14]=measure('C',6)
        measures[14]['grips'].extend([dict(at=960,grip='D7/C'),dict(at=1440,grip='D7')])
        measures[9]=measure('Am',5)
        before=deepcopy(measures)
        group=dict(starts=[1,11],length=8)
        groups,changes,releases=apply_first_pass(measures,bars,[group])
        self.assertEqual(groups,[group])
        self.assertEqual(measures[11:19],before[1:9])
        self.assertEqual(measures[:11],before[:11])
        self.assertEqual(measures[19:],before[19:])
        self.assertEqual(changes,[dict(measure=15,from_measure=5)])
        self.assertEqual(releases,[])

    def test_no_rearrangement_without_evidence_or_for_manual_selection(self):
        self.assertIsNone(build({}))
        project={'arrangements':{'guitar':{'selected_pattern_actions':[1]}},
                 'accepted_vocal_project':{'lyrics':{'characters':[1]},'events':[1]},
                 'shared_analysis':{'harmony_windows':[{'harmonic_mid_chroma':[0.]*12}]}}
        self.assertIsNone(build(project))
        self.assertEqual(lyric_refrain([dict(words='我的歌'),dict(words='唱了一遍')]),([],0))

