"""Stage B regression fixtures on the final, bar-relative notation clock."""
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import subprocess
import sys
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from accompaniment_arrange import TUNING, grip_info
from approved_guitar_grips import approved
from guitar_capo import capo_at
from guitar_rhythm_beams import verified_attack_durations
from instrumental_rhythm_durations import right_hand_durations
from instrumental_rhythm_v2 import stabilize_instrumental_rhythm_v2 as stabilize
from platform_runtime import PRINT_PYTHON, PROGRAM


FRETS = {5: 3, 4: 2, 3: 0, 2: 1, 1: 0}  # approved open C shape
MELODY = 'instrumental_melody'


def note(tick, role='harmony', string=3, length=120, raw=None, **fields):
    result = dict(id=f'{tick}-{string}', start_tick=tick, end_tick=tick+length,
                  role=role, string=string, fret=FRETS[string],
                  pitch_midi=TUNING[string]+FRETS[string], velocity=75, onset_origin='observed')
    if raw is not None:
        result['source_attack_seconds'] = raw / 960
    return dict(result, **fields)


def score(notes, meter=(4, 4), count=1, kind='intro', rebarred=False, pickup_ticks=None):
    length = 1920 * meter[0] // meter[1]
    bars, measures, chords = [], [], []
    start = 0
    row, = approved()[0, '', 0].values()
    for index in range(count):
        duration = pickup_ticks if index == 0 and pickup_ticks else length
        end = start + duration
        bar = dict(number=index+1, meter=list(meter), start_tick=start, end_tick=end,
                   start_seconds=start/960, end_seconds=end/960,
                   pickup=bool(index == 0 and pickup_ticks), listening_rebarred=rebarred)
        chord_id = f'c{index}'
        event = dict(at=0, end_at=duration, chord_id=chord_id, capo=0,
                     root_pc=0, quality='', bass_pc=0, sounding_name='C', shape_name='C',
                     grip_id=row['id'], frets={str(s): f for s, f in FRETS.items()})
        chords.append(dict(id=chord_id, start_tick=start, end_tick=end, name='C',
                           root_pc=0, quality='', bass_pc=0, pitch_classes=[0,4,7]))
        bars.append(bar)
        measures.append(dict(bar, events=[event]))
        start = end
    section = dict(kind=kind, start_tick=0, end_tick=start)
    vocal = dict(timing=dict(meter=list(meter), measure_timeline=bars, score_start_quarter=0,
                             knots=[dict(quarter=0, seconds=0), dict(quarter=start/480, seconds=start/960)]),
                 statistics=dict(bar_ticks=length, total_ticks=start, measure_count=count), quantized_notes=[])
    guitar = dict(notes=notes, attack_events=[], configuration=dict(capo_fret=0, max_fret=20),
                  readable_harmony=chords, fingering_diagrams=[], approved_guide_changes={})
    return dict(accepted_vocal_project=vocal, harmony_v2=dict(measures=measures),
                shared_analysis=dict(sections=[section]), arrangements=dict(guitar=guitar))


def groups_of(guitar):
    groups = defaultdict(list)
    for n in guitar['notes']:
        groups[n['start_tick']].append(n)
    return groups


