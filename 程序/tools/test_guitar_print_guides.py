from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from guitar_print_guides import chart_library, partial_grip
from accompaniment_arrange import TUNING

def chord(root,start,end):
    name={2:'D',7:'G'}[root]
    return dict(id=f'h{start}', name=name, root_pc=root, bass_pc=root, quality='',
                key={},start_tick=start,end_tick=end)

class GuitarGuideTests(unittest.TestCase):
    def test_variant_returns_to_shared_grip_on_next_attack(self):
        html = Path(__file__).resolve().parents[1] / 'HTML'
        with patch.object(sys, 'path', [str(html), *sys.path]):
            from printing.chord_guides import attach

        # First visit C-C-C, second visit C-D-C. Both exit paths need a visible C.
        block = dict(canonical_first=1, occurrences=[dict(first=1), dict(first=4)])
        plan = dict(actual_measure_timeline=[dict(start_tick=i*480, end_tick=(i+1)*480) for i in range(6)],
                    first_performance_guitar={'4': 1, '5': 2, '6': 3},
                    repeat_groups=[dict(canonical_first=1, canonical_last=3, second_first=4, second_last=6,
                                        variant_bars=[dict(canonical_measure=2, source_measure=5)])])
        shapes = ('C', 'C', 'C', 'C', 'D', 'C')
        guide = dict(templates={s: f'<g xmlns="http://www.w3.org/2000/svg"><text>{s}</text></g>'
                                for s in set(shapes)},
                     spans=[dict(start=i*480, end=(i+1)*480, chord=f'h{i}', role='sung', shape=s,
                                 changed=i==0 or s!=shapes[i-1]) for i,s in enumerate(shapes)])
        units = [dict(number=i, block=block, variants=[], extras=[], clock_points={0: 0})
                 for i in (1, 2, 3)]
        units[1]['variants'].append({'source_measure': 5})
        attach(units, {}, plan, guide)
        for lane, name in ((units[1], 'C'), (units[1]['variants'][0], 'D'), (units[2], 'C')):
            self.assertEqual([(chart['time_tick'], chart['key']) for chart in lane['charts']], [(0, name)])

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

