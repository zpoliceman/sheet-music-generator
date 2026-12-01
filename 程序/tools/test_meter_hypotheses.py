import unittest,sys
from pathlib import Path
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parent))
from source_meter_hypotheses import compare_meters,require_meter_resolution,decode_candidate
from first_generation_source import make_source_clock
from source_timing_reviewed_clock import make_timeline
from score_export import TempoMap


def observations(count,seconds=100):
    frames=seconds*50;bp=np.full(frames,.01);dp=np.full(frames,.001);novelty=np.zeros(frames)
    times=np.arange(0,seconds,.5)
    for i,t in enumerate(times):
        f=round(t*50);bp[f]=.98;dp[f]=.95 if i%count==0 else .005;novelty[f]=1 if i%count==0 else .05
    logit=lambda x:np.log(x/(1-x))
    return {'beats':times,'beat_logits':logit(bp),'downbeat_logits':logit(dp),
            'accompaniment_times':np.arange(frames)/50,'accompaniment_novelty':novelty,'accompaniment_onset_low':novelty}


class MeterTests(unittest.TestCase):
    def test_reviewed_six_beat_bar_can_start_on_either_group_of_three(self):
        from listening_reviews import reviewed_clock
        rows=[dict(number=i+1,meter=[3,4],pickup=False,start_seconds=i*1.5,end_seconds=(i+1)*1.5,
                   start_tick=i*1440,end_tick=(i+1)*1440) for i in range(6)]
        original={'measure_timeline':rows,'knots':[dict(seconds=i/2,quarter=i) for i in range(19)]}
        for first in (0,1):
            start,end=rows[first]['start_seconds'],rows[first+4]['start_seconds']
            result=reviewed_clock(original,[dict(start=start,end=end,meter=[6,8])])
            revised=result['measure_timeline']
            self.assertEqual([r['start_seconds'] for r in revised if r['meter']==[6,8]],[start,start+3])
            self.assertEqual([r['start_seconds'] for r in revised if r['start_seconds']>=end],
                             [r['start_seconds'] for r in rows if r['start_seconds']>=end])
            self.assertEqual([b['beat'] for b in result['beats'] if start<=b['seconds']<end],list(range(1,7))*2)
        self.assertTrue(all(r['meter']==[3,4] for r in original['measure_timeline']))

    def test_reviewed_word_uses_bar_start_without_changing_its_recorded_onset(self):
        from listening_reviews import align_reviewed_words
        notes=[dict(start_tick=0,end_tick=570,lyric_index=0),
               dict(start_tick=600,end_tick=960,lyric_index=1,start_seconds=1.08)]
        voice={'quantized_notes':notes,'lyrics':{'characters':[dict(index=1,text='你',start_seconds=1.07)]}}
        align_reviewed_words(voice,[dict(start_seconds=1.,start_tick=480)],[dict(word_heads=[[1.,'你']])])
        self.assertEqual((notes[0]['end_tick'],notes[1]['start_tick'],notes[1]['start_seconds']),(480,480,1.08))

    def test_three_beat_picking_pattern_leaves_existing_four_beat_bar_intact(self):
        from guitar_section_patterns import _editable_bars
        from unittest.mock import patch
        timeline=[dict(number=1,start_tick=0,end_tick=1920,pickup=False,meter=[4,4])]
        project={'accepted_vocal_project':{'timing':{'meter':[3,4],'measure_timeline':timeline}},
                 'arrangements':{'guitar':{'notes':[]}}}
        with patch('guitar_section_patterns.SourceEvidence'):
            selected,exceptions=_editable_bars(project,[{'measures':[1]}])
        self.assertFalse(selected)
        self.assertEqual(exceptions[0]['reason'],'local_meter_change')

    def test_export_checks_the_written_meter_even_when_bar_length_matches(self):
        from export_timing_revision import inspect_xml
        from xml.etree import ElementTree as ET
        xml=ET.fromstring('<score><part><measure><attributes><time><beats>3</beats><beat-type>4</beat-type></time></attributes><forward><duration>1440</duration></forward></measure></part></score>')
        timeline=[dict(number=1,start_tick=0,end_tick=1440,meter=[6,8])]
        self.assertEqual(inspect_xml(xml,timeline)['errors'],['measure_meter_1'])
        xml.find('.//beats').text='6'
        xml.find('.//beat-type').text='8'
        self.assertTrue(inspect_xml(xml,timeline)['valid'])

    def test_sparse_windows_compare_the_same_part_of_the_song(self):
        from source_meter_hypotheses import paired_windows
        three = [{'start_seconds': t} for t in (0, 48, 72)]
        four = [{'start_seconds': t} for t in (0, 24, 72)]
        self.assertEqual(paired_windows(three, four, 2), [(three[0],four[0]), (three[2],four[2])])
        self.assertEqual(paired_windows(three, four, 1), list(zip(three, four)))

    def test_three_patterns_complete_exactly_one_three_beat_bar(self):
        from guitar_section_patterns import PATTERNS
        found=[p for key,p in PATTERNS.items() if '3_4_' in key]
        self.assertGreater(len(found),2)
        self.assertTrue(all(len(p['tokens'])*p['step']==1440 for p in found))
        self.assertEqual(PATTERNS['arp_4_4_up']['tokens'],['B','3','2','1','B','3','2','1'])
    def test_four_only_user_pattern_cannot_replace_triple_arrangement(self):
        from guitar_pattern_selection import normalize_plan
        with self.assertRaises(ValueError):
            normalize_plan({'default':{'id':'arp_4_4_up'}},{'accepted_vocal_project':{'timing':{'meter':[3,4]}}})
    def test_three_selected_without_title_or_user_label(self):
        r=compare_meters(observations(3),.5);self.assertEqual(r['selected_meter'],[3,4]);self.assertEqual(r['status'],'selected')
    def test_four_remains_four(self):
        r=compare_meters(observations(4),.5);self.assertEqual(r['selected_meter'],[4,4])
    def test_weak_ambiguous_audio_does_not_default_to_four(self):
        a=observations(3);a['downbeat_logits']=np.full_like(a['downbeat_logits'],-5.);a['accompaniment_novelty']*=0;a['accompaniment_onset_low']*=0
        r=compare_meters(a,.5);self.assertIsNone(r['selected_meter'])
        with self.assertRaises(ValueError):require_meter_resolution({'meter_hypotheses':r})
    def test_review_option_cannot_project_unresolved_meter(self):
        with self.assertRaises(ValueError):make_source_clock({'meter_hypotheses':{'status':'needs_review'}},allow_review=True)
    def test_three_timeline_and_pickup(self):
        b=[{'seconds':i*.5,'beat':(i+1)%3+1} for i in range(9)];m=TempoMap([{'quarter':i,'seconds':v['seconds']} for i,v in enumerate(b)])
        r=make_timeline(b,m,nominal_meter=(3,4));self.assertTrue(r[0]['pickup']);self.assertEqual(r[0]['meter'],[3,4]);self.assertEqual(r[1]['end_tick']-r[1]['start_tick'],1440)
    def test_three_source_clock_tail_closes_at_three(self):
        c=decode_candidate(observations(3),.5,3)
        d={'status':'passed','issues':[],'downstream_timing_revision_allowed':True,'selected_meter':[3,4],
           'candidates':[{'candidate_index':0,'clock':c}],'selected_candidate_index':0,'effective_source_clock':c,
           'coverage':{'full_audio_duration_seconds':100},'mix_sha256':'synthetic'}
        r=make_source_clock(d);self.assertEqual(r['meter'],[3,4]);self.assertEqual(r['beats'][-1]['beat'],1)
        self.assertTrue(all(x['meter']==[3,4] for x in r['measure_timeline']))
    def test_invalid_audio_and_signature_rejected(self):
        a=observations(3);a['beat_logits'][0]=np.nan
        with self.assertRaises(ValueError):compare_meters(a,.5)
        with self.assertRaises(ValueError):decode_candidate(observations(3),.5,5)
    def test_voice_projection_does_not_overwrite_three_as_four(self):
        from source_timing_revision import project_voice
        from unittest.mock import patch
        original={'timing':{},'statistics':{},'events':[],'lyrics':{'characters':[]}}
        candidate={'knots':[{'quarter':0.,'seconds':0.},{'quarter':6.,'seconds':3.}],
                   'meter':[3,4],'measure_timeline':[{'number':1,'start_tick':0,'end_tick':1440,'pickup':False},
                   {'number':2,'start_tick':1440,'end_tick':2880,'pickup':False}],'source_duration_seconds':3.}
        note={'id':'source1','start_seconds':.5,'end_seconds':1.,'pitch_midi':60,'lyric_index':None,'grace':False}
        with patch('source_timing_revision.regularize_notation'):
            r=project_voice(original,candidate,[note])
        self.assertEqual(r['timing']['meter'],[3,4]);self.assertEqual(r['statistics']['bar_ticks'],1440)

if __name__=='__main__':unittest.main(verbosity=2)
