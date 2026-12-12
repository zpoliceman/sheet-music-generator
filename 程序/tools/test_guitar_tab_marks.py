from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from accompaniment_arrange import TUNING
from export_timing_revision import NS, render_row
from guitar_pattern_live_score import render_live_score
from guitar_print_guides import chart_library
from guitar_tab_marks import grip_tab_mark, guide_span_at
from score_export import key_definition
from shared_original_picking import original_measures
from test_instrumental_rhythm_v2 import score

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'HTML'), *sys.path]):
    from printing import performance
    from printing.chord_guides import attach, tab_attacks
    from printing.engine import verify_tab_marks
    from printing.layout import styled_tab


C = dict(name='C', capo=0, frets={5: 3, 4: 2, 3: 0, 2: 1, 1: 0})
D = dict(name='D', capo=0, frets={'4': 0, '3': 2, '2': 3, '1': 2})


def pluck(identity, tick, string, fret, length=120):
    return dict(id=identity, start_tick=tick, end_tick=tick+length, string=string, fret=fret,
                pitch_midi=TUNING[string]+fret, velocity=80, role='harmony')


def score_fixture():
    notes = [pluck('held', 0, 5, 3), pluck('changed', 0, 3, 2), pluck('open', 0, 2, 0),
             pluck('tied', 1800, 1, 0, 240), pluck('carried-grip', 1920, 5, 3),
             pluck('no-chord', 2040, 1, 0), pluck('return', 2160, 1, 0),
             pluck('sweep5', 2400, 5, 3), pluck('sweep4', 2400, 4, 2)]
    project = score(notes, count=2, kind='outro')
    voice = project['accepted_vocal_project']
    bars = voice['timing']['measure_timeline']
    voice.update(notation=dict(key=key_definition('C'), jianpu_reference_midi=60), title='测试',
                 lyrics=dict(characters=[]), lyric_mapping=dict(mapped_characters=0, character_count=0),
                 tempo_events=[dict(tick=0, bpm=120)],
                 events=[dict(id=f"rest-{b['number']}", measure=b['number'], start_tick=b['start_tick'],
                              end_tick=b['end_tick'], pitch_midi=None, type='whole', dots=0,
                              grace=False, kind='rest', duration_ticks=1920, ties=[]) for b in bars])
    guitar = project['arrangements']['guitar']
    chord = guitar['readable_harmony'][0]
    guitar['readable_harmony'] = [dict(chord, end_tick=2040),
                                 dict(id='nc', name='N.C.', root_pc=None, start_tick=2040, end_tick=2160),
                                 dict(chord, id='return', start_tick=2160, end_tick=3840)]
    guitar['selected_pattern_actions'] = [dict(id='sweep', start_tick=2400, action_span_ticks=120,
                                              kind='strum', direction='down', strings=[5,4],
                                              note_ids=['sweep5','sweep4'])]
    return project, bars


def marks(root):
    return {n.attrib['data-note-id']: n.find(NS+'text').text for n in tab_attacks(root)}


def measure_group(root, number):
    return ET.SubElement(root, NS+'g', {'data-print-measure': str(number)})