class InstrumentalRhythmTests(unittest.TestCase):
    def test_shifted_run_and_clutter_on_occupied_eighths(self):
        for origin in ('observed', 'source_local_flux_recovery', 'arranged_subdivision'):
            with self.subTest(origin=origin):
                p = score([note(t, onset_origin=origin) for t in (120,360,600,840)]
                          + [note(1200, length=240), note(1320,string=2,onset_origin=origin), note(1440)])
                frozen = deepcopy(p)
                audit = stabilize(p)
                g = p['arrangements']['guitar']
                self.assertEqual(sorted(groups_of(g)), [0,240,480,720,1200,1440])
                self.assertNotIn('1320-2', {n['id'] for n in g['notes']})
                self.assertEqual(p['accepted_vocal_project'], frozen['accepted_vocal_project'])
                self.assertEqual(p['harmony_v2']['measures'], frozen['harmony_v2']['measures'])
                self.assertEqual(g['readable_harmony'], frozen['arrangements']['guitar']['readable_harmony'])
                self.assertIsInstance(audit, dict)
                first = deepcopy(p)
                self.assertEqual(stabilize(p), audit)
                self.assertEqual(p, first)
                explicit = verified_attack_durations(g)
                self.assertEqual(set(explicit), set(groups_of(g)))
                for event in g['attack_events']:
                    tick = event['start_tick']
                    self.assertEqual(event['note_ids'], sorted(n['id'] for n in groups_of(g)[tick]))
                    for n in groups_of(g)[tick]:
                        self.assertEqual(n['right_hand_duration_source'], 'instrumental_rhythm_v2')
                        self.assertEqual(n['right_hand_duration_ticks'], explicit[tick])

    def test_rebarred_vocal_bars_align_guitar_and_preserve_accepted_voice(self):
        p = score([note(t, string=s) for t,s in [(180,5),(300,4),(420,3),(660,2)]],
                  meter=(2,4), kind='vocal', rebarred=True)
        p['accepted_vocal_project']['quantized_notes'] = [dict(id='sung',start_tick=180,end_tick=420)]
        voice = deepcopy(p['accepted_vocal_project'])
        stabilize(p)
        g = p['arrangements']['guitar']
        self.assertTrue(g['notes'])
        self.assertTrue(all(n['start_tick']%120 == 0 for n in g['notes']))
        self.assertEqual(set(verified_attack_durations(g)), set(groups_of(g)))
        self.assertEqual(voice, p['accepted_vocal_project'])

    def test_mixed_eighth_boundary_repairs_raw_attacks_and_preserves_vocal_template(self):
        ns = [note(0), note(240), note(360, onset_origin='source_local_flux_recovery'),
              note(480), note(840), note(1080, right_hand_duration_source='regular_pattern_slot',
                                          right_hand_duration_ticks=120), note(1560, locked=True)]
        p = score(ns)
        p['shared_analysis']['sections'] = [dict(kind='interlude',start_tick=0,end_tick=300),
                                             dict(kind='vocal',start_tick=300,end_tick=1920)]
        g = p['arrangements']['guitar']
        g['attack_events'] = [dict(start_tick=t, note_ids=[f'{t}-3'],
                                   right_hand_duration_ticks=120,
                                   right_hand_duration_source='regular_pattern_slot' if t==1080 else 'observed')
                              for t in (360,840,1080)]
        regular, locked = deepcopy(ns[-2:])
        template_event = deepcopy(g['attack_events'][-1])
        stabilize(p)
        g = p['arrangements']['guitar']
        by_id = {n['id']:n for n in g['notes']}
        self.assertNotIn('360-3', by_id)
        self.assertEqual(by_id['840-3']['start_tick'], 720)
        self.assertEqual(by_id[regular['id']], regular)
        self.assertEqual(by_id[locked['id']], locked)
        events = {e['start_tick']:e for e in g['attack_events']}
        self.assertFalse({360,840}.intersection(events))
        self.assertEqual(events[1080], template_event)
        self.assertEqual(events[720]['right_hand_duration_source'], 'instrumental_rhythm_v2')
        self.assertEqual(events[720]['note_ids'], ['840-3'])
        self.assertEqual(verified_attack_durations(g)[720], by_id['840-3']['right_hand_duration_ticks'])

    def test_rebarred_eighth_roll_reserves_slots_before_displacing_or_dropping(self):
        ns = [note(t, role='bass' if t in (360,900) else 'harmony',
                   right_hand_pattern_id='arp_4_4_roll') for t in (240,360,660,720,900,960)]
        p = score(ns, kind='vocal', rebarred=True)
        stabilize(p)
        g = p['arrangements']['guitar']
        by_id = {n['id']:n['start_tick'] for n in g['notes']}
        self.assertEqual(by_id, {'240-3':240,'360-3':480,'720-3':720,'960-3':960})
        self.assertEqual(set(verified_attack_durations(g)), set(by_id.values()))

    def test_melody_threshold_order_pairs_and_pitch(self):
        ns = [note(120, MELODY, raw=64), note(480, MELODY), note(600,MELODY,raw=530),
              note(1080,MELODY,raw=1060), note(1560,MELODY,raw=1560),
              note(2040,MELODY,raw=2020), note(2520,MELODY,raw=2520), note(3000,MELODY,raw=3000)]
        p = score(ns, count=2)
        original = [(n['id'],n['pitch_midi']) for n in ns]
        stabilize(p)
        out = sorted(p['arrangements']['guitar']['notes'],key=lambda n:n['start_tick'])
        self.assertEqual([(n['id'],n['pitch_midi']) for n in out], original)
        self.assertEqual([n['start_tick'] for n in out], [0,480,600,1080,1560,2040,2520,3000])

    def test_arpeggio_jitter_motif_without_acoustics_and_rebarred_lead(self):
        p = score([note(120,MELODY,raw=78), note(660,MELODY,raw=719),
                   note(1080,MELODY),note(3000,MELODY)], count=2, rebarred=True)
        stabilize(p)
        times = {n['id']:n['start_tick'] for n in p['arrangements']['guitar']['notes']}
        self.assertEqual(times, {'120-3':0,'660-3':720,'1080-3':1080,'3000-3':3000})

    def test_only_sustained_non_flux_groove_qualifies_for_sixteenths(self):
        for count, origin, step in ((1,'observed',240),(2,'observed',120),
                                    (2,'source_local_flux_recovery',240)):
            with self.subTest(count=count, origin=origin):
                ns = [note(t,onset_origin=origin) for t in range(0,1920*count,120)]
                p = score(ns, count=count)
                stabilize(p)
                section, = p['instrumental_rhythm_v2']['sections']
                self.assertEqual(section['base_step'], step)
                times = sorted(groups_of(p['arrangements']['guitar']))
                self.assertEqual(times, list(range(0,1920*count,step)))

    def test_selected_and_template_bars_are_unchanged(self):
        ns = [note(120),note(360),note(1920),note(2160)]
        p = score(ns,count=2)
        p['shared_analysis']['sections'] = [dict(kind='intro',start_tick=0,end_tick=1920),
                                             dict(kind='vocal',start_tick=1920,end_tick=3840)]
        g = p['arrangements']['guitar']
        p['right_hand_selection'] = dict(arranged_measures=[1])
        g['selected_pattern_actions'] = [dict(id='manual',start_tick=120,note_ids=['120-3'],action_span_ticks=240)]
        ns[0]['selection_action_id'] = 'manual'
        g['attack_events'] = [dict(start_tick=n['start_tick'],note_ids=[n['id']],right_hand_duration_ticks=240,
                                    right_hand_duration_source='regular_pattern_slot') for n in ns]
        frozen = deepcopy((g['notes'],g['attack_events'],g['selected_pattern_actions'],p['right_hand_selection']))
        stabilize(p)
        g = p['arrangements']['guitar']
        self.assertEqual((g['notes'],g['attack_events'],g['selected_pattern_actions'],p['right_hand_selection']), frozen)

    def test_review_locks_the_bar_and_any_note_ringing_into_the_review(self):
        ns = [note(120),note(1800,MELODY,string=1,length=360,raw=1730),
              note(2040,string=2),note(2280,string=4)]
        p = score(ns,count=2)
        g = p['arrangements']['guitar']
        g['applied_picking_reviews'] = ['review']
        review = dict(key='review',start_tick=1920,end_tick=2160)
        records = dict(picking_reviews=[review])
        locked = deepcopy(ns[1:])
        with patch('instrumental_rhythm_v2.for_recording',return_value=records), \
             patch('harmony_v2_playability.for_recording',return_value=records):
            stabilize(p)
        g = p['arrangements']['guitar']
        self.assertEqual(g['notes'][1:],locked)
        self.assertEqual(g['notes'][0]['start_tick'],0)
        self.assertEqual(g['applied_picking_reviews'],['review'])

    def test_sparse_section_adopts_adjacent_quarters_and_keeps_ringout_empty(self):
        p = score([note(0,length=360),note(480,length=480)] +
                  [note(t,length=360) for t in range(1920,5760,480)], count=3)
        p['shared_analysis']['sections'] = [dict(kind='intro',start_tick=0,end_tick=1920),
                                             dict(kind='vocal',start_tick=1920,end_tick=5760)]
        g = p['arrangements']['guitar']
        g['attack_events'] = [dict(start_tick=n['start_tick'],note_ids=[n['id']],right_hand_duration_ticks=480,
                                   right_hand_duration_source='regular_pattern_slot') for n in g['notes'][2:]]
        g['instrumental_flow'] = dict(report=dict(decisions=[dict(tick=960,decision='terminal_ringout')]))
        voice_notes,voice_events = deepcopy((g['notes'][2:],g['attack_events']))
        stabilize(p)
        g = p['arrangements']['guitar']
        self.assertEqual(p['instrumental_rhythm_v2']['sections'][0]['base_step'],480)
        self.assertEqual(sorted(t for t in groups_of(g) if t<1920),[0,480])
        self.assertEqual(g['notes'][2:],voice_notes)
        self.assertEqual([e for e in g['attack_events'] if e['start_tick']>=1920],voice_events)

    def test_existing_shifted_run_in_ringout_is_retimed_and_empty_tail_stays_silent(self):
        p = score([note(t,onset_origin='source_local_flux_recovery') for t in (120,360,600,840)],
                  kind='outro')
        p['arrangements']['guitar']['instrumental_flow'] = dict(report=dict(
            decisions=[dict(tick=t,decision='terminal_ringout') for t in range(0,1920,240)]))
        stabilize(p)
        self.assertEqual(sorted(groups_of(p['arrangements']['guitar'])),[0,240,480,720])

    def test_eighth_slot_on_opposite_side_of_chord_change_uses_new_shape(self):
        # C at 0..959, G from 960. The C pluck at 720 occupies the left slot.
        p = score([note(720),note(840,string=2)])
        events = p['harmony_v2']['measures'][0]['events']
        events[0]['end_at'] = 960
        row = next(iter(approved()[7,'',7].values()))
        hand = {str(s):f for s,f in zip(range(6,0,-1),row['frets_6_to_1']) if f>=0}
        events.append(dict(events[0],at=960,end_at=1920,root_pc=7,bass_pc=7,shape_name='G',
                           sounding_name='G',chord_id='g',grip_id=row['id'],frets=hand))
        stabilize(p)
        g = p['arrangements']['guitar']
        moved = next(n for n in g['notes'] if n['id']=='840-2')
        self.assertEqual(moved['start_tick'],960)
        self.assertEqual(moved['fret'],hand[str(moved['string'])])
        self.assertIn(moved['pitch_midi']%12,(7,11,2))

    def test_mixed_bar_movement_stays_inside_instrumental_portion(self):
        p = score([note(0,length=240),note(240),note(360,string=2),note(600)])
        p['shared_analysis']['sections'] = [dict(kind='vocal',start_tick=0,end_tick=360),
                                             dict(kind='interlude',start_tick=360,end_tick=1920)]
        frozen = deepcopy(p['arrangements']['guitar']['notes'][:2])
        stabilize(p)
        ns = {n['id']: n for n in p['arrangements']['guitar']['notes']}
        for n in frozen:
            self.assertEqual(ns[n['id']]['start_tick'], n['start_tick'])
        for n in ns.values():
            if n['id'] not in {x['id'] for x in frozen}:
                self.assertGreaterEqual(n['start_tick'],360)
                self.assertEqual(n['start_tick']%240,0)

    def test_supported_meters_pickup_and_active_shape(self):
        for meter in ((4,4),(2,4),(3,4),(6,8),(4,8)):
            with self.subTest(meter=meter):
                p = score([note(120,'bass',5),note(360+120,'bass',5),note(360+360,string=2)],
                          meter=meter,count=2,pickup_ticks=360)
                g = p['arrangements']['guitar']
                g['configuration'].update(capo_fret=2)
                for n in g['notes']:
                    n['pitch_midi'] += 2
                for m in p['harmony_v2']['measures']:
                    m['events'][0].update(capo=2,root_pc=2,bass_pc=2,sounding_name='D')
                stabilize(p)
                g = p['arrangements']['guitar']
                self.assertEqual(sorted(groups_of(g)),[0,360,600])
                for t in groups_of(g):
                    active = [n for n in g['notes'] if n['start_tick']<=t<n['end_tick']]
                    self.assertEqual(len({n['string'] for n in active}),len(active))
                    self.assertIsNotNone(grip_info({n['string']: n['fret'] for n in active}))
                for n in g['notes']:
                    self.assertEqual(n['fret'],FRETS[n['string']])
                    self.assertEqual(n['pitch_midi'],TUNING[n['string']]+capo_at(g,n['start_tick'])+n['fret'])
                    self.assertGreaterEqual(n['end_tick']-n['start_tick'],120)


