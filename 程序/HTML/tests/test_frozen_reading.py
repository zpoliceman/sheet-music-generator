"""共用拍位、真实乐句与翻页成本分别验收。"""
import unittest
from types import SimpleNamespace
from HTML.printing.performance import place_subdivisions
from frozen_phrase_reading import frozen_candidates, reading_gain

class SharedBeatColumns(unittest.TestCase):
    def test_crowded_beat_keeps_both_singers_and_tab_on_one_grid(self):
        voice=SimpleNamespace(attacks={0,480,960},main_x={0:0,480:1,960:2},bounds=[],separations=[(0,480,48.)])
        tab={'grips':[],'notes':[{'at':t,'string':2,'fret':10} for t in (0,240,480,960,1440)]}
        self.assertIsNone(place_subdivisions([voice,voice],tab,1920,480,.08,flexible=True))
        marks=place_subdivisions([voice,voice],tab,1920,480,.08,flexible=True,elastic=True)
        self.assertGreaterEqual(marks[480],47.7)
        self.assertEqual((marks[0],marks[1920]),(0,153.6))
        for t in (0,480,960,1440):self.assertGreaterEqual(marks[t+480]-marks[t],.55*38.4-.01)

class FrozenReading(unittest.TestCase):
    def test_short_fragment_or_large_jump(self):
        self.assertEqual(reading_gain(3,0,2,128,4),0)
        self.assertEqual(reading_gain(16,4,1,128,4),0)
        self.assertLess(reading_gain(8,80,4,128,4),0)
        self.assertGreater(reading_gain(12,4,3,48,4),0)
    def test_whole_verses_with_two_endings_and_changed_key(self):
        bars=[dict(start_tick=i*1920,end_tick=(i+1)*1920,start_seconds=i*2.,end_seconds=(i+1)*2.,meter=[4,4]) for i in range(30)]
        notes=[dict(start_tick=bars[i]['start_tick'],end_tick=bars[i+2]['end_tick'],line_index=n,role='main') for n,i in enumerate([0,3,6,9,15,18,21,24])]
        project={'accepted_vocal_project':{'quantized_notes':notes},'arrangements':{'guitar':{'notes':[{'start_tick':b['start_tick']} for b in bars]}}}
        source=list(range(30));source[15:27]=source[:12]
        hits=frozen_candidates(project,bars,source)
        self.assertTrue(any((c['first'],c['second'],c['length'],c['method'])==(1,16,12,'volta') for c in hits))
        changed=[('C' if i<15 else 'D',v) for i,v in enumerate(source)]
        self.assertEqual(frozen_candidates(project,bars,changed),[])

    def test_complete_instrumental_passages_preserve_the_ending(self):
        from frozen_phrase_reading import instrumental_candidates
        bars=[dict(start_tick=i*1920,end_tick=(i+1)*1920,start_seconds=2.*i,end_seconds=2.*i+2) for i in range(32)]
        def section(i,kind):return dict(kind=kind,start_tick=i*1920,end_tick=(i+12)*1920)
        p=dict(accepted_vocal_project={'quantized_notes':[]},shared_analysis={'sections':[section(0,'interlude'),section(16,'interlude')]},
               arrangements={'guitar':{'notes':[dict(start_tick=b['start_tick']) for b in bars]}})
        sig=list(range(32));sig[16:28]=sig[:12]
        self.assertEqual(instrumental_candidates(p,bars,sig)[0]['method'],'volta')
        p['shared_analysis']['sections'][1]['kind']='outro'
        self.assertEqual(instrumental_candidates(p,bars,sig),[])

    def test_vocal_row_spacing_uses_actual_text_width(self):
        from HTML.printing.notation import fits_vocal_ink
        def fixture(second):
            return SimpleNamespace(measure_boxes={1:{'x':0,'width':2400}},svg=lambda:
                '<svg xmlns="http://www.w3.org/2000/svg">'+''.join(
                f'<text x="{x}" y="114" font-size="28" text-anchor="middle">0</text>' for x in (100,second))+'</svg>')
        self.assertTrue(fits_vocal_ink(fixture(320)))
        self.assertFalse(fits_vocal_ink(fixture(110)))
