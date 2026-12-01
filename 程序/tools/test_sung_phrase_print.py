import unittest
from types import SimpleNamespace
from guitar_harmonic_rhythm import BarHarmony
from guitar_pop_chords import SpanIndex
from sung_phrase_returns import whole_phrase_candidates
from test_similar_accompaniment import fixture


def recorded_pair():
    project,bars=fixture()
    voice=project['accepted_vocal_project']
    voice.setdefault('notation',{})
    guitar=project['arrangements']['guitar']
    windows=[]
    for i,h in enumerate(guitar['readable_harmony']):
        chroma=[0.]*12
        chroma[h['root_pc']]=.7
        chroma[(h['root_pc']+7)%12]=.3
        windows.append({**h,'harmonic_mid_chroma':chroma})
    project['shared_analysis']['harmony_windows']=windows
    return project,bars


class ReturningPhrases(unittest.TestCase):
    def test_parallel_verse_words_and_different_plucks(self):
        p,b=recorded_pair()
        for i,c in enumerate(p['accepted_vocal_project']['lyrics']['characters']):c['text']=str(i)
        p['arrangements']['guitar']['fingering_diagrams']=[]
        p['arrangements']['guitar']['notes'][47]['end_tick']+=60
        candidates=whole_phrase_candidates(p,b)
        self.assertTrue(any(r['first']==1 and r['second']==7 and r['length']==6 for r in candidates))

    def test_short_fragment_and_transposition(self):
        p,b=recorded_pair()
        p['accepted_vocal_project']['notation']['key_segments']=[dict(start_tick=0,key='C'),dict(start_tick=b[6]['start_tick'],key='Db')]
        self.assertFalse(any(r['first']<=6<r['second'] for r in whole_phrase_candidates(p,b)))
        self.assertEqual(whole_phrase_candidates(p,b[:3]),[])


class HarmonicRhythm(unittest.TestCase):
    def rhythm(self,roots,cadence=False):
        rows=[dict(start_tick=i*480,end_tick=(i+1)*480,root_pc=r,quality='',bass_pc=r) for i,r in enumerate(roots)]
        bars=[dict(start_tick=0,end_tick=1920,meter=[4,4])]
        sections=[dict(kind='vocal',start_tick=-7680,end_tick=1920)] if cadence else []
        project=dict(arrangements={'guitar':{}},shared_analysis={'sections':sections})
        return BarHarmony(project,bars,rows,[],SimpleNamespace(windows=SpanIndex([]),select=lambda start,end,root,quality,bass,capo,following:(root,quality,bass,{})))

    def test_quarter_changes_removed_and_two_stable_halves_kept(self):
        result=self.rhythm([9,7,6,7])
        self.assertEqual(len(result.spans),1)
        self.assertEqual(result.target(1440)[2][0],7)
        self.assertFalse(self.rhythm([0,0,7,7]).spans)

    def test_three_chords_follow_cadence_and_allowed_beats(self):
        self.assertTrue(self.rhythm([0,0,7,5]).spans)
        self.assertTrue(self.rhythm([0,0,7,5],cadence=True).spans)
        self.assertFalse(self.rhythm([0,7,5,5],cadence=True).spans)
        self.assertEqual(len(self.rhythm([9,7,6,7],cadence=True).spans),1)


class PrintedSubdivisions(unittest.TestCase):
    def test_shared_positions_keep_beat_edges_and_give_a_short_rest_space(self):
        import sys
        from pathlib import Path
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'HTML'))
        from printing.subdivision_spacing import layout_tick, spread_subdivisions
        times={12:0,22:30,32:120,42:240,52:480}
        unit=dict(clock_points=times,time_duration=480,barline_ink=[],
                  bands={'voice1_note':{x:(-7.,8.) for x in times}})
        spread_subdivisions(unit,480)
        self.assertEqual(unit['source_clock_points'],times)
        self.assertEqual([layout_tick(unit,t) for t in (0,480)],[0,480])
        self.assertGreater(layout_tick(unit,30),60)
        self.assertEqual(unit['clock_points'][22],layout_tick(unit,30))