class DurationTests(unittest.TestCase):
    def test_beat_groups_and_rest(self):
        cases = [
            ((4,4),1920,False,[(0,360),(480,120)], [480,240]),
            ((4,4),1920,False,[(0,360),(360,120)], [360,120]),
            ((4,4),1920,False,[(0,240),(240,120),(360,120)], [240,120,120]),
            ((4,4),1920,False,[(0,120),(120,120),(240,120)], [120,120,240]),
            ((4,4),1920,False,[(0,720),(720,120)], [720,240]),
            ((4,4),1920,False,[(0,720)], [960]),
            ((2,4),960,False,[(0,720)], [960]),
            ((3,4),1440,False,[(0,800),(960,360)], [960,480]),
            ((6,8),1440,False,[(0,540),(720,720)], [720,720]),
            ((4,8),960,False,[(0,180),(240,180)], [240,240]),
            ((4,8),360,True,[(0,360),(240,120)], [120,120]),
        ]
        for meter,end,pickup,rows,want in cases:
            with self.subTest(meter=meter,rows=rows):
                groups = {tick:[dict(end_tick=tick+duration)] for tick,duration in rows}
                self.assertEqual(list(right_hand_durations(0,end,meter,pickup,groups).values()),want)

    def test_both_renderers_paint_quarter_and_genuine_dotted_eighth(self):
        from export_timing_revision import draw_tab_rhythm, NS
        sys.path.insert(0,str(PROGRAM/'HTML'))
        try:
            from printing.performance import row_svg, performance_attack_durations
        finally:
            sys.path.pop(0)
        p = score([note(0,length=360),note(480,MELODY),note(840,MELODY,raw=840),note(960,MELODY)])
        stabilize(p)
        g = p['arrangements']['guitar']
        bar, = p['accepted_vocal_project']['timing']['measure_timeline']
        root = ET.Element(NS+'svg', {'viewBox':'0 0 520 480'})
        draw_tab_rhythm(root,g,bar,groups_of(g),lambda t:20+t/4,verified_attack_durations(g))
        notes = [dict(at=n['start_tick'],length=n['end_tick']-n['start_tick'],string=n['string'],fret=n['fret'])
                 for n in g['notes']]
        form = dict(measures=[dict(notes=notes,grips=[],editable=False)])
        form['_print_durations'] = performance_attack_durations(g,form,[bar])
        svg = row_svg(dict(length=1,name='',starts=[0]),0,1,form,[bar],[SimpleNamespace(sung=False)],
                      [[]],[0],([],.25,6.,0.),3.,[0.,0.],[{}],520.,520.,SimpleNamespace(draw=lambda *args:''),0)
        renderer_pages, probes = [], []
        ET.register_namespace('',NS[1:-1])
        for tree in (root,ET.fromstring(svg)):
            stems = [el for el in tree.iter() if el.get('data-rhythm-tick') is not None]
            self.assertEqual([int(el.get('data-rhythm-duration')) for el in stems],[480,360,120,240])
            # Probe the beam's interior, and the same location after the quarter
            # where a clipped string release used to produce an eighth hook.
            x0,x1,x2 = [float(el.get('x1')) for el in stems[:3]]
            y = 465 if tree is root else float(stems[1].get('y2'))
            probes.append([(x0+2,y,False),((x1+x2)/2,y,True),(x0,float(stems[0].get('y2'))-1,True)])
            tree.set('width','520')
            tree.set('height',tree.get('viewBox').split()[-1])
            renderer_pages.append(ET.tostring(tree,encoding='unicode'))
        with TemporaryDirectory(dir=PROGRAM) as temp:
            html = Path(temp)/'stems.html'
            html.write_text('<style>@page{size:520px 500px;margin:0}body{margin:0}section{break-after:page}</style>'
                            + ''.join('<section>'+svg+'</section>' for svg in renderer_pages),encoding='utf8')
            subprocess.run([str(PRINT_PYTHON),'-c',PDF_CHECK,str(PROGRAM/'tools'),str(html),json.dumps(probes)],
                           check=True)


PDF_CHECK = """
import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from platform_runtime import CHROME
from playwright.sync_api import sync_playwright
import pypdfium2 as pdfium
path=Path(sys.argv[2])
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=CHROME,headless=True)
    page=browser.new_page()
    page.goto(path.as_uri())
    page.pdf(path=str(path.with_suffix('.pdf')),prefer_css_page_size=True,print_background=True)
    browser.close()
with pdfium.PdfDocument(path.with_suffix('.pdf')) as doc:
    assert len(doc)==2,len(doc)
    for i,points in enumerate(json.loads(sys.argv[3])):
        bitmap=doc[i].render(scale=8/3).to_pil().convert('L')
        for x,y,expected in points:
            x,y=round(2*x),round(2*y)
            dark=bitmap.crop((x-1,y-1,x+2,y+2)).getextrema()[0]<185
            assert dark==expected,(i,x,y,dark,expected)
"""


if __name__ == '__main__':
    unittest.main()
