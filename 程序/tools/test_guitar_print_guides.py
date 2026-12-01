from copy import deepcopy
import unittest

from guitar_print_guides import chart_library, partial_grip
from accompaniment_arrange import TUNING

def chord(root,start,end):
    name={2:'D',7:'G'}[root]
    return dict(id=f'h{start}', name=name, root_pc=root, bass_pc=root, quality='',
                key={},start_tick=start,end_tick=end)

class GuitarGuideTests(unittest.TestCase):
    def test_power_chord_guide_has_no_major_or_minor_third(self):
        frets=partial_grip({'root_pc':2,'quality':'5','pitch_classes':[2,9]},0)
        self.assertEqual({(TUNING[s]+f)%12 for s,f in frets.items()},{2,9})

    def test_instrumental_notes_stay_numeric_and_unmodified(self):
        chords=[chord(2,0,960),chord(2,960,1920),chord(7,1920,2880),chord(2,2880,3840)]
        notes=[dict(start_tick=t,end_tick=t+240,string=1,fret=11) for t in (0,960,1920,2880)]
        g=dict(configuration={'capo_fret':0},notes=notes,fingering_diagrams=[],readable_harmony=chords)
        project={'shared_analysis':{'sections':[dict(kind='intro',start_tick=0,end_tick=1920),
                                                  dict(kind='interlude',start_tick=1920,end_tick=3840)]},
                 'arrangements':{'guitar':g}}
        before=deepcopy(project)
        guide=chart_library(project)
        self.assertEqual(before,project)
        self.assertEqual([r['start'] for r in guide['spans'] if r['changed']],[0,1920,2880])
        self.assertEqual(len(guide['templates']),2)
        self.assertEqual(guide['spans'][0]['shape'],guide['spans'][-1]['shape'])
        self.assertEqual([r['role'] for r in guide['spans']],['intro','intro','interlude','interlude'])

    def test_same_shape_across_chorus_and_interlude_and_new_capo(self):
        chords=[chord(2,0,960),chord(2,960,1920),chord(2,1920,2880)]
        d=dict(capo=0,shape_name='D',position=1,frets={'4':0,'3':2,'2':3,'1':2},barre=None,simplified=False,
               sounding_name='D', root_pc=2,bass_pc=2,quality='',start_tick=0,end_tick=960,chord_id='v')
        g=dict(configuration={'capo_fret':0,'capo_segments':[{'start_tick':1920,'capo_fret':2}]},
               notes=[{'start_tick':t,'string':1,'fret':0} for t in (960,1920)],
               readable_harmony=chords, fingering_diagrams=[d])
        project={'arrangements':{'guitar':g},'shared_analysis':{'sections':[dict(kind='interlude',start_tick=960,end_tick=2880)]}}
        guide=chart_library(project)
        self.assertEqual([s['start'] for s in guide['spans'] if s['changed']], [0,1920])
        self.assertEqual(guide['spans'][0]['shape'],guide['spans'][1]['shape'])
        self.assertNotEqual(guide['spans'][0]['shape'],guide['spans'][2]['shape'])

if __name__=='__main__':
    unittest.main()