class GuitarTabMarkTests(unittest.TestCase):
    def test_fret_table(self):
        barre = dict(frets={5: 3, 4: 1, 3: -1, 1: 1}, barre=[6,1,1])
        rows = [(C,5,3,'×'), (C,5,2,'2'), (C,2,0,'0'), (C,1,0,'×'), (C,6,0,'0'), (C,6,3,'3'),
                (barre,5,3,'×'), (barre,5,1,'1'), (barre,3,1,'1'), (barre,6,1,'1'),
                (D,4,0,'×'), (D,'4',0,'×'), (C,'5',3,'×'), (None,1,0,'0'),
                (dict(C,capo=3),5,3,'×'), (dict(C,capo=3),5,6,'6'),
                (dict(frets={5: -1, '5': 3}),5,3,'3')]
        for grip, string, fret, expected in rows:
            with self.subTest(grip=grip, string=string, fret=fret):
                self.assertEqual(grip_tab_mark(grip, string, fret), expected)
                self.assertEqual(grip_tab_mark(grip, string, fret, 'x'), expected.replace('×', 'x'))

    def test_legacy_and_current_grip_events_keep_end_times(self):
        project, bars = score_fixture()
        materials = [([], [], []), ([], [], [])]
        current = original_measures(project, bars, materials, [0,0], set())
        self.assertEqual(current[0]['grips'][0]['end_at'], 1920)
        guitar = project['arrangements']['guitar']
        project.pop('harmony_v2')
        chord = dict(guitar['readable_harmony'][0], root_pc=0, quality='', bass_pc=0, name='C')
        first, second = guitar['readable_harmony'][1:]
        materials[1] = ([], [chord, first, second], [])
        guitar['fingering_diagrams'] = [dict(chord, shape_name='C', capo=0, frets=C['frets'], end_tick=2040)]
        legacy = original_measures(project, bars, materials, [0,0], set())
        self.assertEqual(legacy[1]['grips'][0]['end_at'], 120)
        guitar['fingering_diagrams'] = []
        with patch('shared_original_picking.choose', return_value=C):
            legacy = original_measures(project, bars, materials, [0,0], set())
        self.assertEqual([(g['at'],g['end_at']) for g in legacy[1]['grips']], [(0,120),(240,1920)])

    def test_performance_route_requires_the_same_grip_on_each_visit(self):
        bars = [dict(start_tick=i*480, end_tick=(i+1)*480) for i in range(5)]
        forms = [dict(grips=[dict(at=0, grip=C)]), dict(grips=[dict(at=240, end_at=480, grip=D)]),
                 dict(grips=[dict(at=0, grip=D)]), dict(grips=[dict(at=240, grip=D)]), dict(grips=[])]
        blocks = [dict(starts=[0], length=1), dict(starts=[1,3], length=1),
                  dict(starts=[2], length=1), dict(starts=[4], length=1)]
        route = [dict(block=b, visit=v) for b,v in [(0,0),(1,0),(2,0),(1,1),(3,0)]]
        form = dict(measures=forms, blocks=blocks, route=route)
        window = performance.grip_windows(form,bars,dict(configuration=dict(capo_fret=0)))
        self.assertEqual(performance.performance_tab_mark(window,[1],0,5,3), '×')
        self.assertEqual(performance.performance_tab_mark(window,[1,3],0,5,3), '3')
        self.assertEqual(performance.performance_tab_mark(window,[1,3],240,2,3), '×')
        self.assertEqual(performance.performance_tab_mark(window,[4],0,2,3), '3')
        capo = dict(configuration=dict(capo_fret=0, capo_segments=[dict(start_tick=480,capo_fret=2)]))
        window = performance.grip_windows(form,bars,capo)
        self.assertEqual(performance.performance_tab_mark(window,[1],0,5,3), '3')

    def test_three_renderers_and_bidirectional_readback(self):
        project, bars = score_fixture()
        project.pop('harmony_v2')  # Legacy outros also get a reference diagram.
        before = deepcopy(project)
        guitar = project['arrangements']['guitar']
        guide = chart_library(project)
        self.assertEqual([s['start'] for s in guide['spans'] if s['changed']], [0,2160])
        self.assertIsNone(guide_span_at(guide['spans'],2040))
        expected = {'held':'×', 'changed':'2', 'open':'0', 'tied':'×',
                    'carried-grip':'×', 'no-chord':'0', 'return':'×'}

        raw = ET.fromstring(render_row(project,bars,guitar=True))
        preview = ET.fromstring('<rows>'+render_live_score(project)+'</rows>')
        self.assertEqual(marks(preview), {n:m.replace('×','x') for n,m in expected.items()})
        self.assertEqual(len(list(preview.iterfind('.//'+NS+'g[@class="chord-diagram"]'))),2)
        for tree in (raw,preview):
            self.assertEqual(tree.find('.//'+NS+'text[@data-continuation="true"]').text,'(0)')
            arrow = tree.find('.//'+NS+'g[@data-action-id="sweep"]')
            self.assertEqual((arrow.get('data-direction'),arrow.get('data-strings')),('down','5,4'))
            self.assertIsNotNone(arrow.find(NS+'polyline[@class="strum-head"]'))
            self.assertEqual(len(tree.findall('.//'+NS+'line[@data-rhythm-tick="0"]')),1)

        block = dict(canonical_first=1, occurrences=[dict(first=1)])
        tabs = raw.findall(NS+'g[@data-shared-tab="true"]')
        units = [dict(number=i,block=block,variants=[],extras=[],clock_points={0:0,100:1920},
                      source_edges=(0,100), time_duration=1920, tab=tab)
                 for i,tab in enumerate(tabs,1)]
        plan = dict(actual_measure_timeline=bars)
        attach(units,{},plan,guide)
        final = ET.Element(NS+'svg')
        for u in units:
            measure_group(final,u['number']).append(styled_tab(u['tab'],lambda x:x,0,0,400,True))
        self.assertEqual(marks(final),expected)
        self.assertEqual(verify_tab_marks([final],units,plan,guide),len(expected))
        self.assertEqual(final.find('.//'+NS+'text[@data-continuation="true"]').text,'(0)')
        self.assertIsNotNone(final.find('.//'+NS+'polyline[@class="strum-head"]'))
        for note_id, wrong in [('held','3'), ('open','×')]:
            with self.subTest(path='regular', note=note_id):
                bad = deepcopy(final)
                bad.find(f'.//{NS}g[@data-note-id="{note_id}"]/{NS}text').text = wrong
                with self.assertRaisesRegex(ValueError,'六线谱字形应为'):
                    verify_tab_marks([bad],units,plan,guide)

        measures = []
        for bar, grips in zip(bars, [[dict(at=0,end_at=1920,grip=C)], [dict(at=240,end_at=1920,grip=C)]]):
            start,end = bar['start_tick'],bar['end_tick']
            notes = [dict(at=n['start_tick']-start,length=n['end_tick']-n['start_tick'],string=n['string'],fret=n['fret'])
                     for n in guitar['notes'] if start<=n['start_tick']<end]
            measures.append(dict(grips=grips,notes=notes,editable=False))
        measures[1]['actions'] = [dict(at=480,kind='strum',direction='down',strings=[5,4],action_span_ticks=120)]
        form = dict(measures=measures)
        form['_grip_windows'] = performance.grip_windows(form,bars,guitar,guitar['readable_harmony'])
        self.assertEqual(performance.grip_changes(form,bars,form['_grip_windows']),[{0},{240}])
        svg = ET.fromstring(performance.row_svg(dict(starts=[0],length=2,name=''),0,2,form,bars,
            [SimpleNamespace(sung=False)]*2,[[],[(1,120)]],[0,0],([],.1,6.,0.),3.,[0.,0.,0.],
            [{},{}],420.,420.,SimpleNamespace(draw=lambda *args:''),0))
        readback = [(e.get('data-tab'),e.text or '') for e in svg.iter() if e.get('data-tab')]
        self.assertEqual([g for _,g in readback], ['×','2','0','×','×','0','×','',''])
        self.assertEqual(svg.find(NS+'g[@data-default-sweep="2/480"]').attrib['data-direction'],'down')
        self.assertEqual(len(svg.findall(NS+'line[@data-rhythm-tick="0"]')),1)
        self.assertTrue(any(float(line.get('y1'))==float(line.get('y2'))==8.7
                            for line in svg.findall(NS+'line')))
        performance.verify_tab_marks(readback,form,{1:1,2:2})
        for index, wrong in [(0,'3'),(2,'×')]:
            with self.subTest(path='performance', note=readback[index][0]):
                bad = list(readback)
                bad[index] = (bad[index][0],wrong)
                with self.assertRaisesRegex(ValueError,'六线谱字形应为'):
                    performance.verify_tab_marks(bad,form,{1:1,2:2})
        self.assertEqual(project,before)

    def test_reuse_checks_all_shared_occurrences_and_variant_has_own_tick(self):
        timeline = [dict(start_tick=i*480, end_tick=(i+1)*480) for i in range(3)]
        guide = dict(grips={'C':C,'D':D}, templates={}, spans=[
            dict(start=0,end=480,shape='C',changed=False),
            dict(start=480,end=960,shape='D',changed=False),
            dict(start=960,end=1440,shape='C',changed=False)])
        def lane(tick):
            tab = ET.Element(NS+'g', {'data-shared-tab':'true'})
            ET.SubElement(tab,NS+'g',{'data-note-id':f'n{tick}','data-start-tick':str(tick),
                                      'data-string':'5','data-fret':'3'})
            ET.SubElement(tab[0],NS+'text').text = 'x'
            return tab
        variant = dict(source_measure=3,tab=lane(1080))
        block = dict(canonical_first=1,occurrences=[dict(first=n) for n in (1,2,3)])
        unit = dict(number=1,block=block,variants=[variant],extras=[],tab=lane(120))
        plan = dict(actual_measure_timeline=timeline,first_performance_guitar={'2':1})
        attach([unit],{},plan,guide)
        self.assertEqual(marks(unit['tab']),{'n120':'3'})
        self.assertEqual(marks(variant['tab']),{'n1080':'x'})
        final = ET.Element(NS+'svg')
        main = measure_group(final,1)
        main.append(unit['tab'])
        branch = ET.SubElement(main,NS+'g',{'data-variant-source-measure':'3'})
        branch.append(variant['tab'])
        variant['tab'][0][0].text = '×'
        self.assertEqual(verify_tab_marks([final],[unit],plan,guide),2)

    def test_preview_keeps_digits_if_change_only_has_room_for_a_name(self):
        project,bars = score_fixture()
        guitar = project['arrangements']['guitar']
        guitar['notes'] = [pluck('c',0,5,3),pluck('d',120,2,3)]
        guitar.pop('selected_pattern_actions')
        c = dict(guitar['readable_harmony'][0],end_tick=120)
        d = dict(c,id='d',name='D',root_pc=2,bass_pc=2,start_tick=120,end_tick=1920)
        guitar['readable_harmony'] = [c,d]
        guide = chart_library(project)
        with patch('export_timing_revision.export.tick_x', side_effect=lambda box,tick: box['x']+tick/10):
            root = ET.fromstring(render_row(project,bars[:1],guitar=True,guide_charts=guide))
        self.assertEqual(marks(root),{'c':'x','d':'3'})
        self.assertEqual(len(root.findall(NS+'g[@class="chord-diagram"]')),1)
        self.assertEqual(root.find(NS+'text[@y="140"]').text,'D')

    def test_sung_diagram_does_not_cover_a_no_chord_interval(self):
        project, _ = score_fixture()
        guitar = project['arrangements']['guitar']
        project['shared_analysis']['sections'][0]['kind'] = 'vocal'
        guitar['fingering_diagrams'] = [dict(id='c-diagram',chord_id='c0',capo=0,position=1,
            shape_name='C',sounding_name='C',start_tick=0,end_tick=3840,root_pc=0,quality='',bass_pc=0,
            frets=C['frets'],simplified=False)]
        guide = chart_library(project)
        self.assertEqual([(s['start'],s['end'],s['changed']) for s in guide['spans']],
                         [(0,2040,True),(2160,3840,True)])


if __name__ == '__main__':
    unittest.main()
