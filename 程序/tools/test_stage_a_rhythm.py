"""Printed right-hand rhythm, sounding string lengths and local beam geometry."""
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET

from guitar_pattern_performance import performance_notes, rhythm_events
from guitar_rhythm_beams import arrangement_rhythm_events, beam_segments, beat_origin, beat_ticks, verified_attack_durations
from platform_runtime import PRINT_PYTHON, PROGRAM


def track(rows, source='regular_pattern_slot'):
    notes, events = [], []
    for i, (tick, ringing, slot) in enumerate(rows):
        note = dict(id=f'n{i}', start_tick=tick, end_tick=tick+ringing, string=6-i%3, fret=2)
        notes.append(note)
        events.append(dict(start_tick=tick, right_hand_duration_ticks=slot,
                           right_hand_duration_source=source, note_ids=[note['id']]))
    return dict(notes=notes, attack_events=events)


def onsets(guitar):
    attacks = defaultdict(list)
    for n in guitar['notes']:
        attacks[n['start_tick']].append(n)
    return attacks


class PrintRhythmTests(unittest.TestCase):
    def test_all_slot_sources_separate_stems_from_long_and_short_strings(self):
        for source in ('regular_pattern_slot', 'instrumental_regular_grid',
                       'instrumental_flow_grid', 'instrumental_rhythm_v2'):
            with self.subTest(source=source):
                g = track([(0, 360, 240), (480, 120, 240)], source)
                g['notes'].append(dict(id='extra', start_tick=0, end_tick=120, string=1, fret=0))
                before = deepcopy(g)
                self.assertEqual(rhythm_events(g, 0, 1920, onsets(g)), [(0,240), (480,240)])
                self.assertEqual([e['duration'] for e in arrangement_rhythm_events(g, [4,4], 1920)], [240,240])
                self.assertEqual(performance_notes(g), before['notes'])
                self.assertEqual(g, before)

    def test_unverified_or_stale_slot_uses_legacy_release(self):
        g = track([(0, 360, 240), (480, 360, 240)])
        g['attack_events'][0]['note_ids'] = ['missing']
        g['attack_events'][1]['right_hand_duration_source'] = 'unknown'
        self.assertEqual(rhythm_events(g, 0, 1920, onsets(g)), [(0,360),(480,360)])

    def test_next_attack_local_beat_and_bar_clip_only_the_stem(self):
        for meter, beat in [([4,4],480), ([2,4],480), ([3,4],480), ([6,8],720), ([4,8],240)]:
            with self.subTest(meter=meter):
                self.assertEqual(beat_ticks(meter), beat)
                start = 180
                end = start + meter[0]*1920//meter[1]
                rows = [(start,360,240),(start+120,400,360),(end-120,480,720)]
                g = track(rows)
                self.assertEqual(rhythm_events(g, start, end, onsets(g), meter),
                                 [(start,120),(start+120,min(360,beat-120)),(end-120,120)])
                self.assertEqual(g['notes'][-1]['end_tick'], end+360)

    def test_shortened_pickup_counts_back_from_downbeat(self):
        # A 360-tick pickup occupies the last half of beat 3 and all of beat 4 in 4/8.
        start, end = 180, 540
        g = track([(start,360,240),(start+240,240,240)])
        self.assertEqual(beat_origin(start, end, 240, True), start-120)
        self.assertEqual(rhythm_events(g, start, end, onsets(g), (4,8), True),
                         [(start,120),(start+240,120)])

    def test_beams_break_at_rest_and_beat_not_at_compound_subdivision(self):
        events = [(0,240,1,0),(360,360,1,0),(720,240,1,1),(960,240,1,1),(1200,240,1,1)]
        self.assertEqual(list(beam_segments(events)),
                         [(0,0,None),(0,360,None),(0,720,960),(0,960,1200)])

    def test_mixed_selected_and_default_actions_each_keep_their_own_source(self):
        g = track([(0,360,240),(720,360,240)])
        g['selected_pattern_actions'] = [dict(start_tick=0, action_span_ticks=120)]
        self.assertEqual(rhythm_events(g, 0, 1440, onsets(g), (6,8)), [(0,120),(720,240)])

    def test_both_official_renderers_and_pdf_ink(self):
        from export_timing_revision import draw_tab_rhythm, NS
        sys.path.insert(0, str(PROGRAM/'HTML'))
        try:
            from printing.performance import row_svg, performance_attack_durations
        finally:
            sys.path.pop(0)
        g = track([(0,360,240),(360,400,360),(720,300,240),(960,300,240),(1200,240,240)])
        bar = dict(number=1, meter=[6,8], start_tick=0, end_tick=1440)
        root = ET.Element(NS+'svg', {'width':'400', 'height':'490', 'viewBox':'0 0 400 490'})
        x = lambda t: 20+t/4
        draw_tab_rhythm(root, g, bar, onsets(g), x, verified_attack_durations(g))
        def stems(svg):
            return [int(e.get('data-rhythm-duration')) for e in svg.iter() if e.get('data-rhythm-tick') is not None]
        self.assertEqual(stems(root), [240,360,240,240,240])
        self.assertEqual(len(root.findall(NS+'circle')), 1)
        notes = [dict(at=n['start_tick'],length=n['end_tick']-n['start_tick'],string=n['string'],fret=n['fret'])
                 for n in g['notes']]
        form = dict(measures=[dict(notes=notes,grips=[],editable=False)])
        form['_print_durations'] = performance_attack_durations(g, form, [bar])
        svg = row_svg(dict(length=1,name='',starts=[0]), 0, 1, form, [bar], [SimpleNamespace(sung=False)],
                      [[]], [0], ([],.25,6.,0.), 3., [0.,0.], [{}], 400., 400.,
                      SimpleNamespace(draw=lambda *args: ''), 0)
        self.assertEqual(stems(ET.fromstring(svg)), stems(root))
        ET.register_namespace('', NS[1:-1])
        # Keep CSS and SVG coordinates identical in the readback (96 CSS px/in).
        with TemporaryDirectory(dir=PROGRAM) as tmp:
            html = Path(tmp)/'rhythm.html'
            html.write_text('<style>@page{size:400px 560px;margin:0}body{margin:0}svg{display:block}</style>'
                            + ET.tostring(root,encoding='unicode') + svg,'utf8')
            result = subprocess.run([str(PRINT_PYTHON), '-c', PDF_INK, str(PROGRAM/'tools'), str(html)],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(result.stdout), [True,False,True,True,False,True,False,True])

    def test_explicit_dotted_quarter_prints_a_dot_without_a_beam(self):
        from export_timing_revision import draw_tab_rhythm, NS
        for meter in ((6,8), (4,4)):
            with self.subTest(meter=meter):
                g = track([(0,960,720)])
                svg = ET.Element(NS+'svg')
                bar = dict(number=1, start_tick=0, end_tick=1920*meter[0]//meter[1], meter=meter)
                draw_tab_rhythm(svg, g, bar, onsets(g), float, verified_attack_durations(g))
                self.assertEqual(svg.find(NS+'line').get('data-rhythm-duration'), '720')
                self.assertEqual(len(svg.findall(NS+'circle')), 1)
                self.assertIsNone(svg.find('.//*[@class="tab-rhythm-hook"]'))


PDF_INK = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from platform_runtime import CHROME
from playwright.sync_api import sync_playwright
import pypdfium2 as pdfium
html = Path(sys.argv[2])
with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=CHROME, headless=True)
    page = browser.new_page()
    page.goto(html.as_uri())
    page.pdf(path=str(html.with_suffix('.pdf')), prefer_css_page_size=True, print_background=True)
    browser.close()
with pdfium.PdfDocument(html.with_suffix('.pdf')) as pdf:
    assert len(pdf) == 1
    # 2 pixels per CSS unit resolves the thin hold line and the small dot.
    bitmap = pdf[0].render(scale=8/3).to_pil().convert('L')
    def ink(x, y):
        return min(bitmap.crop((2*x-1,2*y-1,2*x+2,2*y+2)).getdata()) < 180
    # Default source: true dot, absent false dot, actual bass sustain,
    # connected eighths, then clear gap. Repeat-edition source: hook,
    # clear rest, then connected eighths (below the first SVG).
    print(json.dumps([ink(115,452),ink(25,452),ink(75,432),ink(230,465),ink(65,465),
                      ink(21,537),ink(65,537),ink(230,537)]))
"""


if __name__ == '__main__':
    unittest.main()
