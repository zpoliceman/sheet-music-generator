"""Regression tests for the meter listening export, independent of song titles."""
import unittest
from listening_clock_queue import pending
from listening_meter_projection import grid_id
from listening_reviewed_bars import notation_map, remap_edition

class ReviewedBarTests(unittest.TestCase):
    def test_compressed_span_keeps_every_attack_and_valid_note_values(self):
        a,b=notation_map([0,2880,4800],[0,1920,3840],[0,120,240,300,360,480,2400,2700,2880,3000])
        self.assertEqual(b[a.index(2880)],1920)
        self.assertEqual(b[-1],3840)
        self.assertEqual(len(b),len(set(b)))
        self.assertTrue(all(x%15==0 for x in b))

    def test_rebar_preserves_selected_guitar_string_and_repeat_visit(self):
        old=[dict(start_tick=i*1920,end_tick=(i+1)*1920) for i in range(5)]
        form=dict(groups=[dict(starts=[2,3],length=1,name='段')],measures=[dict(notes=[],grips=[],editable=False) for _ in old])
        form['measures'][0]['notes']=[dict(at=1200,length=240,pitch=64,string=2,fret=5,velocity=72)]
        remap_edition(form,old,[0,960,3840,5760,7680],[0,960,3840,5760,7680],lambda t:t,[0,1,2,3])
        self.assertEqual(form['measures'][1]['notes'],[dict(at=240,length=240,pitch=64,string=2,fret=5,velocity=72)])
        visits=[n for r in form['route'] for b in [form['blocks'][r['block']]] for n in range(b['starts'][r['visit']],b['starts'][r['visit']]+b['length'])]
        self.assertEqual(visits,[0,1,2,3])

    def test_checked_clock_receipt_survives_only_its_own_print_projection(self):
        r=[dict(start_tick=0,start_seconds=0,meter=[4,4])]
        v=dict(inputs=dict(mix_audio_sha256='x'),timing=dict(measure_timeline=r,listening_projection=dict(input_grid='old',output_grid=grid_id(r)),source_rhythm_review=dict(issues=[dict(start_seconds=3,end_seconds=4)])))
        receipts={'x':dict(grid_sha256='old',flagged=[[1,2]],settled=[[1,2]])}
        self.assertEqual(pending(v,receipts)['remaining_ranges'],[])
        v['timing']['listening_projection']['output_grid']='different'
        self.assertEqual(pending(v,receipts)['remaining_ranges'],[[3,4]])

if __name__=='__main__':unittest.main()
